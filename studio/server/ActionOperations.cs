using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal sealed record ActionOutcome(string Status, JsonObject? Output, JsonObject? Receipt = null);

internal sealed class ActionOperations(Store store, ExternalActions externalActions, ILogger<ActionOperations> logger)
{
    private const int AttemptLimit = 3;
    private const int PollLimit = 120;
    private const int EvidenceLimit = 64 * 1024;
    private const string Fields = "operation_id,attempt,stage,action,action_version,resource_id,inputs,receipt,output,poll_count,correction_cycle,cycle_attempt";

    internal sealed record Correction(int Cycle, Guid PreviousOperationId, string Revision);

    public static void Map(RouteGroupBuilder api) => api.MapGet("/action-catalog", () => ActionCatalog.Current);

    public async Task<JsonObject> Execute(RunQueue.Claim claim, JsonObject node, JsonObject completed, CancellationToken ct,
        Correction? correction = null)
    {
        var nodeId = node["id"]!.GetValue<string>();
        var config = ActionCatalog.Parse(node["config"]!.AsObject());
        Operation? operation;
        bool reconcile;
        await using (var db = await store.Open(ct))
        {
            await using var tx = await db.BeginTransactionAsync(ct);
            var owned = await db.One("""
                SELECT pending_node FROM studio_runs WHERE id=@p0 AND claim_id=@p1 AND status='running'
                    AND claim_expires_at>now() AND pending_node=@p2 FOR UPDATE
                """, row => row.GetString(0), ct, claim.Run.Id, claim.Id, nodeId);
            if (owned is null)
                throw new OperationCanceledException("The action no longer has an active run claim.");

            var cycle = correction?.Cycle ?? 0;
            operation = await Latest(db, claim.Run.Id, nodeId, ct, cycle);
            if (correction is not null && operation is not null && Text(operation.Inputs["revision"]) != correction.Revision)
                throw new InvalidOperationException("The saved staging operation identifies a different revision.");
            if (operation is { Stage: "succeeded" or "failed" or "blocked" or "uncertain" })
                return Result(operation);
            if (operation is null)
            {
                JsonObject inputs;
                try
                {
                    var upstream = Graph.ActiveAncestorIds(claim.Graph, completed, nodeId);
                    await Subflows.HydrateEvidence(db, claim.ProjectId, claim.Run.Id, claim.Graph, completed, ct);
                    if (correction is null)
                        inputs = ActionCatalog.Bind(config, completed, upstream);
                    else
                    {
                        var previous = await db.One($"""
                            SELECT {Fields} FROM studio_action_operations WHERE run_id=@p0 AND node_id=@p1 AND operation_id=@p2
                            """, Read, ct, claim.Run.Id, nodeId, correction.PreviousOperationId);
                        if (previous is null || previous.Cycle >= cycle || previous.Action != config.Descriptor.Id ||
                            previous.Version != config.Descriptor.Version || previous.ResourceId != config.ResourceId ||
                            previous.Stage != (previous.Action == "pipeline.run" ? "succeeded" : "failed") ||
                            config.Descriptor.Id is not ("pipeline.run" or "staging.verify"))
                            throw new ArgumentException("The saved deployment or verification inputs are unavailable for this correction.");
                        inputs = previous.Inputs;
                        inputs["revision"] = correction.Revision;
                    }
                    CheckRevision(config, claim.Graph, completed, upstream, claim.Run.Trigger, inputs);
                }
                catch (ArgumentException error)
                {
                    return Result("failed", new JsonObject { ["summary"] = error.Message });
                }
                operation = (await db.One($"""
                    INSERT INTO studio_action_operations(run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs,lease_owner,correction_cycle,cycle_attempt)
                    VALUES(@p0,@p1,(SELECT coalesce(max(attempt),0)+1 FROM studio_action_operations WHERE run_id=@p0 AND node_id=@p1),
                        @p2,'ready',@p3,@p4,@p5,@p6::jsonb,@p7,@p8,1) RETURNING {Fields}
                    """, Read, ct, claim.Run.Id, nodeId, Guid.CreateVersion7(), config.Descriptor.Id, config.Descriptor.Version,
                    config.ResourceId, inputs.ToJsonString(), claim.Id, cycle))!;
            }

            if (operation.Action != config.Descriptor.Id || operation.Version != config.Descriptor.Version || operation.ResourceId != config.ResourceId)
                throw new InvalidOperationException("The persisted action no longer matches the published version.");
            reconcile = operation.Stage is "pending" or "dispatching";
            await db.Execute("""
                UPDATE studio_action_operations SET stage='dispatching',lease_owner=@p0,poll_count=poll_count+@p1,updated_at=now()
                WHERE operation_id=@p2
                """, ct, claim.Id, reconcile ? 1 : 0, operation.Id);
            await tx.CommitAsync(ct);
        }

        ActionOutcome outcome;
        if (reconcile && operation.Polls >= PollLimit)
            outcome = Uncertain("The provider did not confirm the outcome within the polling limit. Recheck this operation before retrying.");
        else
        {
            try
            {
                outcome = await externalActions.Execute(claim, config.Descriptor, operation.ResourceId, operation.Inputs,
                    operation.Id, operation.Receipt, reconcile, ct);
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested)
            {
                throw;
            }
            catch (Exception error)
            {
                logger.LogWarning("Action {OperationId} did not return a confirmed result ({ErrorType}).", operation.Id, error.GetType().Name);
                outcome = Uncertain("The provider did not confirm the operation. Recheck its status before retrying.");
            }
        }

        if (outcome.Status is not ("succeeded" or "failed" or "blocked" or "pending" or "uncertain" or "waiting_connection") ||
            outcome.Status == "pending" && outcome.Receipt is null && operation.Receipt is null ||
            outcome.Status == "waiting_connection" && reconcile ||
            JsonSerializer.SerializeToUtf8Bytes(outcome, Api.JsonOptions).Length > EvidenceLimit)
            outcome = Uncertain("The provider returned incomplete operation evidence. Recheck the existing operation before retrying.");

        await using var writer = await store.Open(ct);
        var saved = await writer.One($"""
            UPDATE studio_action_operations SET stage=@p0,output=@p1::jsonb,receipt=coalesce(@p2::jsonb,receipt),updated_at=now()
            WHERE operation_id=@p3 AND lease_owner=@p4 RETURNING {Fields}
            """, Read, ct, outcome.Status, outcome.Output?.ToJsonString(), outcome.Receipt?.ToJsonString(), operation.Id, claim.Id);
        return saved is null ? throw new OperationCanceledException("The action claim changed before recording its outcome.") : Result(saved);
    }

    public static async Task<bool> HasAttempt(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        await db.One("SELECT node_id FROM studio_action_operations WHERE run_id=@p0 LIMIT 1",
            row => row.GetString(0), ct, runId) is not null;

    public static async Task<IReadOnlyList<AttemptView>> History(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        await db.Query("""
            SELECT node_id,operation_id,attempt,stage,output,updated_at,correction_cycle FROM studio_action_operations
            WHERE run_id=@p0 ORDER BY node_id,attempt
            """, row => new AttemptView(row.GetString(0), row.GetGuid(1), row.GetInt32(2), row.GetString(3),
                row.IsDBNull(4) ? null : row.Object(4), row.GetDateTime(5), row.GetInt32(6)), ct, runId);

    public static async Task PrepareRetry(NpgsqlConnection db, Guid runId, string nodeId, CancellationToken ct)
    {
        var operation = await Latest(db, runId, nodeId, ct);
        if (operation is { Stage: "uncertain" or "dispatching" })
        {
            await db.Execute("UPDATE studio_action_operations SET stage='dispatching',poll_count=0 WHERE operation_id=@p0",
                ct, operation.Id);
            return;
        }
        if (operation is not { Stage: "failed", CycleAttempt: < AttemptLimit })
            throw ApiError.Conflict("The action has no confirmed retryable failure or has used all attempts.");
        await db.Execute("""
            INSERT INTO studio_action_operations(run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs,correction_cycle,cycle_attempt)
            VALUES(@p0,@p1,@p2,@p3,'ready',@p4,@p5,@p6,@p7::jsonb,@p8,@p9)
            """, ct, runId, nodeId, operation.Attempt + 1, Guid.CreateVersion7(), operation.Action, operation.Version,
            operation.ResourceId, operation.Inputs.ToJsonString(), operation.Cycle, operation.CycleAttempt + 1);
    }

    internal static async Task<bool> CanRetry(NpgsqlConnection db, Guid runId, string nodeId, CancellationToken ct) =>
        await Latest(db, runId, nodeId, ct) is { Stage: "uncertain" or "dispatching" } or { Stage: "failed", CycleAttempt: < AttemptLimit };

    internal static Task RecheckCorrection(NpgsqlConnection db, Guid runId, string nodeId, int cycle, CancellationToken ct) =>
        db.Execute("""
            UPDATE studio_action_operations SET stage='dispatching',poll_count=0 WHERE run_id=@p0 AND node_id=@p1
                AND correction_cycle=@p2 AND stage='uncertain'
            """, ct, runId, nodeId, cycle);

    private static async Task<Operation?> Latest(NpgsqlConnection db, Guid runId, string nodeId, CancellationToken ct, int cycle = 0) =>
        await db.One($"""
            SELECT {Fields} FROM studio_action_operations WHERE run_id=@p0 AND node_id=@p1 AND correction_cycle=@p2
            ORDER BY cycle_attempt DESC LIMIT 1
            """, Read, ct, runId, nodeId, cycle);

    private static Operation Read(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetInt32(1), row.GetString(2), row.GetString(3),
        row.GetInt32(4), row.GetGuid(5), row.Object(6), row.IsDBNull(7) ? null : row.Object(7),
        row.IsDBNull(8) ? null : row.Object(8), row.GetInt32(9), row.GetInt32(10), row.GetInt32(11));

    private static ActionOutcome Uncertain(string summary) => new("uncertain", new JsonObject { ["summary"] = summary });

    private static JsonObject Result(Operation operation)
    {
        var output = operation.Output?.DeepClone().AsObject() ?? new JsonObject();
        output["operationId"] = operation.Id;
        output["attempt"] = operation.Attempt;
        output["actionState"] = operation.Stage;
        output["retryable"] = operation.Stage == "uncertain" || operation.Stage == "failed" && operation.CycleAttempt < AttemptLimit;
        if (operation.Cycle > 0)
            output["correctionCycle"] = operation.Cycle;
        return Result(operation.Stage switch
        {
            "pending" => "waiting_external",
            "uncertain" => "interrupted",
            "blocked" => "failed",
            var status => status
        }, output);
    }

    private static JsonObject Result(string status, JsonObject output) => new() { ["status"] = status, ["output"] = output };

    private static void CheckRevision(ActionCatalog.Configuration config, JsonObject graph, JsonObject completed,
        IReadOnlySet<string> upstream, JsonObject origin, JsonObject inputs)
    {
        if (config.Descriptor.Id is not ("pipeline.run" or "staging.verify" or "pipeline.propose"))
            return;
        var field = config.Descriptor.Id == "pipeline.propose" ? "baseRevision" : "revision";
        var revision = inputs[field]?.GetValue<string>();
        if (!IsRevision(revision))
            throw new ArgumentException($"Action input {field} must be a full lowercase Git commit ID.");

        if (config.Descriptor.Id == "pipeline.run" && !MatchesRevision("merged") ||
            config.Descriptor.Id == "staging.verify" && !MatchesRevision("deployed"))
            throw new ArgumentException(config.Descriptor.Id == "pipeline.run"
                ? "Deploy only the confirmed merge commit from the upstream pull request."
                : "Verify the same commit confirmed by the upstream deployment pipeline.");

        bool MatchesRevision(string type)
        {
            var current = CurrentEvidence(graph, completed, upstream, type);
            if (ActionCatalog.ReferenceOf(config.Inputs[field]) is { From: var source } && current.TryGetValue(source, out var specific))
                return specific.Contains(revision) && !specific.Contains(null);
            var receipts = current.Count > 0 ? current.Values.SelectMany(values => values) : Inherited(origin, type);
            return receipts.All(receipt => receipt == revision);
        }
    }

    internal static void CarryEvidence(JsonObject graph, JsonObject completed, IReadOnlySet<string> upstream, JsonObject origin)
    {
        var evidence = ExportEvidence(graph, completed, upstream);
        foreach (var type in new[] { "merged", "deployed" })
            if (evidence[type]!.AsArray().Count == 0)
                evidence[type] = EvidenceList(Inherited(origin, type));
        origin["upstreamActions"] = evidence;
    }

    internal static JsonObject ExportEvidence(JsonObject graph, JsonObject completed, IReadOnlySet<string>? upstream = null) => new()
    {
        ["merged"] = EvidenceList(CurrentEvidence(graph, completed, upstream, "merged").Values.SelectMany(values => values)),
        ["deployed"] = EvidenceList(CurrentEvidence(graph, completed, upstream, "deployed").Values.SelectMany(values => values))
    };

    private static Dictionary<string, string?[]> CurrentEvidence(JsonObject graph, JsonObject completed, IReadOnlySet<string>? upstream, string type)
    {
        var producers = new Dictionary<string, string?[]>(StringComparer.Ordinal);
        foreach (var node in graph["nodes"]!.AsArray().OfType<JsonObject>())
        {
            var id = node["id"]!.GetValue<string>();
            if (upstream is not null && !upstream.Contains(id))
                continue;
            var output = completed[id]?["output"] as JsonObject;
            if (Text(completed[id]?["status"]) != "succeeded")
            {
                if (type == "merged" && IsMerge(node) && Text(output?["mergeState"]) == "pending")
                    producers.Add(id, [null]);
                continue;
            }
            if (type == "merged" && IsMerge(node))
                producers.Add(id, [MergeRevision(output)]);
            else if (type == "deployed" && IsPipeline(node))
                producers.Add(id, [PipelineRevision(output)]);
            else if (Text(node["type"]) == "subflow" && output?["revisionEvidence"]?[type] is JsonArray { Count: > 0 } child)
                producers.Add(id, child.Select(ReadRevision).ToArray());
        }

        // A later producer replaces its active ancestors. Independent branches remain separate candidates.
        var replaced = producers.Count > 1 ? producers.Keys.SelectMany(id => Graph.ActiveAncestorIds(graph, completed, id)).ToArray() : [];
        foreach (var id in replaced)
            producers.Remove(id);
        return producers;
    }

    private static JsonArray EvidenceList(IEnumerable<string?> current) =>
        new(current.Distinct(StringComparer.Ordinal).Select(value => (JsonNode?)JsonValue.Create(value)).ToArray());

    private static IEnumerable<string?> Inherited(JsonObject origin, string type) =>
        origin["upstreamActions"]?[type] is JsonArray values ? values.Select(ReadRevision) : [];

    private static bool IsMerge(JsonObject node) => Text(node["type"]) == "deliver" && Text(node["config"]?["mode"]) == "merge-pr";

    private static bool IsPipeline(JsonObject node) => Text(node["type"]) == "action" && Text(node["config"]?["action"]) == "pipeline.run";

    private static string? MergeRevision(JsonObject? output) =>
        Text(output?["mergeState"]) == "merged" && Runs.HasExactMergeRequest(output) ? ReadRevision(output!["mergeSnapshot"]) : null;

    private static string? PipelineRevision(JsonObject? output) =>
        Text(output?["actionState"]) == "succeeded" && Guid.TryParse(Text(output?["operationId"]), out _) &&
        output?["runId"] is JsonValue runId && runId.TryGetValue<long>(out var id) && id > 0 &&
        Text(output["conclusion"]) is "success" or "succeeded" ? ReadRevision(output["revision"]) : null;

    internal static bool IsRevision(string? revision) => revision is { Length: 40 or 64 } &&
        revision.All(c => c is >= '0' and <= '9' or >= 'a' and <= 'f');

    private static string? ReadRevision(JsonNode? node) => Text(node) is { } revision && IsRevision(revision) ? revision : null;

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    internal sealed record AttemptView(string NodeId, Guid OperationId, int Attempt, string State, JsonObject? Output, DateTime UpdatedAt, int CorrectionCycle);
    private sealed record Operation(Guid Id, int Attempt, string Stage, string Action, int Version, Guid ResourceId,
        JsonObject Inputs, JsonObject? Receipt, JsonObject? Output, int Polls, int Cycle, int CycleAttempt);
}
