using System.Globalization;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.WebUtilities;

namespace Studio.Server;

internal static class IntegrationDiscovery
{
    private const int PageSize = 25;
    private const string GitHub = "https://api.github.com";
    private const string AzureProfiles = "https://app.vssps.visualstudio.com";
    private const string Azure = "https://dev.azure.com";
    private const string Jira = "https://api.atlassian.com";
    private const string Graph = "https://graph.microsoft.com/v1.0";
    private const string Slack = "https://slack.com/api";

    public static void Map(RouteGroupBuilder api) => api.MapPost(ExternalResources.Route + "/discover", Discover)
        .RequireRateLimiting(IntegrationOAuth.ClientName);

    private static async Task<Page> Discover(Guid projectId, Discovery body, HttpContext context, Store store, Settings settings,
        IHttpClientFactory clients, IExternalTokenSource tokenSource, CancellationToken ct)
    {
        var actor = context.User();
        ExternalResources.Credential credential;
        await using (var db = await store.Open(ct))
        await using (var tx = await db.BeginTransactionAsync(ct))
        {
            await Projects.Require(db, projectId, actor, ct);
            credential = await ExternalResources.FindConnection(db, projectId, body.ConnectionId, actor.Id, ct) ??
                throw ApiError.BadRequest("Choose a provider connection visible in this project.");
            await tx.CommitAsync(ct);
        }
        if (credential.Endpoint is not null)
            throw ApiError.BadRequest("Choose a provider account for this discovery request.");
        var search = Plan(credential.Provider, body.Kind ?? "", body.Context ?? new JsonObject());
        var fingerprint = Digest(search.Endpoint + "\n" + Api.Json(search.Query));
        var cursorContext = $"discovery:{projectId:D}/{body.ConnectionId:D}/{actor.Id:D}/{body.Kind}/{fingerprint}";
        var cursor = Decode(body.Cursor, cursorContext, settings);
        var token = credential.AuthMode == "oauth" ? await tokenSource.AccessToken(projectId, body.ConnectionId, actor.Id, ct) :
            settings.Decrypt(credential.EncryptedSecret, Connections.ConnectionContext(projectId, body.ConnectionId));
        if (token is null || token.Any(ch => char.IsControl(ch) || char.IsWhiteSpace(ch)))
            throw ApiError.Conflict("Reconnect this provider account before discovering resources.");

        Fetch result;
        try
        {
            using var client = clients.CreateClient(IntegrationOAuth.ClientName);
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
            deadline.CancelAfter(TimeSpan.FromSeconds(20));
            result = await Query(client, credential.Provider, credential.AuthMode, token, search, cursor, deadline.Token);
        }
        catch (Exception error) when (error is JsonException or HttpRequestException or IOException ||
            error is OperationCanceledException && !ct.IsCancellationRequested)
        {
            throw new ApiError(502, "The provider did not return the expected discovery results.");
        }

        await using var finalDb = await store.Open(ct);
        await using var final = await finalDb.BeginTransactionAsync(ct);
        await Projects.Require(finalDb, projectId, actor, ct);
        var current = await ExternalResources.FindConnection(finalDb, projectId, body.ConnectionId, actor.Id, ct);
        if (current is null || current.Provider != credential.Provider || current.OwnerId != credential.OwnerId ||
            current.AuthMode != credential.AuthMode || current.Endpoint != credential.Endpoint ||
            !current.EncryptedSecret.AsSpan().SequenceEqual(credential.EncryptedSecret) || credential.AuthMode == "oauth" &&
                !await IntegrationOAuth.IsCurrent(finalDb, body.ConnectionId, credential.Provider, ct))
            throw ApiError.Conflict("The provider connection was removed during discovery.");
        await final.CommitAsync(ct);
        return new Page(result.Items, result.Next is not null, result.Next is null ? null :
            WebEncoders.Base64UrlEncode(settings.Encrypt(Api.Json(result.Next with { Expires = DateTime.UtcNow.AddMinutes(10) }), cursorContext)));
    }

    private static Search Plan(string provider, string kind, JsonObject context)
    {
        var fields = (provider, kind) switch
        {
            ("github", "workflows") => new[] { "repository" },
            ("azure-devops", "projects") => new[] { "organization" },
            ("azure-devops", "repositories" or "workflows") => new[] { "organization", "project" },
            ("jira", "projects") => new[] { "cloudId" },
            ("jira", "transitions") => new[] { "cloudId", "issueKey" },
            ("teams", "channels") => new[] { "teamId" },
            _ => []
        };
        if (context.Count != fields.Length || context.Any(pair => !fields.Contains(pair.Key, StringComparer.Ordinal)))
            throw ApiError.BadRequest("Provide only the parent identifiers for this discovery request.");

        string Value(string field, int max = 150)
        {
            var value = ExternalResources.Text(context, field, max);
            if (value is "." or ".." || value.IndexOfAny(['/', '\\', '%', '?', '#']) >= 0)
                throw ApiError.BadRequest("Provide a provider resource identifier without URL components.");
            return value;
        }
        string GuidValue(string field) => Guid.TryParse(Value(field, 40), out var id) && id != Guid.Empty ? id.ToString("D") :
            throw ApiError.BadRequest("Select a valid parent resource ID.");
        string GitHubRepository()
        {
            var repository = ExternalResources.Text(context, "repository", 140);
            return GitHubSource.IsRepositoryName(repository) ? repository : throw ApiError.BadRequest("Choose a valid GitHub repository.");
        }
        string AzureProject() => $"{Azure}/{Escape(Value("organization"))}/{Escape(Value("project"))}";
        string JiraSite() => $"{Jira}/ex/jira/{GuidValue("cloudId")}/rest/api/3";
        Item? GitHubWorkflow(JsonNode node) => Entry(node, "id", "name", id => new() { ["repository"] = GitHubRepository(), ["workflow"] = id });

        return (provider, kind) switch
        {
            ("github", "repositories") => new Search(GitHub + "/user/repos", null, "github", new() { ["per_page"] = "25" }, node =>
                GitHubSource.IsRepositoryName(Read(node["full_name"])) ? Entry(node, "full_name", "full_name", id =>
                    WithBranch(new() { ["repository"] = id }, node["default_branch"])) : null),
            ("github", "workflows") => new Search(GitHub + "/repos/" + GitHubRepository() + "/actions/workflows", "workflows", "github",
                new() { ["per_page"] = "25" }, GitHubWorkflow),
            ("azure-devops", "organizations") => new Search(AzureProfiles + "/_apis/accounts", "value", "local",
                new() { ["api-version"] = "7.1" }, node => Entry(node, "accountName", "accountName", name => new() { ["organization"] = name }),
                AzureProfiles + "/_apis/profile/profiles/me?api-version=7.1"),
            ("azure-devops", "projects") => new Search($"{Azure}/{Escape(Value("organization"))}/_apis/projects", "value", "azure",
                AzurePage(), node => Entry(node, "id", "name", _ => new() { ["organization"] = Value("organization"), ["project"] = Read(node["name"]) })),
            ("azure-devops", "repositories") => new Search(AzureProject() + "/_apis/git/repositories", "value", "local",
                new() { ["api-version"] = "7.1" }, node => Entry(node, "id", "name", _ => WithBranch(new()
                {
                    ["organization"] = Value("organization"), ["project"] = Value("project"), ["repository"] = Read(node["name"])
                }, node["defaultBranch"]))),
            ("azure-devops", "workflows") => new Search(AzureProject() + "/_apis/pipelines", "value", "azure", AzurePage(),
                node => ExternalResources.PositiveId(node["id"]) is { } id ? Entry(node, "id", "name", _ => new()
                {
                    ["organization"] = Value("organization"), ["project"] = Value("project"), ["pipelineId"] = id
                }) : null),
            ("jira", "sites") => new Search(Jira + "/oauth/token/accessible-resources", null, "local", [], node =>
                JiraSiteOrigin(Read(node["url"])) is { } site && Guid.TryParse(Read(node["id"]), out var id) && id != Guid.Empty ?
                    Entry(node, "id", "name", _ => new() { ["cloudId"] = id, ["siteUrl"] = site }) : null),
            ("jira", "projects") => new Search(JiraSite() + "/project/search", "values", "jira", new() { ["maxResults"] = "25" },
                node => Entry(node, "key", "name", key => new() { ["cloudId"] = GuidValue("cloudId"), ["projectKey"] = key })),
            ("jira", "transitions") => new Search(JiraSite() + "/issue/" + Escape(Value("issueKey", 100)) + "/transitions", "transitions", "local", [],
                node => node["to"] is JsonObject to && Read(to["name"]) is { } status && node["isAvailable"]?.ToJsonString() != "false" ?
                    Entry(node, "id", "name", id => new() { ["status"] = status, ["transitionId"] = id }) : null),
            ("teams", "teams") => new Search(Graph + "/me/joinedTeams", "value", "graph", [], node =>
                Guid.TryParse(Read(node["id"]), out var team) && team != Guid.Empty ? Entry(node, "id", "displayName", _ => new() { ["teamId"] = team }) : null),
            ("teams", "channels") => new Search(Graph + "/teams/" + GuidValue("teamId") + "/channels", "value", "graph", [],
                node => Entry(node, "id", "displayName", id => new() { ["teamId"] = GuidValue("teamId"), ["channelId"] = id })),
            ("teams", "chats") => new Search(Graph + "/me/chats", "value", "graph", new() { ["$top"] = "25" }, node =>
                Id(node["id"]) is { } id ? new Item(id, Read(node["topic"]) ?? $"{Read(node["chatType"]) ?? "Chat"} · {id[..Math.Min(id.Length, 16)]}",
                    new JsonObject { ["chatId"] = id }) : null),
            ("slack", "channels") => new Search(Slack + "/conversations.list", "channels", "slack",
                new() { ["limit"] = "25", ["types"] = "public_channel,private_channel", ["exclude_archived"] = "true" },
                node => Entry(node, "id", "name", id => new() { ["channelId"] = id })),
            _ => throw ApiError.BadRequest("This provider does not offer this type of discovery.")
        };
    }

    private static async Task<Fetch> Query(HttpClient client, string provider, string mode, string token, Search search, Cursor cursor,
        CancellationToken ct)
    {
        var query = new Dictionary<string, string?>(search.Query);
        if (search.Prerequisite is { } profile)
        {
            var identity = await Get(client, provider, mode, token, profile, ct);
            if (!Guid.TryParse(Read((identity.Body as JsonObject)?["id"]), out var id) || id == Guid.Empty)
                throw new ApiError(502, "The provider did not return the signed-in profile.");
            query["memberId"] = id.ToString("D");
        }
        switch (search.Pagination)
        {
            case "github": query["page"] = (cursor.Offset + 1).ToString(CultureInfo.InvariantCulture); break;
            case "jira": query["startAt"] = cursor.Offset.ToString(CultureInfo.InvariantCulture); break;
            case "azure" when cursor.Token is not null: query["continuationToken"] = cursor.Token; break;
            case "graph" when cursor.Token is not null: query["$skiptoken"] = cursor.Token; break;
            case "slack" when cursor.Token is not null: query["cursor"] = cursor.Token; break;
        }
        var response = await Get(client, provider, mode, token, QueryHelpers.AddQueryString(search.Endpoint, query), ct);
        var envelope = response.Body as JsonObject;
        if (provider == "slack" && envelope?["ok"]?.ToJsonString() != "true")
            throw ApiError.Conflict("Slack did not authorize channel discovery. Check that the app is installed in the workspace.");
        var array = search.Collection is null ? response.Body as JsonArray : envelope?[search.Collection] as JsonArray;
        if (array is null || array.Count > 1000)
            throw new ApiError(502, "The provider returned an invalid or oversized resource list.");
        var local = search.Pagination is "local" or "graph";
        var offset = local ? cursor.Offset : 0;
        var items = array.Skip(offset).Take(PageSize).OfType<JsonObject>().Select(search.Convert).OfType<Item>()
            .DistinctBy(item => item.Id, StringComparer.OrdinalIgnoreCase).ToArray();
        var remoteNext = search.Pagination switch
        {
            "azure" => response.Continuation,
            "graph" => LinkToken(search.Endpoint, Read(envelope?["@odata.nextLink"], 4096), "$skiptoken"),
            "slack" => Read((envelope?["response_metadata"] as JsonObject)?["next_cursor"], 2048),
            _ => null
        };
        var next = cursor.Page >= 100 ? null : search.Pagination switch
        {
            "github" when response.Links.Any(link => ValidPageLink(search.Endpoint, link, cursor.Offset + 2)) => cursor with { Offset = cursor.Offset + 1 },
            "jira" when array.Count != 0 && (envelope?["isLast"]?.ToJsonString() == "false" || Number(envelope?["total"]) > cursor.Offset + array.Count) =>
                cursor with { Offset = cursor.Offset + array.Count },
            "local" or "graph" when array.Count > offset + PageSize => cursor with { Offset = offset + PageSize },
            _ when ValidToken(remoteNext) && remoteNext != cursor.Token => cursor with { Token = remoteNext, Offset = 0 },
            _ => null
        };
        return new Fetch(items, next is null ? null : next with { Page = next.Page + 1 });
    }

    private static async Task<Response> Get(HttpClient client, string provider, string mode, string token, string endpoint, CancellationToken ct)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, endpoint);
        request.Headers.Authorization = provider == "azure-devops" && mode == "key" ?
            new AuthenticationHeaderValue("Basic", Convert.ToBase64String(Encoding.UTF8.GetBytes(":" + token))) :
            new AuthenticationHeaderValue("Bearer", token);
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue(provider == "github" ? "application/vnd.github+json" : "application/json"));
        if (provider == "github")
            request.Headers.Add("X-GitHub-Api-Version", "2026-03-10");
        using var response = await client.SendAsync(request, ct);
        if ((int)response.StatusCode == 429 || provider == "github" && GitHubSource.IsRateLimited(response))
            throw new ApiError(429, "The provider is limiting requests. Try again shortly.");
        if (!response.IsSuccessStatusCode)
            throw new ApiError((int)response.StatusCode is 401 or 403 or 404 ? 409 : 502,
                "The provider could not list these resources. Check account permissions and the selected parent resource.");
        var data = await response.Content.ReadAsStringAsync(ct);
        if (data.Contains(token, StringComparison.Ordinal))
            throw new ApiError(502, "The provider returned unsafe discovery data.");
        return new Response(JsonNode.Parse(data, documentOptions: new JsonDocumentOptions { AllowDuplicateProperties = false, MaxDepth = 32 }),
            response.Headers.TryGetValues("x-ms-continuationtoken", out var tokens) ? tokens.FirstOrDefault() : null,
            response.Headers.TryGetValues("Link", out var links) ? links.SelectMany(link => link.Split(',')).ToArray() : []);
    }

    private static Cursor Decode(string? encoded, string context, Settings settings)
    {
        if (encoded is null)
            return new Cursor(1, 0, null, DateTime.MinValue);
        if (encoded.Length <= 4096)
        {
            try
            {
                var value = settings.Decrypt(WebEncoders.Base64UrlDecode(encoded), context);
                if (JsonSerializer.Deserialize<Cursor>(value, Api.JsonOptions) is { } cursor && cursor.Expires > DateTime.UtcNow &&
                    cursor.Page is >= 2 and <= 100 && cursor.Offset is >= 0 and <= 100_000 && (cursor.Token is null || ValidToken(cursor.Token)))
                    return cursor;
            }
            catch (Exception error) when (error is FormatException or ArgumentException or CryptographicException or JsonException)
            {
                // An invalid or cross-context cursor never becomes a provider URL.
            }
        }
        throw ApiError.BadRequest("This discovery page expired or does not belong to the selected resource. Start with the first page.");
    }

    private static bool ValidPageLink(string endpoint, string link, int page)
    {
        var sections = link.Split(';', StringSplitOptions.TrimEntries);
        return sections.Skip(1).Contains("rel=\"next\"", StringComparer.Ordinal) && sections[0] is ['<', .., '>'] &&
            LinkToken(endpoint, sections[0][1..^1], "page") == page.ToString(CultureInfo.InvariantCulture);
    }

    private static string? LinkToken(string endpoint, string? link, string key)
    {
        var expected = new Uri(endpoint);
        if (!Uri.TryCreate(link, UriKind.Absolute, out var next) || next.Scheme != expected.Scheme || next.IdnHost != expected.IdnHost ||
            !next.IsDefaultPort || next.UserInfo.Length != 0 || next.Fragment.Length != 0 ||
            Uri.UnescapeDataString(next.AbsolutePath) != Uri.UnescapeDataString(expected.AbsolutePath))
            return null;
        return QueryHelpers.ParseQuery(next.Query).TryGetValue(key, out var value) && value.Count == 1 ? value[0] : null;
    }

    private static JsonObject WithBranch(JsonObject config, JsonNode? branch)
    {
        if (Read(branch, 160) is { } reference && !reference.Any(char.IsWhiteSpace))
            config["ref"] = reference.StartsWith("refs/", StringComparison.Ordinal) ? reference : "refs/heads/" + reference;
        return config;
    }

    internal static string? JiraSiteOrigin(string? url) => Uri.TryCreate(url, UriKind.Absolute, out var site) && site.Scheme == "https" &&
        site.IsDefaultPort && site.UserInfo.Length == 0 && site.PathAndQuery == "/" && site.Fragment.Length == 0 &&
        site.IdnHost.EndsWith(".atlassian.net", StringComparison.OrdinalIgnoreCase) ? site.GetLeftPart(UriPartial.Authority) : null;
    private static Item? Entry(JsonNode node, string idField, string nameField, Func<string, JsonObject> config) =>
        Id(node[idField]) is { } id && Read(node[nameField]) is { } label ? new Item(id, label, config(id)) : null;
    private static string? Id(JsonNode? value) => Read(value, 250) ?? (ExternalResources.PositiveId(value)?.ToString(CultureInfo.InvariantCulture));
    private static int Number(JsonNode? value) => ExternalResources.PositiveId(value) ?? 0;
    private static string? Read(JsonNode? value, int limit = 250) => ExternalResources.CleanText(value, limit);
    private static bool ValidToken(string? token) => token is { Length: > 0 and <= 2048 } && !token.Any(char.IsControl);
    private static Dictionary<string, string?> AzurePage() => new() { ["api-version"] = "7.1", ["$top"] = "25" };
    private static string Escape(string value) => Uri.EscapeDataString(value);
    private static string Digest(string text) => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(text)));

    private sealed record Discovery(Guid ConnectionId, string? Kind, JsonObject? Context, string? Cursor);
    private sealed record Item(string Id, string Label, JsonObject Config);
    private sealed record Page(Item[] Items, bool HasMore, string? NextCursor);
    private sealed record Search(string Endpoint, string? Collection, string Pagination, Dictionary<string, string?> Query,
        Func<JsonNode, Item?> Convert, string? Prerequisite = null);
    private sealed record Response(JsonNode? Body, string? Continuation, string[] Links);
    private sealed record Cursor(int Page, int Offset, string? Token, DateTime Expires);
    private sealed record Fetch(Item[] Items, Cursor? Next);
}
