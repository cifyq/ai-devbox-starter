using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace Studio.Server;

internal sealed partial class ExternalActions
{
    internal const string JiraReconnect = "Jira bağlantısını Proje kaynakları bölümünde yeniden bağlayın.";
    internal const string JiraSiteMismatch = "Bağlı Jira hesabı bu Jira sitesine erişemiyor. Jira bağlantısını Proje kaynakları bölümünde yeniden bağlayın.";
    internal const string JiraUnavailable = "Jira’ya şu anda ulaşılamıyor. Biraz sonra yeniden deneyin.";
    internal const string JiraMismatch = "Jira bu görevi bağlı kaynağın projesi ve sitesiyle eşleştiremedi.";

    internal sealed record JiraPull(JsonObject Input, string Key, string Title, string? IssueType, string? Status, string Url);

    /// <summary>Reads one issue as the actor and projects it into the webhook-shaped run input. Nothing from the reply is trusted beyond the whitelist.</summary>
    internal async Task<JiraPull> FetchJiraIssue(Guid projectId, Guid actorId, ExternalResources.Resource resource, string key, CancellationToken ct)
    {
        var cloud = ExternalResources.Text(resource.Config, "cloudId", 40);
        var project = ExternalResources.Text(resource.Config, "projectKey", 250);
        if (!Guid.TryParse(cloud, out _) || resource.ConnectionId is not { } connectionId)
            throw ApiError.Conflict(JiraReconnect);
        ExternalResources.Credential? credential;
        await using (var db = await store.Open(ct))
            credential = await ExternalResources.FindConnection(db, projectId, connectionId, actorId, ct);
        if (credential is not { Provider: "jira", Endpoint: null })
            throw ApiError.Conflict(JiraReconnect);
        var token = credential.AuthMode == "oauth"
            ? services.GetService<IExternalTokenSource>() is { } source ? await source.AccessToken(projectId, connectionId, actorId, ct) : null
            : settings.Decrypt(credential.EncryptedSecret, Connections.ConnectionContext(projectId, connectionId));
        if (string.IsNullOrWhiteSpace(token) || token.Any(char.IsControl))
            throw ApiError.Conflict(JiraReconnect);

        using var client = clients.CreateClient(ClientName);
        var provider = new Provider(client, resource, token, credential.AuthMode);
        JsonObject? issue;
        try
        {
            try
            {
                await ValidateJiraTaskSite(provider, ct);
            }
            catch (ApiError)
            {
                throw ApiError.Conflict(JiraSiteMismatch);
            }
            var path = $"https://api.atlassian.com/ex/jira/{Escape(cloud)}/rest/api/3/issue/{Escape(key)}" +
                "?fields=summary,description,issuetype,priority,labels,project,status";
            issue = (await provider.Call(HttpMethod.Get, path, ct)).Body as JsonObject;
        }
        catch (ProviderFailure error)
        {
            throw error.Status switch
            {
                401 => ApiError.Conflict(JiraReconnect),
                403 => ApiError.Conflict("Bağlı Jira hesabının bu görevi okuma izni yok."),
                404 => ApiError.Missing($"Jira’da {key} bulunamadı veya bağlı hesap bu görevi göremiyor."),
                _ => new ApiError(502, JiraUnavailable)
            };
        }
        if (issue?["fields"] is not JsonObject fields || Read(issue["key"]) is not { } returned || Read(issue["id"]) is not { } id ||
            !NumericIssueId().IsMatch(id))
            throw new ApiError(502, JiraUnavailable);
        if (returned != key)
            throw ApiError.Conflict(JiraIssue().IsMatch(returned)
                ? $"Jira bu görevi {returned} olarak döndürdü; o numarayı girin." : JiraUnavailable);
        if (fields["project"] is not JsonObject projectNode || Read(projectNode["key"]) != project || TrackerTask.PlainTitle(fields["summary"]) is not { } title)
            throw ApiError.Conflict(JiraMismatch);

        var stored = new JsonObject
        {
            ["summary"] = title,
            ["description"] = TrackerTask.PlainDescription(fields["description"]) ?? "",
            ["labels"] = new JsonArray(TrackerTask.PlainLabels(fields["labels"]).Select(label => (JsonNode?)JsonValue.Create(label)).ToArray()),
            ["project"] = new JsonObject { ["key"] = project }
        };
        var issueType = TrackerTask.PlainName(fields["issuetype"]);
        var priority = TrackerTask.PlainName(fields["priority"]);
        var status = TrackerTask.PlainName(fields["status"]);
        foreach (var (name, value) in new[] { ("issuetype", issueType), ("priority", priority), ("status", status) })
            if (value is not null)
                stored[name] = new JsonObject { ["name"] = value };
        var input = new JsonObject
        {
            ["webhookEvent"] = "studio:jira_issue_pulled",
            ["issue"] = new JsonObject
            {
                ["id"] = id, ["key"] = key,
                // Built from the registered Cloud ID and Jira's numeric id; the reply's own URLs are never used.
                ["self"] = $"https://api.atlassian.com/ex/jira/{cloud}/rest/api/3/issue/{id}",
                ["fields"] = stored
            }
        };
        if (TaskOrigin.VerifyJira(resource.Config, input) != key)
            throw ApiError.Conflict(JiraMismatch);
        var site = Read(resource.Config["siteUrl"])!.TrimEnd('/');
        return new JiraPull(input, key, title, issueType, status, $"{site}/browse/{Escape(key)}");
    }

    [GeneratedRegex(@"\A[1-9][0-9]{0,19}\z", RegexOptions.CultureInvariant)]
    private static partial Regex NumericIssueId();
}
