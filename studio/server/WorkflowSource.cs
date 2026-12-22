using System.Text.Json.Nodes;

namespace Studio.Server;

internal static class WorkflowSource
{
    public static JsonObject Effective(JsonObject graph, JsonObject projectSource) =>
        Repository(graph) ?? projectSource;

    public static string? CheckoutAlias(JsonObject graph) =>
        Text(TriggerConfigs(graph).FirstOrDefault()?["repositoryConnection"]);

    internal static bool HasRepositoryOverride(JsonObject graph) => Repository(graph) is not null || RepositoryGrants.TriggerId(graph) is not null;

    public static void ApproveChange(JsonObject graph, JsonObject? previous, Projects.Project project, User actor, Settings settings)
    {
        foreach (var config in TriggerConfigs(graph))
        {
            if (config["repositoryConnection"] is { } connection &&
                (Text(connection) is not { } alias || Api.Name(alias) != alias))
                throw ApiError.BadRequest("Use a named repository connection alias without leading or trailing spaces.");
            if (config["repository"] is { } repository)
                config["repository"] = JsonNode.Parse(Api.Json(ApproveRepository(repository, settings)));
        }
        if ((!JsonNode.DeepEquals(Repository(graph), Repository(previous)) ||
             RepositoryGrants.TriggerId(graph) != RepositoryGrants.TriggerId(previous)) && (!actor.IsAdmin || project.Role != "owner"))
            throw ApiError.Forbidden("A Studio administrator who owns this project must approve workflow repositories.");
    }

    private static JsonObject? Repository(JsonObject? graph)
    {
        var repositories = TriggerConfigs(graph).Select(config => config["repository"]).OfType<JsonObject>().Take(2).ToArray();
        if (repositories.Length > 1)
            throw ApiError.BadRequest("Specify only one workflow repository on the starting trigger.");
        return repositories.SingleOrDefault();
    }

    private static IEnumerable<JsonObject> TriggerConfigs(JsonObject? graph) =>
        (graph?["nodes"] as JsonArray ?? []).OfType<JsonObject>()
            .Where(node => Text(node["type"]) == "trigger").Select(node => node["config"]).OfType<JsonObject>();

    private static SourceSpec ApproveRepository(JsonNode repository, Settings settings)
    {
        if (repository is not JsonObject fields || fields.Any(pair => pair.Key is not ("kind" or "location" or "ref")) ||
            Text(fields["kind"]) != "git" || Text(fields["location"]) is not { } location ||
            fields["ref"] is not null && Text(fields["ref"]) is null)
            throw ApiError.BadRequest("Use a Git workflow repository with a location and an optional ref.");

        var approved = settings.Approve(new SourceSpec("git", location, Text(fields["ref"])));
        var uri = new Uri(approved.Location!);
        var origin = $"https://{uri.IdnHost}/";
        if (!location.StartsWith(origin, StringComparison.OrdinalIgnoreCase))
            throw InvalidLocation();
        var path = location[origin.Length..];
        var segments = path.TrimEnd('/').Split('/');
        if (segments.Select(Uri.UnescapeDataString).Any(segment => segment is "" or "." or ".." ||
            segment.Trim() != segment || segment.IndexOfAny(['/', '\\', '?', '#', '%']) >= 0 || segment.Any(char.IsControl)))
            throw InvalidLocation();

        var canonical = uri.IdnHost switch
        {
            "github.com" when segments.Length == 2 => $"{origin}{GitHubSource.Repository(approved.Location!)}.git",
            "dev.azure.com" when segments is [_, _, "_git", _] =>
                origin + string.Join('/', segments.Select(segment => Uri.EscapeDataString(Uri.UnescapeDataString(segment)))),
            _ => throw InvalidLocation()
        };
        return approved with { Location = canonical };
    }

    private static ApiError InvalidLocation() => ApiError.BadRequest(
        "Use https://github.com/owner/repository.git or https://dev.azure.com/organization/project/_git/repository.");

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
