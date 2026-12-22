using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal sealed class Subflows(Store store, Settings settings)
{
    public async Task<JsonObject> Execute(RunQueue.Claim claim, JsonObject node, JsonObject completed, CancellationToken ct)
    {
        var nodeId = node["id"]!.GetValue<string>();
        var config = ActionCatalog.ParseSubflow(node["config"]!.AsObject());
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var owned = await db.One("""
            SELECT pending_node FROM studio_runs WHERE id=@p0 AND claim_id=@p1 AND status='running'
                AND claim_expires_at>now() AND pending_node=@p2 FOR UPDATE
            """, row => row.GetString(0), ct, claim.Run.Id, claim.Id, nodeId);
        if (owned is null)
            throw new OperationCanceledException("The subflow no longer has an active parent claim.");

        var child = await FindChild(db, claim.Run.Id, nodeId, claim.ProjectId, ct);
        if (child is not null)
        {
            if (child.Status == "succeeded")
                await HydrateEvidence(db, claim.ProjectId, child.Id, child.Graph, child.Steps, ct);
            return ChildResult(child);
        }

        var cycle = await db.One("""
            WITH RECURSIVE lineage AS (
                SELECT id,flow_id,0 AS depth FROM studio_runs WHERE id=@p0
                UNION ALL
                SELECT r.id,r.flow_id,l.depth+1 FROM lineage l
                JOIN studio_run_subflows s ON s.child_run_id=l.id JOIN studio_runs r ON r.id=s.parent_run_id
                WHERE l.depth<4
            )
            SELECT id::text FROM lineage WHERE flow_id=@p1 OR depth>=3 LIMIT 1
            """, row => row.GetString(0), ct, claim.Run.Id, config.FlowId);
        if (cycle is not null)
            return Result("failed", new JsonObject { ["summary"] = "A subflow cycle or nesting limit prevents starting this child." });

        var published = await Published(db, claim.ProjectId, config, claim.Run.RequestedBy, ct);
        if (published is null || Graph.RequiresGitHubIssue(published.Graph))
            return Result("failed", new JsonObject { ["summary"] = "The selected published subflow version is unavailable in this project." });

        JsonObject inputs;
        var upstream = Graph.ActiveAncestorIds(claim.Graph, completed, nodeId);
        try
        {
            inputs = ActionCatalog.BindSubflow(config, completed, upstream);
            settings.Approve(published.Source.Deserialize<SourceSpec>(Api.JsonOptions));
            if (JsonSerializer.SerializeToUtf8Bytes(inputs, Api.JsonOptions).Length > 64 * 1024)
                throw new ArgumentException("Subflow inputs exceed the 64 KiB limit.");
        }
        catch (Exception error) when (error is ArgumentException or ApiError)
        {
            return Result("failed", new JsonObject { ["summary"] = error.Message });
        }

        var origin = claim.Run.Trigger.DeepClone().AsObject();
        origin.Remove("githubIssue");
        await HydrateEvidence(db, claim.ProjectId, claim.Run.Id, claim.Graph, completed, ct);
        ActionOperations.CarryEvidence(claim.Graph, completed, upstream, origin);
        if (Graph.RequiresMergeCompletion(claim.Graph, nodeId))
            origin["confirmMergeForParent"] = true;
        var checkoutId = JsonNode.DeepEquals(published.Source, claim.Run.Source) ? claim.Run.GitHubSourceConnectionId : null;
        if (checkoutId is null)
            origin.Remove("explicitGithubCheckout");
        origin["parentRunId"] = claim.Run.Id;
        origin["parentNodeId"] = nodeId;
        var run = await Runs.Start(db, claim.ProjectId, config.FlowId, published, claim.Run.RequestedBy,
            inputs, published.Bindings, claim.Run.Id, ct, origin, checkoutId);
        await db.Execute("INSERT INTO studio_run_subflows(parent_run_id,node_id,child_run_id) VALUES(@p0,@p1,@p2)",
            ct, claim.Run.Id, nodeId, run.Id);
        await tx.CommitAsync(ct);
        return Waiting(run.Id, run.Status);
    }

    public static async Task<bool> HasChild(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        await db.One("SELECT node_id FROM studio_run_subflows WHERE parent_run_id=@p0 LIMIT 1",
            row => row.GetString(0), ct, runId) is not null;

    public static async Task<bool> IsManagedChild(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        await db.One("SELECT node_id FROM studio_run_subflows WHERE child_run_id=@p0",
            row => row.GetString(0), ct, runId) is not null;

    // Child creation locks its parent. Lock generations in order so descendants that
    // committed while cancellation was waiting for their parent are also visible.
    public static async Task CancelChildren(NpgsqlConnection db, Guid projectId, Guid runId, CancellationToken ct)
    {
        var children = await db.Query("""
            SELECT r.id FROM studio_run_subflows s JOIN studio_runs r ON r.id=s.child_run_id
            WHERE s.parent_run_id=@p0 AND r.project_id=@p1 ORDER BY r.id FOR UPDATE OF r
            """, row => row.GetGuid(0), ct, runId, projectId);
        if (children.Count == 0)
            return;
        await db.Execute($"""
            UPDATE studio_runs SET {Runs.CancellationFields}
            WHERE id=ANY(@p0) AND status IN ('queued','running','waiting_connection','waiting_approval','waiting_external')
            """, ct, children.ToArray());
        foreach (var child in children)
            await CancelChildren(db, projectId, child, ct);
    }

    public static async Task<bool> HasCanceledAncestor(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        await db.One(CanceledAncestorQuery("@p0"), row => row.GetString(0), ct, runId) is not null;

    internal static string CanceledAncestorQuery(string childRunId) => $"""
            WITH RECURSIVE lineage AS (
                SELECT s.parent_run_id,ancestor.status FROM studio_run_subflows s
                JOIN studio_runs ancestor ON ancestor.id=s.parent_run_id WHERE s.child_run_id={childRunId}
                UNION ALL
                SELECT s.parent_run_id,ancestor.status FROM lineage l JOIN studio_run_subflows s ON s.child_run_id=l.parent_run_id
                JOIN studio_runs ancestor ON ancestor.id=s.parent_run_id
            )
            SELECT status FROM lineage WHERE status='canceled' LIMIT 1
            """;

    public static async Task HydrateEvidence(NpgsqlConnection db, Guid projectId, Guid runId, JsonObject graph, JsonObject steps, CancellationToken ct)
    {
        foreach (var node in graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "subflow"))
        {
            var id = node["id"]!.GetValue<string>();
            if (steps[id]?["status"]?.GetValue<string>() != "succeeded" || steps[id]?["output"] is not JsonObject output)
                continue;
            var child = await FindChild(db, runId, id, projectId, ct);
            if (child is null)
                continue;
            await HydrateEvidence(db, projectId, child.Id, child.Graph, child.Steps, ct);
            output["revisionEvidence"] = ActionOperations.ExportEvidence(child.Graph, child.Steps);
        }
    }

    private static Task<Child?> FindChild(NpgsqlConnection db, Guid runId, string nodeId, Guid projectId, CancellationToken ct) =>
        db.One("""
            SELECT r.id,r.status,r.steps,v.graph FROM studio_run_subflows s JOIN studio_runs r ON r.id=s.child_run_id
            JOIN studio_versions v ON (v.project_id,v.flow_id,v.version)=(r.project_id,r.flow_id,r.version)
            WHERE s.parent_run_id=@p0 AND s.node_id=@p1 AND r.project_id=@p2
            """, row => new Child(row.GetGuid(0), row.GetString(1), row.Object(2), row.Object(3)), ct, runId, nodeId, projectId);

    public static async Task ValidateReferences(NpgsqlConnection db, Guid projectId, Guid flowId, JsonObject graph, CancellationToken ct)
    {
        foreach (var node in graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "subflow"))
        {
            var config = ActionCatalog.ParseSubflow(node["config"]!.AsObject());
            if (config.FlowId == flowId || await Published(db, projectId, config, null, ct) is not { } child)
                throw ApiError.BadRequest("Choose a published version of another workflow in this project.");
            if (Graph.RequiresGitHubIssue(child.Graph))
                throw ApiError.BadRequest(GitHubIssueTask.RequiresWebhook);
        }
    }

    private static Task<Flows.Published?> Published(NpgsqlConnection db, Guid projectId, ActionCatalog.Subflow config, Guid? actor, CancellationToken ct) =>
        db.One("""
            SELECT v.version,v.graph,v.bindings,p.source,v.git_default_sources,d.bindings,d.git_default_sources
            FROM studio_versions v JOIN studio_projects p ON p.id=v.project_id
            LEFT JOIN studio_version_personal_defaults d ON (d.project_id,d.flow_id,d.version)=(v.project_id,v.flow_id,v.version)
                AND d.user_id=@p3::uuid
            WHERE v.project_id=@p0 AND v.flow_id=@p1 AND v.version=@p2
            """, row =>
            {
                var graph = row.Object(1);
                var source = WorkflowSource.Effective(graph, row.Object(3));
                var bindings = Flows.PublishedBindings(graph, source, row.Object(2), Flows.OptionalObject(row, 4),
                    Flows.OptionalObject(row, 5), Flows.OptionalObject(row, 6));
                return new Flows.Published(row.GetInt32(0), source, bindings, graph);
            },
            ct, projectId, config.FlowId, config.Version, actor);

    private static JsonObject ChildResult(Child child)
    {
        var output = new JsonObject { ["runId"] = child.Id, ["status"] = child.Status };
        switch (child.Status)
        {
            case "succeeded":
                var results = new JsonObject();
                foreach (var (id, step) in child.Steps)
                {
                    if (step?["status"]?.GetValue<string>() != "succeeded")
                        continue;
                    var value = step["output"]?.DeepClone();
                    if (value is JsonObject record)
                        record.Remove("artifacts");
                    results[id] = value;
                }
                if (JsonSerializer.SerializeToUtf8Bytes(results, Api.JsonOptions).Length > 128 * 1024)
                {
                    output["summary"] = "The subflow completed. Open the child run to inspect its outputs, which exceed the parent evidence limit.";
                    return Result("failed", output);
                }
                output["results"] = results;
                output["revisionEvidence"] = ActionOperations.ExportEvidence(child.Graph, child.Steps);
                output["summary"] = "The published subflow completed.";
                return Result("succeeded", output);
            case "failed" or "interrupted" or "canceled":
                output["summary"] = "The subflow needs attention. Open the child run to check its outcomes before rechecking it here.";
                output["retryable"] = child.Status != "canceled";
                return Result("failed", output);
            default:
                return Waiting(child.Id, child.Status);
        }
    }

    private static JsonObject Waiting(Guid runId, string status) => Result("waiting_external", new JsonObject
    {
        ["runId"] = runId,
        ["status"] = status,
        ["summary"] = "Waiting for the published subflow to complete."
    });

    private static JsonObject Result(string status, JsonObject output) => new() { ["status"] = status, ["output"] = output };
    private sealed record Child(Guid Id, string Status, JsonObject Steps, JsonObject Graph);
}
