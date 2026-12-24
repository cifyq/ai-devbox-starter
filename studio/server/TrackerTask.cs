using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Studio.Server;

/// <summary>Trimmed Jira issue fields for agent steps, rebuilt from the verified run on every dispatch.</summary>
internal sealed record TrackerTask(string Provider, string TaskId, string Title, string Description, string? IssueType, string? Priority,
    string[] Labels)
{
    internal const int TitleLimit = 255, DescriptionLimit = 8000, InputBudget = 9000, LabelCount = 20, LabelLimit = 64, NameLimit = 100, AdfDepth = 32;

    private static readonly HashSet<string> Blocks = new(StringComparer.Ordinal)
    {
        "paragraph", "heading", "codeBlock", "blockquote", "listItem", "tableRow", "panel", "rule"
    };

    public static TrackerTask? FromRun(Runs.Run run)
    {
        try
        {
            return Build(run);
        }
        catch (Exception error) when (error is InvalidOperationException or FormatException or ArgumentException or JsonException)
        {
            // An unexpected payload shape means the raw input is used; it must never fail the step.
            return null;
        }
    }

    private static TrackerTask? Build(Runs.Run run)
    {
        var origin = run.Trigger;
        if (Text(origin?["provider"]) != "jira" || origin?["taskIdentity"] is not JsonObject taskIdentity ||
            Text(taskIdentity["taskId"]) is not { Length: > 0 } identity ||
            run.Input is not JsonObject payload || payload["issue"] is not JsonObject issue || Text(issue["key"]) != identity ||
            issue["fields"] is not JsonObject fields || Clean(Text(fields["summary"]), TitleLimit) is not { Length: > 0 } title)
            return null;
        var task = new TrackerTask("jira", identity, title, "", Name(fields["issuetype"]), Name(fields["priority"]), PlainLabels(fields["labels"]));
        var description = Clean(Flattened(fields["description"]), DescriptionLimit) ?? "";
        return task with { Description = Fit(description, InputBudget - Bytes(task.Input().ToJsonString(Measure)) - 64) };
    }

    public JsonObject Identity() => new() { ["provider"] = Provider, ["key"] = TaskId };

    public JsonObject Input()
    {
        var input = new JsonObject
        {
            ["provider"] = Provider, ["taskId"] = TaskId, ["task"] = Title, ["description"] = Description
        };
        if (IssueType is not null)
            input["issueType"] = IssueType;
        if (Priority is not null)
            input["priority"] = Priority;
        input["labels"] = new JsonArray(Labels.Select(label => (JsonNode?)JsonValue.Create(label)).ToArray());
        return input;
    }

    // The council cuts its workflow input at 10,000 UTF-8 bytes of sorted JSON, so the whole object stays below InputBudget.
    private static readonly JsonSerializerOptions Measure = new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    private static int Bytes(string json) => Encoding.UTF8.GetByteCount(json);

    private static string Fit(string description, int allowance)
    {
        var used = 0;
        for (var index = 0; index < description.Length; index++)
        {
            var pair = char.IsHighSurrogate(description[index]) && index + 1 < description.Length && char.IsLowSurrogate(description[index + 1]);
            var cost = description[index] switch
            {
                '"' or '\\' or '\n' or '\t' => 2,
                var character when character < 0x20 => 6,
                var character when character < 0x80 => 1,
                var character when character < 0x800 => 2,
                _ => pair ? 4 : 3
            };
            if (used + cost > allowance)
                return description[..index].TrimEnd();
            used += cost;
            if (pair)
                index++;
        }
        return description;
    }

    // The same field cleaning, shared with the panel's Jira pull so a pulled issue stores exactly what an agent would be given.
    internal static string? PlainDescription(JsonNode? node) => Clean(Flattened(node), DescriptionLimit);

    internal static string? PlainTitle(JsonNode? node) => Clean(Text(node), TitleLimit) is { Length: > 0 } title ? title : null;

    internal static string? PlainName(JsonNode? node) => Name(node);

    internal static string[] PlainLabels(JsonNode? node) => node is JsonArray array
        ? array.Select(label => Clean(Text(label), LabelLimit)).OfType<string>().Where(label => label.Length > 0).Take(LabelCount).ToArray()
        : [];

    private static string? Name(JsonNode? node) => node is JsonObject named && Clean(Text(named["name"]), NameLimit) is { Length: > 0 } name ? name : null;

    private static string? Flattened(JsonNode? node)
    {
        if (Text(node) is { } plain)
            return plain;
        if (node is not JsonObject { } document || Text(document["type"]) != "doc")
            return null;
        var builder = new StringBuilder();
        Flatten(document, builder, 0);
        return builder.ToString();
    }

    private static void Flatten(JsonNode? node, StringBuilder builder, int depth)
    {
        // Stop reading once the output is past the limit; Clean applies the exact cut.
        if (node is not JsonObject element || depth > AdfDepth || builder.Length > DescriptionLimit * 2)
            return;
        var type = Text(element["type"]);
        if (type == "text" && Text(element["text"]) is { } text)
            builder.Append(text);
        else if (type == "hardBreak")
            builder.Append('\n');
        else if (type == "mention" && element["attrs"] is JsonObject attributes && Text(attributes["text"]) is { } mention)
            builder.Append(mention);
        if (element["content"] is JsonArray children)
            foreach (var child in children)
                Flatten(child, builder, depth + 1);
        if (type is not null && Blocks.Contains(type) && builder.Length > 0 && builder[^1] != '\n')
            builder.Append('\n');
    }

    // Removes control, bidi-override and tag characters (keeping line feeds and tabs), trims, and cuts without splitting a surrogate pair.
    private static string? Clean(string? value, int limit)
    {
        if (value is null)
            return null;
        var builder = new StringBuilder(Math.Min(value.Length, limit + 1));
        for (var index = 0; index < value.Length; index++)
        {
            var character = value[index];
            // Tag characters U+E0000..U+E007F are the surrogate pair DB40 DC00..DC7F.
            if (character == '\udb40' && index + 1 < value.Length && value[index + 1] is >= '\udc00' and <= '\udc7f')
            {
                index++;
                continue;
            }
            if (char.IsControl(character) && character is not ('\n' or '\t') || character is >= '\u202a' and <= '\u202e' or
                >= '\u2066' and <= '\u2069' or '\u200e' or '\u200f')
                continue;
            builder.Append(character);
        }
        var cleaned = builder.ToString().Trim();
        if (cleaned.Length > limit)
        {
            var end = char.IsHighSurrogate(cleaned[limit - 1]) ? limit - 1 : limit;
            cleaned = cleaned[..end].TrimEnd();
        }
        return cleaned;
    }

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
