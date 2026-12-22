using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal static class GitHubAutomationReadiness
{
    public static async Task<Readiness> Check(NpgsqlConnection db, Guid projectId, Flows.Published published, Settings settings,
        CancellationToken ct)
    {
        var graph = published.Graph!;
        SourceSpec source;
        try
        {
            source = settings.Approve(published.Source.Deserialize<SourceSpec>(Api.JsonOptions));
        }
        catch (ApiError)
        {
            return new("Studio’da onaylanan GitHub deposunu seçip iş akışını yeniden yayımlayın.");
        }
        try
        {
            await Flows.RequireIssueRepositoryGrants(db, projectId, graph, published.Source, ct);
        }
        catch (ApiError)
        {
            return new("İş akışının proje kapsamlı depo okuma ve çekme isteği yetkilerini kontrol edin, ardından iş akışını yeniden yayımlayın.");
        }
        await Flows.ApplyNativeDefaults(db, projectId, null, published, ct);
        var checkoutGrant = RepositoryGrants.CheckoutId(graph, source);
        var inheritedWriter = checkoutGrant is { } grantId &&
            (await RepositoryGrants.LocalCoverage(db, projectId, null, grantId, source, ct)).CanWrite;
        var requirements = Requirements(published, checkoutGrant is not null, inheritedWriter).ToArray();
        var ids = requirements.Select(requirement => requirement.Id).OfType<Guid>().Distinct().ToArray();
        var connections = (await db.Query("""
            SELECT id,provider,auth_mode,endpoint FROM studio_connections
            WHERE project_id=@p0 AND owner_id IS NULL AND id=ANY(@p1) AND auth_mode IN ('key','device')
            """, row => new Connection(row.GetGuid(0), row.GetString(1), row.GetString(2), row.OptionalString(3)), ct, projectId, ids))
            .ToDictionary(connection => connection.Id);
        foreach (var requirement in requirements)
        {
            if (requirement.Id is { } id && connections.TryGetValue(id, out var connection) &&
                (requirement.Provider is null || connection.Provider == requirement.Provider) &&
                (requirement.Provider != "github" || connection is { AuthMode: "key", Endpoint: null }))
                continue;
            return requirement.Pinned
                ? new("Ajan profilinin paylaşılan proje bağlantılarını güncelleyin ve iş akışını yeniden yayımlayın.")
                : new($"İş akışında “{requirement.Alias}” için bir paylaşılan proje bağlantısı seçin ve yeniden yayımlayın.");
        }
        return new(HasProjectCheckout: checkoutGrant is not null || requirements.Any(requirement => requirement.Checkout),
            CheckoutGrantId: checkoutGrant);
    }

    private static IEnumerable<Requirement> Requirements(Flows.Published published, bool checkoutGrant, bool inheritedWriter)
    {
        var graph = published.Graph!;
        var workflowCheckout = WorkflowSource.CheckoutAlias(graph);
        foreach (var node in graph["nodes"]!.AsArray().OfType<JsonObject>())
        {
            var type = Text(node["type"])!;
            if (type is "trigger" or "transform" or "condition" or "approval" or "join" or "action" or "subflow")
                continue;

            var config = node["config"]?.DeepClone().AsObject() ?? new JsonObject();
            var snapshot = published.AgentProfiles?[Text(node["id"])!] as JsonObject;
            var pinned = AgentProfiles.Prepare(config, snapshot);
            if (!checkoutGrant && RunWorker.UsesCheckout(type) && Text(config["sourceConnection"]) is null)
                config["sourceConnection"] = workflowCheckout;
            var writes = type == "deliver" && RepositoryGrants.IsDelivery(config);
            var deliveryGrant = writes && (RepositoryGrants.ExplicitDeliveryId(config) is not null ||
                inheritedWriter && Text(config["connection"]) is null);
            var codexOnly = type == "council" && Text(config["mode"]) == Graph.CodexOnlyCouncilMode;
            var aliases = RunWorker.ConnectionAliases(type, config, codexOnly, deliveryGrant);

            var sourceAlias = Text(config["sourceConnection"]);
            var primaryAlias = Text(config["connection"]);
            foreach (var alias in aliases)
            {
                var checkout = sourceAlias == alias && RunWorker.UsesCheckout(type);
                var provider = checkout || writes && primaryAlias == alias ? "github" :
                    type == "council" && Text(config["connections"]?["codex"]) == alias ? "codex" :
                    type == "council" && Text(config["connections"]?["claude"]) == alias ? "claude" :
                    type is "coder" or "reviewer" or "staff" && primaryAlias == alias ? Text(config["agent"]) : null;
                if (pinned.TryGetValue(alias, out var grant))
                    yield return new(alias, grant, provider, checkout, Pinned: true);
                else
                    yield return new(alias, Guid.TryParse(Text(published.Bindings[alias]), out var id) ? id : null, provider, checkout);
            }
            foreach (var (alias, id) in pinned)
                if (!aliases.Contains(alias))
                    yield return new(alias, id, null, Checkout: false, Pinned: true);
        }
    }

    private static string? Text(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) && !string.IsNullOrWhiteSpace(text) ? text : null;

    internal sealed record Readiness(string? Reason = null, bool HasProjectCheckout = false, Guid? CheckoutGrantId = null);
    private sealed record Requirement(string Alias, Guid? Id, string? Provider, bool Checkout, bool Pinned = false);
    private sealed record Connection(Guid Id, string Provider, string AuthMode, string? Endpoint);
}
