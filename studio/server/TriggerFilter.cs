using System.Text.Json.Nodes;

namespace Studio.Server;

internal static class TriggerFilter
{
    public static JsonObject Validate(string provider, JsonObject? filter)
    {
        filter ??= new JsonObject();
        foreach (var (key, value) in filter)
        {
            if (key is not ("event" or "repository" or "type" or "state" or "label") ||
                Text(value) is not { Length: > 0 and <= 200 } text || text.Trim() != text || text.Any(char.IsControl))
                throw ApiError.BadRequest("Trigger filters accept event, repository, type, state and label as exact text values of up to 200 characters.");
        }
        if (Text(filter["event"]) is { } selected && !SupportsEvent(provider, selected))
            throw ApiError.BadRequest("Choose an event supported by this trigger provider.");
        return filter;
    }

    public static bool Matches(string provider, JsonObject filter, JsonNode? input, string? githubEvent = null, bool issueTask = false)
    {
        return provider switch
        {
            "github" => githubEvent == "issues" && Get(input, "issue") is JsonObject issue && GitHub(filter, input, issue, issueTask),
            "jira" => Get(input, "issue") is JsonObject jiraIssue && Jira(filter, input, jiraIssue),
            "azure" => Azure(filter, input),
            _ => Generic(filter, input)
        };
    }

    private static bool SupportsEvent(string provider, string selected) => provider switch
    {
        "github" => selected is "opened" or "labeled" or "reopened",
        "jira" => selected is "jira:issue_created" or "jira:issue_updated",
        "azure" => selected is "workitem.created" or "workitem.updated",
        _ => true
    };

    private static bool GitHub(JsonObject filter, JsonNode? input, JsonObject issue, bool issueTask)
    {
        var action = Text(Get(input, "action"));
        return action == (Text(filter["event"]) ?? "opened") &&
            Text(issue["author_association"]) is ("OWNER" or "MEMBER" or "COLLABORATOR") &&
            Field(filter, "repository", Get(Get(input, "repository"), "full_name"),
                issueTask ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal) &&
            Field(filter, "type", Get(issue["type"], "name")) && Field(filter, "state", issue["state"]) &&
            (Text(filter["label"]) is not { } label || (action == "labeled"
                ? Text(Get(Get(input, "label"), "name")) == label
                : HasLabel(issue["labels"], label, item => Text(Get(item, "name")))));
    }

    private static bool Jira(JsonObject filter, JsonNode? input, JsonObject issue)
    {
        var fields = issue["fields"];
        return Text(Get(input, "webhookEvent")) == (Text(filter["event"]) ?? "jira:issue_created") &&
            Field(filter, "repository", Get(Get(fields, "project"), "key")) &&
            Field(filter, "type", Get(Get(fields, "issuetype"), "name")) &&
            Field(filter, "state", Get(Get(fields, "status"), "name")) &&
            (Text(filter["label"]) is not { } label || HasLabel(Get(fields, "labels"), label, Text));
    }

    private static bool Azure(JsonObject filter, JsonNode? input)
    {
        var resource = Get(input, "resource");
        return Text(Get(input, "eventType")) == (Text(filter["event"]) ?? "workitem.created") &&
            Field(filter, "repository", WorkItemField(resource, "System.TeamProject")) &&
            Field(filter, "type", WorkItemField(resource, "System.WorkItemType")) &&
            Field(filter, "state", WorkItemField(resource, "System.State")) &&
            (Text(filter["label"]) is not { } label || Text(WorkItemField(resource, "System.Tags"))
                ?.Split(';', StringSplitOptions.TrimEntries).Contains(label, StringComparer.Ordinal) == true);
    }

    internal static JsonNode? WorkItemField(JsonNode? resource, string field)
    {
        // Azure updates may include a delta in fields and a full snapshot in revision.fields.
        // A present delta is authoritative, including when the field was removed.
        if (Get(resource, "fields") is JsonObject fields && fields.TryGetPropertyValue(field, out var changed))
            return changed is JsonObject delta ? delta["newValue"] : changed;
        return Get(Get(Get(resource, "revision"), "fields"), field);
    }

    private static bool Generic(JsonObject filter, JsonNode? input) =>
        Field(filter, "event", Get(input, "event")) && Field(filter, "repository", Get(input, "repository")) &&
        Field(filter, "type", Get(input, "type")) && Field(filter, "state", Get(input, "state")) &&
        (Text(filter["label"]) is not { } label || Text(Get(input, "label")) == label || HasLabel(Get(input, "labels"), label, Text));

    private static bool Field(JsonObject filter, string name, JsonNode? actual, StringComparison comparison = StringComparison.Ordinal) =>
        Text(filter[name]) is not { } expected || string.Equals(Text(actual), expected, comparison);

    private static bool HasLabel(JsonNode? labels, string expected, Func<JsonNode?, string?> value) =>
        labels is JsonArray array && array.Any(item => value(item) == expected);

    private static JsonNode? Get(JsonNode? node, string key) => node is JsonObject obj ? obj[key] : null;

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
