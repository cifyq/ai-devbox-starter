using System.Net;
using System.Text.Json.Nodes;

namespace Studio.Server;

internal sealed partial class ExternalActions
{
    private static string EvidenceText(JsonObject inputs)
    {
        var parts = new List<string>();
        Add("", Read(inputs["text"]));
        Add("Test evidence: ", Read(inputs["testSummary"]));
        if (inputs["revision"] is not null)
            Add("Revision: ", Revision(inputs["revision"]));
        foreach (var (label, field) in new[] { ("Task: ", "taskUrl"), ("Pull request: ", "pullRequestUrl") })
        {
            if (inputs[field] is null)
                continue;
            var link = Field(inputs, field, 1500);
            if (!Uri.TryCreate(link, UriKind.Absolute, out var url) || url.Scheme != "https" || url.UserInfo.Length != 0)
                throw ApiError.BadRequest("Workflow evidence links must use HTTPS without credentials.");
            Add(label, link);
        }
        return string.Join("\n", parts);

        void Add(string prefix, string? text)
        {
            if (text is not null && !string.IsNullOrWhiteSpace(text))
                parts.Add(prefix + text);
        }
    }

    private static string RunLink(RunQueue.Claim claim)
    {
        var configured = Environment.GetEnvironmentVariable("STUDIO_PUBLIC_URL");
        return Uri.TryCreate(configured, UriKind.Absolute, out var url) && url.Scheme == "https" &&
            url.UserInfo.Length == 0 && url.Query.Length == 0 && url.Fragment.Length == 0
            ? url.AbsoluteUri + $"?project={claim.ProjectId}&view=runs&run={claim.Run.Id}" : claim.Run.Id.ToString();
    }

    private static async Task<ActionOutcome> CommentOnTask(Provider provider, RunQueue.Claim claim, JsonObject inputs, Guid operation,
        JsonObject? receipt, bool reconcile, CancellationToken ct)
    {
        var task = OriginTask(provider, claim.Run.Trigger, inputs);
        var marker = $"[Studio operation {operation:N}]";
        var content = $"Studio run: {RunLink(claim)}\n{EvidenceText(inputs)}".TrimEnd() + $"\n\n{marker}";
        if (content.Length > 12_000 || provider.ContainsToken(content) ||
            content.Any(character => char.IsControl(character) && character is not ('\r' or '\n' or '\t')))
            throw ApiError.BadRequest("Provide bounded task evidence without credentials or control characters.");

        var output = new JsonObject { ["taskId"] = task };
        var providerId = provider.Resource.Provider;
        string comments;
        object submission;
        string listKey = "";
        if (providerId == "github")
        {
            if (!NumericTask().IsMatch(task))
                throw ApiError.BadRequest("Use the exact GitHub issue number.");
            var issuePath = provider.GitHubApi + "/issues/" + task;
            var issue = (await provider.Call(HttpMethod.Get, issuePath, ct)).Body;
            if (Number(issue?["number"]).ToString() != task || issue?["pull_request"] is not null ||
                !string.Equals(Read(issue?["repository_url"]), provider.GitHubApi, StringComparison.OrdinalIgnoreCase))
                throw new ProviderFailure("GitHub returned a different issue.");
            output["url"] = provider.GitHubWeb + "/issues/" + task;
            comments = issuePath + "/comments";
            submission = new { body = content };
        }
        else if (providerId == "jira")
        {
            var project = Field(provider.Config, "projectKey");
            if (!JiraIssue().IsMatch(task) || !task.StartsWith(project + "-", StringComparison.Ordinal))
                throw ApiError.BadRequest("The Jira issue is outside the registered project.");
            await ValidateJiraTaskSite(provider, ct);
            var issuePath = $"https://api.atlassian.com/ex/jira/{Escape(Field(provider.Config, "cloudId"))}/rest/api/3/issue/{Escape(task)}";
            var issue = (await provider.Call(HttpMethod.Get, issuePath + "?fields=project", ct)).Body;
            if (Read(issue?["key"]) != task || Read(issue?["fields"]?["project"]?["key"]) != project)
                throw new ProviderFailure("Jira returned a different issue.");
            if (Read(provider.Config["siteUrl"]) is { } site)
                output["url"] = site.TrimEnd('/') + "/browse/" + Escape(task);
            comments = issuePath + "/comment";
            listKey = "comments";
            submission = new { body = new { type = "doc", version = 1, content = content.Split('\n', StringSplitOptions.RemoveEmptyEntries)
                .Select(line => new { type = "paragraph", content = new[] { new { type = "text", text = line.TrimEnd('\r') } } }).ToArray() } };
        }
        else
        {
            if (!NumericTask().IsMatch(task))
                throw ApiError.BadRequest("Use the exact Azure Boards work item number.");
            var issuePath = provider.Azure + "/_apis/wit/workitems/" + task;
            var issue = (await provider.Call(HttpMethod.Get, issuePath + "?fields=System.TeamProject&api-version=7.1", ct)).Body;
            if (Number(issue?["id"]).ToString() != task || !string.Equals(Read(issue?["fields"]?["System.TeamProject"]),
                Field(provider.Config, "project"), StringComparison.OrdinalIgnoreCase))
                throw new ProviderFailure("Azure Boards returned a different work item.");
            output["url"] = provider.Azure + "/_workitems/edit/" + task;
            comments = issuePath + "/comments?api-version=7.1-preview.4";
            listKey = "comments";
            submission = new { text = WebUtility.HtmlEncode(content).Replace("\n", "<br />", StringComparison.Ordinal) };
        }

        JsonNode? comment;
        if (reconcile)
        {
            var query = providerId switch
            {
                "github" => comments + "?per_page=100&direction=desc",
                "jira" => comments + "?maxResults=100&orderBy=-created",
                _ => comments + "&$top=100"
            };
            var listed = (await provider.Call(HttpMethod.Get, query, ct)).Body;
            var values = (listKey == "" ? listed : listed?[listKey]) as JsonArray;
            var matches = values?.OfType<JsonObject>()
                .Where(value => value[providerId == "azure-devops" ? "text" : "body"]?.ToJsonString()
                    .Contains(marker, StringComparison.Ordinal) == true).Take(2).ToArray();
            if (matches is not { Length: 1 })
                return Result("uncertain", "No unique note for this Studio operation was confirmed. Inspect the task before adding another.",
                    receipt, output);
            comment = matches[0];
        }
        else
        {
            comment = (await provider.Call(HttpMethod.Post, comments, ct, submission)).Body;
        }

        var id = Read(comment?["id"]) ?? PositiveNumber(comment?["id"])?.ToString();
        if (id is not { Length: > 0 and <= 200 })
            return Result("uncertain", "The provider did not confirm a comment identifier.", receipt, output);
        output["commentId"] = id;
        return Result("succeeded", "Studio evidence was recorded on the originating task.", new JsonObject { ["commentId"] = id }, output);
    }
}
