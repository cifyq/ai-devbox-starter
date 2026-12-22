using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

internal static class DeliveryReadiness
{
    private const string ConnectionRequired = "delivery_connection_required";
    private const string GrantRequired = "delivery_grant_required";

    internal static async Task<Readiness> Check(NpgsqlConnection db, Guid projectId, Guid? actorId, JsonObject graph,
        JsonObject source, JsonObject bindings, CancellationToken ct, bool explicitGithubCheckout = false)
    {
        if (ConnectionDefaults.GitProvider(source) is not { } provider)
            return new([], [], []);

        var checkout = source.Deserialize<SourceSpec>(Api.JsonOptions)!;
        var checkoutGrant = RepositoryGrants.CheckoutId(graph, checkout);
        var repositorySteps = RepositorySteps(graph).ToArray();
        var required = new List<RequiredConnection>();
        var writers = new List<RequiredConnection>();
        var problems = new List<RequiredGrant>();
        var coverage = new Dictionary<Guid, RepositoryGrants.GrantCoverage>();
        async Task<RepositoryGrants.GrantCoverage> Current(Guid grant)
        {
            if (!coverage.TryGetValue(grant, out var known))
                coverage[grant] = known = await RepositoryGrants.LocalCoverage(db, projectId, actorId, grant, checkout, ct);
            return known;
        }
        foreach (var (nodeId, type, config, unconditional) in repositorySteps)
        {
            if (unconditional && checkoutGrant is { } readId && !explicitGithubCheckout && Text(config["sourceConnection"]) is null &&
                !(await Current(readId)).CanCheckout && !problems.Any(problem => problem.Purpose == RepositoryGrants.Checkout))
                problems.Add(new(nodeId, RepositoryGrants.Checkout, provider));
            if (type != "deliver" || !RepositoryGrants.IsDelivery(config))
                continue;

            if (RepositoryGrants.ExplicitDeliveryId(config) is { } writer)
            {
                if (unconditional && !(await Current(writer)).CanWrite)
                    problems.Add(new(nodeId, RepositoryGrants.PullRequest, provider));
                continue;
            }
            if (checkoutGrant is { } inherited && Text(config["connection"]) is null)
            {
                var repository = await Current(inherited);
                if (repository.CanWrite)
                    continue;
                if (!repository.CanCheckout)
                {
                    if (unconditional && !problems.Any(problem => problem.Purpose == RepositoryGrants.Checkout))
                        problems.Add(new(nodeId, RepositoryGrants.Checkout, provider));
                    continue;
                }
            }
            var named = new RequiredConnection(nodeId, Text(config["connection"]) ?? "delivery", provider);
            writers.Add(named);
            if (unconditional)
                required.Add(named);
        }

        var ids = required.Select(item => ConnectionId(bindings[item.Alias])).OfType<Guid>().Distinct().ToArray();
        var eligible = ids.Length == 0 ? [] : (await db.Query("""
            SELECT id FROM studio_connections WHERE project_id=@p0 AND (owner_id IS NULL OR owner_id=@p1::uuid)
                AND id=ANY(@p2) AND provider=@p3 AND auth_mode='key' AND endpoint IS NULL
            """, row => row.GetGuid(0), ct, projectId, actorId, ids, provider)).ToHashSet();
        return new(required.Where(item => ConnectionId(bindings[item.Alias]) is not { } id || !eligible.Contains(id)).ToArray(),
            problems.ToArray(), writers.ToArray());
    }

    private static IEnumerable<(string NodeId, string Type, JsonObject Config, bool Unconditional)> RepositorySteps(JsonObject graph)
    {
        var nodes = graph["nodes"]!.AsArray().OfType<JsonObject>().ToDictionary(node => node["id"]!.GetValue<string>());
        var edges = graph["edges"]!.AsArray().OfType<JsonObject>().ToLookup(edge => edge["source"]!.GetValue<string>(),
            edge => (Target: edge["target"]!.GetValue<string>(), When: Text(edge["when"])));
        var trigger = nodes.Single(pair => Text(pair.Value["type"]) == "trigger").Key;
        foreach (var (id, node) in nodes)
        {
            if (Text(node["type"]) is not ("council" or "coder" or "reviewer" or "test" or "deliver") || node["config"] is not JsonObject config)
                continue;
            var memo = new Dictionary<string, bool>(StringComparer.Ordinal);
            bool Reaches(string from)
            {
                if (from == id)
                    return true;
                if (memo.TryGetValue(from, out var guaranteed))
                    return guaranteed;
                var type = Text(nodes[from]["type"]);
                var outgoing = edges[from];
                return memo[from] = type != "approval" &&
                    (outgoing.Any(edge => edge.When is null && Reaches(edge.Target)) || type == "condition" &&
                        outgoing.Any(edge => edge.When == "true" && Reaches(edge.Target)) &&
                        outgoing.Any(edge => edge.When == "false" && Reaches(edge.Target)));
            }
            yield return (id, node["type"]!.GetValue<string>(), config, Reaches(trigger));
        }
    }

    internal static bool IsPreflight(JsonNode? step) => Text(step?["output"]?["errorCode"]) is ConnectionRequired or GrantRequired;

    internal static string GrantMessage(string purpose) => purpose == RepositoryGrants.Checkout
        ? "The workflow's repository checkout grant is unavailable for this run. Edit the workflow repository or restore its access, then republish it if you changed the workflow."
        : "The workflow's configured pull-request grant is unavailable for this run. Edit the delivery step or restore the grant's write access, then republish it if you changed the workflow.";

    private static JsonObject WaitingOutput(JsonObject output) => new()
    {
        ["status"] = "waiting_connection",
        ["output"] = output
    };

    private static string? Text(JsonNode? value) => value is JsonValue json && json.TryGetValue<string>(out var text) &&
        !string.IsNullOrWhiteSpace(text) ? text : null;
    private static Guid? ConnectionId(JsonNode? value) => Guid.TryParse(Text(value), out var id) ? id : null;

    internal sealed record Readiness(RequiredConnection[] Connections, RequiredGrant[] Grants, RequiredConnection[] Writers)
    {
        internal (string NodeId, JsonObject Step)? Blocker() => Grants.FirstOrDefault() is { } grant
            ? (grant.NodeId, WaitingOutput(new JsonObject
            {
                ["summary"] = GrantMessage(grant.Purpose), ["errorCode"] = GrantRequired,
                ["purpose"] = grant.Purpose, ["provider"] = grant.Provider, ["aliases"] = new JsonArray()
            }))
            : Connections.FirstOrDefault() is { } connection ? (connection.NodeId, WaitingOutput(new JsonObject
            {
                ["summary"] = "Set the pull-request delivery connection before this workflow starts.", ["errorCode"] = ConnectionRequired,
                ["aliases"] = new JsonArray(connection.Alias), ["provider"] = connection.Provider
            })) : null;
    }

    internal sealed record RequiredConnection(string NodeId, string Alias, string Provider);
    internal sealed record RequiredGrant(string NodeId, string Purpose, string Provider);
}
