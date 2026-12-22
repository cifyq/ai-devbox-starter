using System.Globalization;
using System.Text.Json.Nodes;

namespace Studio.Server;

internal sealed record GitHubIssueTask(string Repository, int IssueNumber, string Title, string Description)
{
    internal const string RequiresWebhook = "This workflow starts from a signed GitHub issue opened webhook.";

    public static string? CheckoutRepository(JsonObject source) => Text(source["kind"]) == "git" &&
        GitHubSource.TryRepository(Text(source["location"])) is { } repository && ValidRepository(repository) ? repository : null;

    public static GitHubIssueTask? FromEvent(JsonNode? input, JsonObject source)
    {
        if (input is not JsonObject payload || Text(payload["action"]) != "opened" ||
            payload["repository"] is not JsonObject repository || payload["issue"] is not JsonObject issue ||
            issue["pull_request"] is not null || Text(repository["full_name"]) is not { } fullName || !ValidRepository(fullName) ||
            !Same(fullName, CheckoutRepository(source)) || PositiveNumber(issue["number"]) is not int number ||
            payload.TryGetPropertyValue("number", out var outerNumber) && PositiveNumber(outerNumber) != number ||
            Text(issue["title"]) is not { } title || string.IsNullOrWhiteSpace(title) ||
            issue["body"] is { } body && Text(body) is null)
            return null;

        var names = fullName.Split('/');
        var html = $"https://github.com/{fullName}";
        var api = $"https://api.github.com/repos/{fullName}";
        var issuePath = "/issues/" + number.ToString(CultureInfo.InvariantCulture);
        if (!MatchesIfPresent(repository, "name", names[1]) ||
            repository.TryGetPropertyValue("owner", out var owner) && (owner is not JsonObject account ||
                !Same(Text(account["login"]), names[0])) ||
            !MatchesIfPresent(repository, "html_url", html) || !MatchesIfPresent(repository, "url", api) ||
            !MatchesIfPresent(issue, "html_url", html + issuePath) || !MatchesIfPresent(issue, "url", api + issuePath) ||
            !MatchesIfPresent(issue, "repository_url", api))
            return null;

        return new GitHubIssueTask(fullName, number, title, Text(issue["body"]) ?? "");
    }

    public static GitHubIssueTask? FromRun(Runs.Run run) => FromOrigin(run.Trigger, run.Input, run.Source);

    public static GitHubIssueTask? FromOrigin(JsonObject? origin, JsonNode? input, JsonObject source)
    {
        if (Text(origin?["provider"]) != "github" || origin?["githubIssue"] is not JsonObject identity ||
            FromEvent(input, source) is not { } issue || Text(identity["repository"]) != issue.Repository ||
            PositiveNumber(identity["issueNumber"]) != issue.IssueNumber)
            return null;
        return issue;
    }

    public JsonObject Identity() => new() { ["repository"] = Repository, ["issueNumber"] = IssueNumber };

    public JsonObject Input() => new()
    {
        ["repository"] = Repository, ["issueNumber"] = IssueNumber, ["task"] = Title, ["description"] = Description
    };

    private static bool ValidRepository(string value) => value.All(char.IsAscii) && GitHubSource.IsRepositoryName(value);

    private static bool MatchesIfPresent(JsonObject data, string name, string expected) =>
        !data.TryGetPropertyValue(name, out var value) || Same(Text(value), expected);

    private static bool Same(string? left, string? right) => string.Equals(left, right, StringComparison.OrdinalIgnoreCase);

    private static int? PositiveNumber(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<int>(out var number) && number > 0 ? number : null;

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
