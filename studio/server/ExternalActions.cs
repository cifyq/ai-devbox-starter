using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Studio.Engine;

namespace Studio.Server;

internal interface IExternalTokenSource
{
    Task<string?> AccessToken(Guid projectId, Guid connectionId, Guid? actorId, CancellationToken ct);
}

internal sealed partial class ExternalActions(Store store, Settings settings, IHttpClientFactory clients, IServiceProvider services)
{
    internal const string ClientName = "external-provider";

    public static void Configure(IServiceCollection services)
    {
        services.AddSingleton<ExternalActions>();
        // Exists only for the server test suite, which fakes the provider APIs behind a local proxy.
        var testProxy = Environment.GetEnvironmentVariable("STUDIO_TEST_EXTERNAL_PROXY");
        if (!string.IsNullOrEmpty(testProxy))
            Console.Error.WriteLine("warning: STUDIO_TEST_EXTERNAL_PROXY routes external provider calls through a proxy. Use it only in tests.");
        services.AddHttpClient(ClientName, client =>
        {
            client.Timeout = TimeSpan.FromSeconds(25);
            client.MaxResponseContentBufferSize = 512 * 1024;
        }).ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler
        {
            AllowAutoRedirect = false,
            UseCookies = false,
            UseProxy = !string.IsNullOrEmpty(testProxy),
            Proxy = string.IsNullOrEmpty(testProxy) ? null : new WebProxy(testProxy),
            ConnectTimeout = TimeSpan.FromSeconds(8)
        });
    }

    internal async Task<ActionOutcome> Execute(RunQueue.Claim claim, ActionCatalog.Action descriptor, Guid resourceId,
        JsonObject inputs, Guid operationId, JsonObject? providerReceipt, bool reconcile, CancellationToken ct)
    {
        var kind = descriptor.Id switch
        {
            "task.update" or "task.comment" => "task",
            "pipeline.run" => "pipeline",
            "pipeline.propose" => "deployment",
            "notification.send" => "notification",
            "staging.verify" => "staging",
            _ => null
        };
        if (kind is null)
            return Result("blocked", "This action is unavailable.", providerReceipt);
        ExternalResources.Resource? resource;
        ExternalResources.Credential? credential = null;
        await using (var db = await store.Open(ct))
        {
            resource = await ExternalResources.Find(db, claim.ProjectId, resourceId, claim.Run.RequestedBy, ct);
            if (resource?.Kind != kind)
                return Result(reconcile ? "uncertain" : "blocked", "The registered destination is unavailable.", providerReceipt);
            if (resource.ConnectionId is { } connectionId)
                credential = await ExternalResources.FindConnection(db, claim.ProjectId, connectionId, claim.Run.RequestedBy, ct);
        }
        Provider? provider = null;
        try
        {
            ExternalResources.Validate(resource.Kind, resource.Provider, resource.Config, settings);
            if (kind == "staging")
                return await VerifyStaging(claim, resource, inputs, ct);
            if (credential is null || credential.Provider != resource.Provider || credential.Endpoint is not null)
                return Result(reconcile ? "uncertain" : "waiting_connection", "Reconnect the registered provider account.", providerReceipt);
            var token = credential.AuthMode == "oauth"
                ? await AccessToken(claim, resource.ConnectionId!.Value, ct)
                : settings.Decrypt(credential.EncryptedSecret, Connections.ConnectionContext(claim.ProjectId, resource.ConnectionId!.Value));
            if (string.IsNullOrWhiteSpace(token) || token.Any(char.IsControl))
                return Result(reconcile ? "uncertain" : "waiting_connection", "Reconnect the registered provider account.", providerReceipt);
            if (!reconcile && credential.AuthMode == "oauth" && resource.Provider == "github" && kind is ("deployment" or "pipeline"))
                await GitHubDeploymentPermissions.Require(kind, Field(resource.Config, "repository", 200), token, clients, ct);
            using var client = clients.CreateClient(ClientName);
            provider = new Provider(client, resource, token, credential.AuthMode);
            return descriptor.Id switch
            {
                "task.update" => await UpdateTask(provider, claim.Run.Trigger, inputs, operationId, reconcile, ct),
                "task.comment" => await CommentOnTask(provider, claim, inputs, operationId, providerReceipt, reconcile, ct),
                "pipeline.run" => await RunPipeline(provider, inputs, operationId, providerReceipt, reconcile, ct),
                "notification.send" => await Notify(provider, inputs, operationId, providerReceipt, reconcile, ct),
                "pipeline.propose" => await ProposePipeline(provider, inputs, operationId, providerReceipt, reconcile, ct),
                _ => Result("blocked", "This action is unavailable.", providerReceipt)
            };
        }
        catch (ApiError error)
        {
            return Result(reconcile || provider?.AppliedMutation == true ? "uncertain" : "blocked", error.Message, providerReceipt);
        }
        catch (ProviderFailure error)
        {
            return Result(error.Uncertain || reconcile || provider?.AppliedMutation == true ? "uncertain" : error.Status is 401 or 403 or 404 or 409 or 422
                ? "blocked" : "failed", error.Message, providerReceipt);
        }
        catch (Exception error) when (error is InvalidOperationException or FormatException or JsonException)
        {
            return Result("uncertain", "The provider returned unrecognized operation data. Inspect it before retrying.", providerReceipt);
        }
    }

    private async Task<string?> AccessToken(RunQueue.Claim claim, Guid id, CancellationToken ct) =>
        services.GetService<IExternalTokenSource>() is { } source
            ? await source.AccessToken(claim.ProjectId, id, claim.Run.RequestedBy, ct) : null;

    private static ActionOutcome Result(string status, string summary, JsonObject? receipt = null, JsonObject? output = null)
    {
        output ??= new JsonObject();
        output["summary"] = summary;
        return new ActionOutcome(status, output, receipt);
    }

    private static string Field(JsonObject config, string name, int max = 250) => ExternalResources.Text(config, name, max);
    private static string? Read(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
    private static long? PositiveNumber(JsonNode? node) => node is JsonValue value
        ? value.TryGetValue<long>(out var parsed) && parsed > 0 ? parsed : ExternalResources.PositiveId(node) : null;
    private static long Number(JsonNode? node) => PositiveNumber(node) ??
        throw new ProviderFailure("The provider returned an invalid identifier.", uncertain: true);
    private static string Escape(string value) => Uri.EscapeDataString(value);
    private static string EscapePath(string path) => string.Join('/', path.Split('/').Select(Escape));
    private static string Revision(JsonNode? node) =>
        Read(node) is { } value && Sha().IsMatch(value) ? value : throw ApiError.BadRequest("A full Git commit SHA is required.");

    [GeneratedRegex(@"\A[0-9a-f]{40}(?:[0-9a-f]{24})?\z", RegexOptions.CultureInvariant)]
    private static partial Regex Sha();

    private sealed class Provider(HttpClient client, ExternalResources.Resource resource, string token, string authMode)
    {
        public ExternalResources.Resource Resource { get; } = resource;
        public JsonObject Config => Resource.Config;
        public string GitHubApi => "https://api.github.com/repos/" + Field(Config, "repository");
        public string GitHubWeb => "https://github.com/" + Field(Config, "repository");
        public string Azure => $"https://dev.azure.com/{Escape(Field(Config, "organization"))}/{Escape(Field(Config, "project"))}";
        public bool AppliedMutation { get; private set; }
        public bool ContainsToken(string text) => text.Contains(token, StringComparison.Ordinal);

        public async Task<Response> Call(HttpMethod method, string url, CancellationToken ct, object? body = null, bool allowMissing = false,
            string media = "application/json")
        {
            var mutating = method != HttpMethod.Get && method != HttpMethod.Head;
            using var request = new HttpRequestMessage(method, url);
            request.Headers.UserAgent.ParseAdd("Devbox-Studio");
            request.Headers.Authorization = Resource.Provider == "azure-devops" && authMode == "key"
                ? new AuthenticationHeaderValue("Basic", Convert.ToBase64String(Encoding.UTF8.GetBytes(":" + token)))
                : new AuthenticationHeaderValue("Bearer", token);
            if (Resource.Provider == "github")
            {
                request.Headers.Accept.ParseAdd("application/vnd.github+json");
                request.Headers.Add("X-GitHub-Api-Version", "2026-03-10");
            }
            if (body is not null)
                request.Content = new StringContent(JsonSerializer.Serialize(body, Api.JsonOptions), Encoding.UTF8, media);
            try
            {
                using var response = await client.SendAsync(request, ct);
                var status = (int)response.StatusCode;
                if (allowMissing && status == 404)
                    return new Response(status, null);
                if (!response.IsSuccessStatusCode)
                {
                    var guidance = Resource.Provider == "github" && Resource.Kind is ("deployment" or "pipeline") &&
                        status is (403 or 404) && !GitHubSource.IsRateLimited(response)
                        ? GitHubDeploymentPermissions.Guidance(Resource.Kind)
                        : "Check the registered destination, permissions and policy.";
                    throw new ProviderFailure($"The provider returned HTTP {status}. {guidance}",
                        status, uncertain: mutating && (status >= 500 || status is 408));
                }
                AppliedMutation |= mutating;
                var text = await response.Content.ReadAsStringAsync(ct);
                if (Encoding.UTF8.GetByteCount(text) > 512 * 1024 || text.Contains(token, StringComparison.Ordinal))
                    throw new ProviderFailure("The provider returned an unsafe or oversized response.", uncertain: mutating);
                return new Response(status, string.IsNullOrWhiteSpace(text) ? null : JsonNode.Parse(text, documentOptions:
                    new JsonDocumentOptions { MaxDepth = 32 }));
            }
            catch (Exception error) when (error is HttpRequestException or JsonException or IOException ||
                                          error is OperationCanceledException && !ct.IsCancellationRequested)
            {
                throw new ProviderFailure("The provider response could not be verified. Check the provider before retrying.",
                    uncertain: mutating);
            }
        }
    }

    private sealed record Response(int Status, JsonNode? Body);
    private sealed class ProviderFailure(string message, int? status = null, bool uncertain = false) : Exception(message)
    {
        public int? Status { get; } = status;
        public bool Uncertain { get; } = uncertain;
    }
}
