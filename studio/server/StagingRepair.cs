using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Studio.Engine;

namespace Studio.Server;

internal static partial class StagingRepair
{
    internal const string CheckpointField = "stagingCheckpoint";
    private const int CycleLimit = 2;

    internal sealed record Stage(string NodeId, string Type);
    internal sealed record Checkout(int Cycle, string BaseSnapshot);
    internal sealed record Checkpoint(string VerifyId, string PipelineId, string DeliveryId, string CoderId, string ReviewerId,
        string[] TestIds, Stage[] Stages, int Cycle, string BaseSnapshot, string TargetRef, Guid PipelineOperationId,
        Guid VerifyOperationId, string ExpectedSnapshot, string[] Findings, int Position = 0, string? MergeSnapshot = null,
        bool MergeSubmitted = false, bool ApprovalRequested = false)
    {
        [JsonIgnore] public Stage Stage => Stages[Position];
        [JsonIgnore] public Checkout Source => new(Cycle, BaseSnapshot);
        [JsonIgnore] public ReviewRepair.Request Repair => new(Cycle, ReviewerId, CoderId, ExpectedSnapshot, Findings);
    }

    public static Checkpoint? Pending(JsonObject steps) => steps.Select(pair => pair.Value?[CheckpointField])
        .OfType<JsonObject>().SingleOrDefault()?.Deserialize<Checkpoint>(Api.JsonOptions);

    public static ReviewRepair.Transition? Begin(RunQueue.Claim claim, JsonObject steps, JsonObject completed, JsonObject node)
    {
        if (node["type"]?.GetValue<string>() != "action" || node["config"] as JsonObject is not { } config ||
            !ActionCatalog.Parse(config).RepairOnFailure)
            return null;

        var verifyId = node["id"]!.GetValue<string>();
        var verify = steps[verifyId]!.AsObject();
        if (verify["output"] is not JsonObject evidence || AssertionFindings(evidence) is not { } findings ||
            Snapshot(evidence["revision"]) is not { } revision || Operation(evidence) is not { } verifyOperation)
            return null;
        if (steps.Any(pair => Text(pair.Value?["repairKind"]) == "staging"))
            return new("failed", "This run has already used its automatic staging correction. Review the recorded evidence.");
        if (claim.Run.Source["kind"]?.GetValue<string>() != "git")
            return new("failed", "Automatic staging correction requires a registered Git repository.");
        if (Graph.StagingRepairPath(claim.Graph, completed, claim.Run.Approvals, verifyId, out var blockedBy) is not { } path)
            return new("failed", blockedBy is null
                ? "Staging correction requires an active coder, tests, review, merged pull request, deployment and exact staging binding."
                : $"Staging correction would invalidate the completed {blockedBy} step. Review its evidence before a new run.");
        if (new[] { path.CoderId, path.ReviewerId }.Any(id =>
            claim.AgentProfiles[id]?["profile"]?["mcpServers"] is JsonArray { Count: > 0 }))
            return new("failed", "Automatic staging correction requires coder and reviewer profiles without external tools.");
        var delivery = completed[path.DeliveryId]?["output"] as JsonObject;
        var pipeline = completed[path.PipelineId]?["output"] as JsonObject;
        if (Text(delivery?["mergeState"]) != "merged" || Snapshot(delivery?["mergeSnapshot"]) != revision ||
            !Target(delivery?["targetRef"], out var target) || !HasPullRequest(delivery) ||
            Snapshot(pipeline?["revision"]) != revision || Operation(pipeline) is not { } pipelineOperation)
            return new("failed", "Staging correction requires matching evidence for the provider-confirmed merge and deployed revision.");

        Stage Gate(string id) => new(id, claim.Graph["nodes"]!.AsArray().OfType<JsonObject>()
            .Single(node => Text(node["id"]) == id)["type"]!.GetValue<string>());
        var stages = new[] { new Stage(path.CoderId, "coder") }
            .Concat(path.TestIds.Select(id => new Stage(id, "test")))
            .Append(new Stage(path.ReviewerId, "reviewer"))
            .Concat(path.BeforeMerge.Select(Gate))
            .Append(new Stage(path.DeliveryId, "deliver"))
            .Concat(path.BeforePipeline.Select(Gate))
            .Append(new Stage(path.PipelineId, "action"))
            .Concat(path.BeforeVerify.Select(Gate))
            .Append(new Stage(verifyId, "action")).ToArray();
        var history = new JsonArray();
        foreach (var stage in stages)
            Append(history, 0, stage, steps[stage.NodeId]!.AsObject());
        verify["repairHistory"] = history;
        verify["repairKind"] = "staging";
        SaveCheckpoint(verify, new Checkpoint(verifyId, path.PipelineId, path.DeliveryId, path.CoderId, path.ReviewerId,
            path.TestIds, stages, 1, revision, target, pipelineOperation, verifyOperation, revision, findings));
        return new("queued");
    }

    public static JsonObject DispatchEvidence(JsonObject completed, JsonObject steps, Checkpoint checkpoint)
    {
        var evidence = completed.DeepClone().AsObject();
        // Keep completed decisions outside this path. Only fresh results from the selected path enter later phases.
        foreach (var stage in checkpoint.Stages.Skip(checkpoint.Position))
            evidence.Remove(stage.NodeId);
        if (checkpoint.Position == 0)
            evidence[checkpoint.VerifyId] = ReviewRepair.ForPrevious(steps[checkpoint.VerifyId]!.AsObject());
        foreach (var step in evidence.Select(pair => pair.Value).OfType<JsonObject>())
            (step["output"] as JsonObject)?.Remove("artifacts");
        return evidence;
    }

    public static void SaveCheckpoint(JsonObject verify, Checkpoint checkpoint)
    {
        verify["repairState"] = "active";
        verify[CheckpointField] = JsonSerializer.SerializeToNode(checkpoint, Api.JsonOptions);
    }

    public static ReviewRepair.Transition Advance(JsonObject steps, Checkpoint checkpoint, JsonObject result)
    {
        var verify = steps[checkpoint.VerifyId]!.AsObject();
        var stage = checkpoint.Stage;
        var status = Text(result["status"]);
        var output = result["output"] as JsonObject;
        var history = verify["repairHistory"]!.AsArray();
        if (status is "waiting_connection" or "waiting_external" or "interrupted")
        {
            if (status == "waiting_external" && stage.Type == "deliver" &&
                (Snapshot(output?["snapshot"]) != checkpoint.ExpectedSnapshot || !HasPullRequest(output)))
                return Stop(verify, "stopped", "The provider's pending pull request does not match the corrected snapshot.");
            Append(history, checkpoint.Cycle, stage, result);
            if (stage.Type == "deliver" && status == "waiting_external")
            {
                var delivery = steps[stage.NodeId]!.AsObject();
                delivery["status"] = status;
                delivery["output"] = output?.DeepClone();
            }
            if (status == "interrupted" && stage.NodeId == checkpoint.VerifyId)
                verify["output"] = output?.DeepClone();
            return new(status);
        }

        var revision = Snapshot(output?["revision"]);
        var snapshot = Snapshot(output?["snapshot"]);
        var finalVerification = stage.NodeId == checkpoint.VerifyId;
        var success = status == "succeeded" && (stage.Type switch
        {
            "coder" => snapshot is not null && snapshot != checkpoint.BaseSnapshot && snapshot.Length == checkpoint.BaseSnapshot.Length &&
                Flag(output?["changed"]),
            "test" => snapshot == checkpoint.ExpectedSnapshot,
            "reviewer" => snapshot == checkpoint.ExpectedSnapshot && Text(output?["verdict"]) == "approve" &&
                output?["findings"] is JsonArray { Count: 0 },
            "approval" => Flag(output?["approved"]),
            "condition" => JsonNode.DeepEquals(steps[stage.NodeId]?["output"], result["output"]),
            "deliver" => snapshot == checkpoint.ExpectedSnapshot && Text(output?["mergeState"]) == "merged" && HasPullRequest(output) &&
                Text(output?["targetRef"]) == checkpoint.TargetRef && Snapshot(output?["mergeSnapshot"]) is { } merged &&
                merged.Length == checkpoint.BaseSnapshot.Length && merged != checkpoint.BaseSnapshot,
            "action" => checkpoint.MergeSnapshot is not null && revision == checkpoint.MergeSnapshot,
            _ => false
        });
        if (status == "succeeded" && !success)
            result["status"] = "failed";
        Append(history, checkpoint.Cycle, stage, result);

        if (finalVerification)
        {
            verify["output"] = output?.DeepClone();
            if (success)
            {
                verify["status"] = "succeeded";
                verify["repairState"] = "approved";
                verify.Remove(CheckpointField);
                return new("queued");
            }
            if (status == "failed" && revision is not null && revision == checkpoint.MergeSnapshot &&
                AssertionFindings(output) is { } findings && Operation(output) is { } verifyOperation &&
                Operation(steps[checkpoint.PipelineId]?["output"] as JsonObject) is { } pipelineOperation)
            {
                if (checkpoint.Cycle == CycleLimit)
                    return Stop(verify, "exhausted", "Staging still fails after two corrected revisions. Review the recorded checks before starting a new run.");
                SaveCheckpoint(verify, checkpoint with
                {
                    Cycle = checkpoint.Cycle + 1, Position = 0, BaseSnapshot = revision, ExpectedSnapshot = revision,
                    MergeSnapshot = null, MergeSubmitted = false, ApprovalRequested = false, Findings = findings,
                    PipelineOperationId = pipelineOperation, VerifyOperationId = verifyOperation
                });
                return new("queued");
            }
        }

        if (!success)
            return Stop(verify, "stopped", $"The {stage.Type} step did not confirm the expected staging correction. Review the step evidence.");
        if (stage.Type != "approval")
        {
            var existing = steps[stage.NodeId]!.AsObject();
            existing["status"] = "succeeded";
            existing["output"] = result["output"]?.DeepClone();
        }
        SaveCheckpoint(verify, checkpoint with
        {
            Position = checkpoint.Position + 1,
            ExpectedSnapshot = stage.Type == "coder" ? snapshot! : checkpoint.ExpectedSnapshot,
            MergeSnapshot = stage.Type == "deliver" ? Snapshot(output?["mergeSnapshot"])! : checkpoint.MergeSnapshot,
            ApprovalRequested = false
        });
        return new("queued");
    }

    public static ReviewRepair.Transition Stop(JsonObject verify, string state, string message)
    {
        verify["status"] = "failed";
        verify["repairState"] = state;
        verify.Remove(CheckpointField);
        return new("failed", message);
    }

    private static string[]? AssertionFindings(JsonObject? evidence)
    {
        if (Text(evidence?["errorCode"]) != "staging_assertion_failed" || evidence?["checks"] is not JsonArray { Count: > 0 and <= 15 } checks ||
            checks.Any(node => node is not JsonObject check || check["passed"] is not JsonValue result ||
                !result.TryGetValue<bool>(out var passed) || !passed && Text(check["failureKind"]) != "assertion"))
            return null;
        var failed = checks.OfType<JsonObject>().Where(check => check["passed"]?.GetValue<bool>() == false).Take(10).ToArray();
        if (failed.Length == 0 || failed.Any(check => Text(check["id"]) is not { Length: > 0 and <= 100 } id || id.Any(char.IsControl)))
            return null;
        return failed.Select(check => $"Correct the failing staging assertion '{Text(check["id"])}'. Use its recorded evidence and the original task requirements.").ToArray();
    }

    private static void Append(JsonArray history, int cycle, Stage stage, JsonObject result)
    {
        var status = Text(result["status"]);
        if (history.Count > 0 && Text(history[^1]?["nodeId"]) == stage.NodeId && Text(history[^1]?["status"]) == status &&
            history[^1]?["round"]?.GetValue<int>() == cycle)
            history.RemoveAt(history.Count - 1);
        var output = result["output"]?.DeepClone();
        if (output is JsonObject record && record["artifacts"] is JsonArray artifacts)
            record["artifacts"] = new JsonArray(artifacts.OfType<JsonObject>().Where(item => Text(item["type"]) is "link" or "diff")
                .Select(item => item.DeepClone()).ToArray());
        history.Add(new JsonObject { ["round"] = cycle, ["nodeId"] = stage.NodeId, ["type"] = stage.Type,
            ["status"] = status, ["output"] = output });
    }

    private static bool HasPullRequest(JsonObject? output) =>
        Uri.TryCreate(Text(output?["pullRequestUrl"]), UriKind.Absolute, out var url) && url.Scheme == "https";

    private static bool Target(JsonNode? value, out string target)
    {
        target = Text(value) ?? "";
        return target.StartsWith("refs/heads/", StringComparison.Ordinal) && target.Length is > 11 and <= 256 &&
            !target.Any(char.IsControl);
    }

    private static Guid? Operation(JsonObject? output) => output?["operationId"] is JsonValue value &&
        (value.TryGetValue<Guid>(out var id) || Guid.TryParse(Text(value), out id)) && id != Guid.Empty ? id : null;
    private static string? Snapshot(JsonNode? node) => Text(node) is { } value && SnapshotId().IsMatch(value) ? value : null;
    private static bool Flag(JsonNode? node) => node is JsonValue value && value.TryGetValue<bool>(out var flag) && flag;
    private static string? Text(JsonNode? value) => value is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;

    [GeneratedRegex(@"\A[0-9a-f]{40}(?:[0-9a-f]{24})?\z")]
    private static partial Regex SnapshotId();
}
