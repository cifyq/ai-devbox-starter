using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

internal static class GitDefaultOriginsMigration
{
    internal static async Task Backfill(NpgsqlConnection db, CancellationToken ct)
    {
        var rows = await db.Query("""
            SELECT 'version',v.project_id,v.flow_id,v.version,NULL::uuid,v.graph,v.bindings
            FROM studio_versions v WHERE v.git_default_sources IS NULL
            UNION ALL
            SELECT 'version-personal',v.project_id,v.flow_id,v.version,d.user_id,v.graph,d.bindings
            FROM studio_version_personal_defaults d JOIN studio_versions v USING(project_id,flow_id,version)
            WHERE d.git_default_sources IS NULL
            UNION ALL
            SELECT 'flow',f.project_id,f.id,v.version,NULL::uuid,f.draft,f.bindings
            FROM studio_flows f LEFT JOIN studio_versions v ON v.project_id=f.project_id AND v.flow_id=f.id AND v.revision=f.revision
            WHERE f.git_default_sources IS NULL
            UNION ALL
            SELECT 'flow-personal',f.project_id,f.id,v.version,d.user_id,f.draft,d.bindings
            FROM studio_flow_personal_defaults d JOIN studio_flows f ON (f.project_id,f.id)=(d.project_id,d.flow_id)
            LEFT JOIN studio_versions v ON v.project_id=f.project_id AND v.flow_id=f.id AND v.revision=f.revision
            WHERE d.git_default_sources IS NULL
            """, row => new Historical(row.GetString(0), row.GetGuid(1), row.GetGuid(2), row.OptionalInt(3), row.OptionalId(4),
            row.Object(5), row.Object(6)), ct);
        if (rows.Count == 0)
            return;

        var flowIds = rows.Where(row => row.Version is not null).Select(row => row.Flow).Distinct().ToArray();
        var evidence = (await db.Query("""
            SELECT project_id,flow_id,version,actor_id,source,bindings,
                ARRAY(SELECT key FROM jsonb_each(steps) WHERE value->>'status'='succeeded'),
                coalesce(origin->>'explicitGithubCheckout'='true', false)
            FROM studio_runs
            WHERE flow_id=ANY(@p0) AND status='succeeded'
            """, row => new Evidence(row.GetGuid(0), row.GetGuid(1), row.GetInt32(2), row.OptionalId(3), row.Object(4), row.Object(5),
                row.GetFieldValue<string[]>(6).ToHashSet(StringComparer.Ordinal), row.GetBoolean(7)),
            ct, flowIds)).ToLookup(run => (run.Project, run.Flow, Version: (int?)run.Version));
        foreach (var row in rows)
        {
            var history = evidence[(row.Project, row.Flow, row.Version)].Where(run => row.Actor is null || run.Actor == row.Actor).ToArray();
            var pinned = ConnectionDefaults.RepositoryIdentity(WorkflowSource.Effective(row.Graph, new JsonObject()));
            var uses = ConnectionDefaults.GitAliasUses(row.Graph).ToLookup(use => use.Alias, StringComparer.Ordinal);
            var origins = new JsonObject();
            foreach (var (alias, id) in row.Bindings)
            {
                var observed = history.Where(run => JsonNode.DeepEquals(run.Bindings[alias], id) && uses[alias].Any(use =>
                    run.Completed.Contains(use.NodeId) && (use.Checkout ? !run.ExplicitCheckout : use.Named ||
                        RepositoryGrants.CheckoutId(row.Graph, run.Source.Deserialize<SourceSpec>(Api.JsonOptions)) is null)))
                    .Select(run => ConnectionDefaults.RepositoryIdentity(run.Source)).Distinct(StringComparer.Ordinal).Take(2).ToArray();
                origins[alias] = pinned ?? (observed.Length == 1 ? observed[0] : null);
            }
            var (table, key, parameters) = row.Kind switch
            {
                "version" => ("studio_versions", "flow_id=@p2 AND version=@p3", new object?[] { origins.ToJsonString(), row.Project, row.Flow, row.Version }),
                "version-personal" => ("studio_version_personal_defaults", "flow_id=@p2 AND version=@p3 AND user_id=@p4",
                    new object?[] { origins.ToJsonString(), row.Project, row.Flow, row.Version, row.Actor }),
                "flow" => ("studio_flows", "id=@p2", new object?[] { origins.ToJsonString(), row.Project, row.Flow }),
                _ => ("studio_flow_personal_defaults", "flow_id=@p2 AND user_id=@p3", new object?[] { origins.ToJsonString(), row.Project, row.Flow, row.Actor })
            };
            await db.Execute($"UPDATE {table} SET git_default_sources=@p0::jsonb WHERE project_id=@p1 AND {key} AND git_default_sources IS NULL",
                ct, parameters);
        }
    }

    private sealed record Historical(string Kind, Guid Project, Guid Flow, int? Version, Guid? Actor, JsonObject Graph, JsonObject Bindings);
    private sealed record Evidence(Guid Project, Guid Flow, int Version, Guid? Actor, JsonObject Source, JsonObject Bindings,
        HashSet<string> Completed, bool ExplicitCheckout);
}
