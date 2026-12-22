using System.Net;
using System.Net.Http.Headers;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Studio.Server;

internal static class GitHubDeploymentPermissions
{
    private const int PageSize = 25;
    private const int MaxPages = 100;
    private const string Unavailable = "Studio could not verify GitHub deployment permissions. Try again when GitHub is available.";
    private const string Reconnect = "Reconnect the GitHub account before registering or using this destination.";

    internal static string Guidance(string kind)
    {
        var permissions = kind == "deployment"
            ? "GitHub requires repository write access and Contents, Pull requests and Workflows set to Read and write. "
            : "GitHub requires repository write access and Actions set to Read and write. " +
              "For private or internal repositories, grant Contents read access or higher so Studio can verify the Git ref. ";
        return permissions +
            "Open the GitHub App's Permissions & events → Repository permissions and approve the update on the installation for this repository, " +
            "or select a GitHub access-key connection backed by a fine-grained personal access token for this repository with those permissions.";
    }

    internal static async Task Require(string kind, string repository, string? token, IHttpClientFactory clients, CancellationToken ct)
    {
        var proposal = kind == "deployment";
        string[] required = proposal ? ["contents", "pull_requests", "workflows"] : ["actions"];
        var guidance = Guidance(kind);
        if (string.IsNullOrWhiteSpace(token) || token.Any(char.IsWhiteSpace) || token.Any(char.IsControl))
            throw ApiError.Conflict(Reconnect);

        var account = repository[..repository.IndexOf('/')];
        using var client = clients.CreateClient(IntegrationOAuth.ClientName);
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(20));
        try
        {
            var installation = await Find(client, token, "/user/installations", "installations", item =>
                string.Equals(Read((item["account"] as JsonObject)?["login"]), account, StringComparison.OrdinalIgnoreCase),
                guidance, deadline.Token);
            if (installation?["id"] is not JsonValue id || !id.TryGetValue<long>(out var installationId) || installationId <= 0 ||
                installation["suspended_at"] is not null || installation["permissions"] is not JsonObject permissions ||
                required.Any(permission => Read(permissions[permission]) != "write"))
                throw ApiError.BadRequest(guidance);

            var target = await Find(client, token, FormattableString.Invariant($"/user/installations/{installationId}/repositories"),
                "repositories", item => string.Equals(Read(item["full_name"]), repository, StringComparison.OrdinalIgnoreCase),
                guidance, deadline.Token);
            if ((target?["permissions"] as JsonObject)?["push"] is not JsonValue push ||
                !push.TryGetValue<bool>(out var canWrite) || !canWrite)
                throw ApiError.BadRequest(guidance);
            if (!proposal && Read(target?["visibility"]) != "public" && Read(permissions["contents"]) is not ("read" or "write"))
                throw ApiError.BadRequest(guidance);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, Unavailable);
        }
        catch (Exception error) when (error is HttpRequestException or IOException or JsonException)
        {
            throw new ApiError(502, Unavailable);
        }
    }

    private static async Task<JsonObject?> Find(HttpClient client, string token, string path, string collection,
        Func<JsonObject, bool> match, string guidance, CancellationToken ct)
    {
        for (var page = 1; page <= MaxPages; page++)
        {
            var url = FormattableString.Invariant($"https://api.github.com{path}?per_page={PageSize}&page={page}");
            using var request = new HttpRequestMessage(HttpMethod.Get, url);
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
            request.Headers.Accept.ParseAdd("application/vnd.github+json");
            request.Headers.Add("X-GitHub-Api-Version", "2026-03-10");
            using var response = await client.SendAsync(request, ct);
            if (GitHubSource.IsRateLimited(response))
                throw GitHubSource.RateLimitError();
            if (response.StatusCode == HttpStatusCode.Unauthorized)
                throw ApiError.Conflict(Reconnect);
            if (response.StatusCode is HttpStatusCode.Forbidden or HttpStatusCode.NotFound)
                throw ApiError.BadRequest(guidance);
            if (response.StatusCode != HttpStatusCode.OK ||
                (await response.Content.ReadFromJsonAsync<JsonObject>(cancellationToken: ct))?[collection] is not JsonArray items ||
                items.Count > PageSize)
                throw new ApiError(502, Unavailable);
            if (items.OfType<JsonObject>().FirstOrDefault(match) is { } exact)
                return exact;
            if (items.Count < PageSize)
                return null;
        }
        throw new ApiError(502, Unavailable);
    }

    private static string? Read(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
