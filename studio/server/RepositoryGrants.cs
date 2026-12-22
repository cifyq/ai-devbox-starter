using System.Net.Http.Headers;
using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

internal sealed class RepositoryGrants(Store store, IExternalTokenSource tokens, IHttpClientFactory clients)
{
    internal const string Checkout = "checkout";
    internal const string PullRequest = "pull-request";

    internal static bool IsDelivery(JsonObject config) => Read(config["mode"]) is "approved-pr" or "draft-pr" or "merge-pr";

    internal static Guid? CheckoutId(JsonObject graph, SourceSpec? source)
    {
        var config = TriggerConfig(graph);
        return Id(config?["repositoryGrantId"]) ?? (config?["repository"] is null &&
            string.IsNullOrWhiteSpace(Read(config?["repositoryConnection"])) ? source?.RepositoryGrantId : null);
    }

    internal static Guid? TriggerId(JsonObject? graph) => Id(TriggerConfig(graph)?["repositoryGrantId"]);

    internal static Guid? ExplicitDeliveryId(JsonObject config) => Id(config["repositoryGrantId"]);

    internal static async Task<SourceSpec> ProjectSource(NpgsqlConnection db, Guid projectId, Guid actor, SourceSpec input,
        Settings settings, CancellationToken ct)
    {
        if (input.RepositoryGrantId is not { } id)
            return settings.Approve(input);
        if (input.Kind != "git" || id == Guid.Empty)
            throw ApiError.BadRequest("Select a Git repository grant for checkout.");
        var resource = await Require(db, projectId, actor, id, Checkout, ct);
        var location = Location(resource.Provider, resource.Config);
        if (input.Location is not null && !Matches(input.Location, location))
            throw ApiError.BadRequest("The project repository differs from its selected grant.");
        return settings.Approve(new SourceSpec("git", location, input.Ref, id));
    }

    internal static async Task ResolveGraph(NpgsqlConnection db, JsonObject graph, Projects.Project project, Guid actor,
        Settings settings, CancellationToken ct)
    {
        var config = TriggerConfig(graph);
        if (config?.ContainsKey("repositoryGrantId") == true)
        {
            var id = RequireId(config["repositoryGrantId"]);
            if (config["repositoryConnection"] is not null)
                throw ApiError.BadRequest("Choose either a repository grant or a named checkout connection on the trigger.");
            var grant = await Require(db, project.Id, actor, id, Checkout, ct);
            var location = Location(grant.Provider, grant.Config);
            if (config["repository"] is { } current && (current is not JsonObject currentSource ||
                Read(currentSource["location"]) is not { } supplied || !Matches(supplied, location)))
                throw ApiError.BadRequest("The workflow repository differs from its selected grant.");
            var reference = config["repositoryRef"] is null ? Read(config["repository"]?["ref"]) :
                Read(config["repositoryRef"]) ?? throw ApiError.BadRequest("Provide a valid Git reference for the selected repository.");
            var source = settings.Approve(new SourceSpec("git", location, reference));
            config["repository"] = JsonNode.Parse(Api.Json(source));
        }
        else if (config?.ContainsKey("repositoryRef") == true)
            throw ApiError.BadRequest("Select a repository grant before setting its reference.");

        var sourceData = WorkflowSource.Effective(graph, project.Source);
        foreach (var node in graph["nodes"]!.AsArray().OfType<JsonObject>())
        {
            if (node["config"] is not JsonObject nodeConfig || !nodeConfig.ContainsKey("repositoryGrantId"))
                continue;
            var type = Read(node["type"]);
            if (type == "trigger")
                continue;
            if (type != "deliver" || !IsDelivery(nodeConfig))
                throw ApiError.BadRequest("Repository grants are available on checkout triggers and pull-request delivery steps.");
            var grant = await Require(db, project.Id, actor, RequireId(nodeConfig["repositoryGrantId"]), PullRequest, ct);
            var location = Location(grant.Provider, grant.Config);
            if (Read(sourceData["kind"]) != "git" || !Matches(Read(sourceData["location"]), location))
                throw ApiError.BadRequest("The delivery grant must identify the same repository as the workflow checkout.");
        }
    }

    internal async Task<ExternalResources.Resource?> Select(RunQueue.Claim claim, Guid id, SourceSpec source, string purpose,
        CancellationToken ct, bool optionalPurpose = false)
    {
        await using var db = await store.Open(ct);
        var resource = await Require(db, claim.ProjectId, claim.Run.RequestedBy, id, optionalPurpose ? null : purpose, ct);
        if (source.Kind != "git" || !Matches(source.Location, Location(resource.Provider, resource.Config)))
            throw ApiError.BadRequest("The repository grant does not match this run's pinned repository.");
        return Includes(resource, purpose) ? resource : null;
    }

    internal static async Task<GrantCoverage> LocalCoverage(NpgsqlConnection db, Guid projectId, Guid? actorId, Guid id,
        SourceSpec source, CancellationToken ct)
    {
        try
        {
            var grant = await Require(db, projectId, actorId, id, null, ct);
            return Matches(source.Location, Location(grant.Provider, grant.Config))
                ? new GrantCoverage(Includes(grant, Checkout), Includes(grant, PullRequest)) : default;
        }
        catch (ApiError)
        {
            return default;
        }
    }

    internal readonly record struct GrantCoverage(bool CanCheckout, bool CanWrite);

    internal async Task<Dispatch> Credential(RunQueue.Claim claim, ExternalResources.Resource resource, SourceSpec source,
        string purpose, CancellationToken ct)
    {
        var connectionId = resource.ConnectionId!.Value;
        var token = await tokens.AccessToken(claim.ProjectId, connectionId, claim.Run.RequestedBy, ct);
        if (string.IsNullOrEmpty(token) || token.Length > 16_384 || token.Any(char.IsWhiteSpace) || token.Any(char.IsControl))
            throw ApiError.Conflict("Reconnect the browser account associated with the repository grant.");
        var location = Location(resource.Provider, resource.Config);
        await ConfirmProvider(resource, location, token, purpose, ct);

        // The account and grant can be revoked while the OAuth or provider request is in flight.
        var current = await Select(claim, resource.Id, source, purpose, ct);
        if (current?.ConnectionId != connectionId || current.OwnerId != resource.OwnerId || current.Provider != resource.Provider ||
            !JsonNode.DeepEquals(current.Config, resource.Config))
            throw ApiError.Conflict("The repository grant changed while checking provider access.");
        return new Dispatch(location, new RunQueue.RunnerConnection(connectionId, "repository-" + purpose, resource.Provider,
            resource.OwnerId is null ? "project" : "personal", null, token, "oauth"));
    }

    private async Task ConfirmProvider(ExternalResources.Resource resource, string location, string token, string purpose, CancellationToken ct)
    {
        var github = resource.Provider == "github";
        var key = ExternalResources.Text(resource.Config, "repository", 200);
        var api = github ? "https://api.github.com/repos/" + key.ToLowerInvariant() :
            $"https://dev.azure.com/{Part(resource.Config, "organization")}/{Part(resource.Config, "project")}/_apis/git/repositories/{Uri.EscapeDataString(key)}?api-version=7.1";
        using var client = clients.CreateClient(IntegrationOAuth.ClientName);
        using var request = new HttpRequestMessage(HttpMethod.Get, api);
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        request.Headers.UserAgent.ParseAdd("Devbox-Studio");
        request.Headers.Accept.ParseAdd("application/json");
        try
        {
            using var response = await client.SendAsync(request, ct);
            if ((int)response.StatusCode is 401 or 403 or 404)
                throw ApiError.Conflict("The linked account cannot access this repository. Check its installation and provider permissions.");
            if (!response.IsSuccessStatusCode)
                throw new ApiError(502, "The Git provider did not confirm repository access.");
            var metadata = await response.Content.ReadFromJsonAsync<JsonObject>(Api.JsonOptions, ct);
            if (github)
            {
                if (!string.Equals(Read(metadata?["full_name"]), key, StringComparison.OrdinalIgnoreCase) ||
                    !Matches(Read(metadata?["clone_url"]), location))
                    throw ApiError.Conflict("GitHub returned a different repository for this grant.");
                if (purpose == PullRequest && !Granted(metadata?["permissions"]?["push"]))
                    throw ApiError.Conflict("The linked GitHub user lacks permission to publish a pull request from this repository.");
            }
            else
            {
                var project = ExternalResources.Text(resource.Config, "project", 100);
                var remote = Read(metadata?["remoteUrl"]);
                // Azure also reports an abbreviated URL for the repository named after its project.
                // Validate that provider response without changing the runner's full source URL.
                var defaultRepository = string.Equals(project, key, StringComparison.OrdinalIgnoreCase) &&
                    string.Equals(remote?.TrimEnd('/'),
                        $"https://dev.azure.com/{Part(resource.Config, "organization")}/_git/{Uri.EscapeDataString(key)}",
                        StringComparison.OrdinalIgnoreCase);
                if (!string.Equals(Read(metadata?["name"]), key, StringComparison.OrdinalIgnoreCase) ||
                    !string.Equals(Read(metadata?["project"]?["name"]), project, StringComparison.OrdinalIgnoreCase) ||
                    !(Matches(remote, location) || defaultRepository))
                    throw ApiError.Conflict("Azure DevOps returned a different repository for this grant.");
            }
        }
        catch (Exception error) when (error is System.Text.Json.JsonException or HttpRequestException or IOException or InvalidOperationException ||
                                      error is OperationCanceledException && !ct.IsCancellationRequested)
        {
            throw new ApiError(502, "The Git provider did not verify access to the registered repository.");
        }
    }

    private static async Task<ExternalResources.Resource> Require(NpgsqlConnection db, Guid project, Guid? actor, Guid id,
        string? purpose, CancellationToken ct)
    {
        if (actor is { } user && await db.One("""
            SELECT role FROM studio_members WHERE project_id=@p0 AND user_id=@p1
            """, row => row.GetString(0), ct, project, user) is null)
            throw ApiError.Conflict("The requester no longer belongs to this project.");
        var resource = await ExternalResources.Find(db, project, id, actor, ct);
        if (resource is not { Kind: "repository", Provider: "github" or "azure-devops", ConnectionId: { } connected } ||
            purpose is not null && !Includes(resource, purpose))
            throw ApiError.Conflict("The repository grant is unavailable or does not authorize the requested operation.");
        var credential = await ExternalResources.FindConnection(db, project, connected, actor, ct);
        if (credential is not { AuthMode: "oauth", Endpoint: null } || credential.Provider != resource.Provider ||
            credential.OwnerId != resource.OwnerId || !await IntegrationOAuth.IsCurrent(db, connected, resource.Provider, ct))
            throw ApiError.Conflict("Reconnect the browser account associated with the repository grant.");
        return resource;
    }

    internal static string Location(string provider, JsonObject config) => provider switch
    {
        "github" => "https://github.com/" + ExternalResources.Text(config, "repository", 200).ToLowerInvariant() + ".git",
        "azure-devops" => $"https://dev.azure.com/{Part(config, "organization")}/{Part(config, "project")}/_git/{Part(config, "repository")}",
        _ => throw ApiError.BadRequest("Only GitHub and Azure DevOps repository grants are supported.")
    };

    internal static bool Matches(string? candidate, string canonical)
    {
        if (!Uri.TryCreate(candidate, UriKind.Absolute, out var uri) || uri.Scheme != "https" || !uri.IsDefaultPort ||
            uri.UserInfo.Length != 0 || uri.Query.Length != 0 || uri.Fragment.Length != 0)
            return false;
        var origin = $"https://{uri.IdnHost}/";
        if (!candidate!.StartsWith(origin, StringComparison.OrdinalIgnoreCase) || !canonical.StartsWith(origin, StringComparison.OrdinalIgnoreCase))
            return false;
        var path = candidate[origin.Length..].TrimEnd('/');
        if (uri.IdnHost == "github.com")
            return GitHubSource.IsRepositoryName(path.EndsWith(".git", StringComparison.OrdinalIgnoreCase) ? path[..^4] : path) &&
                string.Equals(path.EndsWith(".git", StringComparison.OrdinalIgnoreCase) ? path : path + ".git", canonical[origin.Length..],
                    StringComparison.OrdinalIgnoreCase);
        if (uri.IdnHost != "dev.azure.com")
            return false;
        var decoded = path.Split('/').Select(Uri.UnescapeDataString).ToArray();
        return decoded.Length == 4 && decoded.Zip(canonical[origin.Length..].Split('/').Select(Uri.UnescapeDataString))
            .All(pair => string.Equals(pair.First, pair.Second, StringComparison.OrdinalIgnoreCase));
    }

    private static JsonObject? TriggerConfig(JsonObject? graph) =>
        (graph?["nodes"] as JsonArray)?.OfType<JsonObject>().FirstOrDefault(node => Read(node["type"]) == "trigger")?["config"] as JsonObject;
    private static bool Includes(ExternalResources.Resource resource, string purpose) =>
        resource.Config["purposes"] is JsonArray values && values.Any(value => Read(value) == purpose);
    private static bool Granted(JsonNode? node) => node is JsonValue scalar && scalar.TryGetValue<bool>(out var allows) && allows;
    private static string Part(JsonObject config, string name) => Uri.EscapeDataString(ExternalResources.Text(config, name, 100));
    private static string? Read(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
    private static Guid? Id(JsonNode? node) => Guid.TryParse(Read(node), out var id) && id != Guid.Empty ? id : null;
    private static Guid RequireId(JsonNode? node) => Id(node) ?? throw ApiError.BadRequest("Select a valid repository grant.");

    internal sealed record Dispatch(string Location, RunQueue.RunnerConnection? Connection);
}
