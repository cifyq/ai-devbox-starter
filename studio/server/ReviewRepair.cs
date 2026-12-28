using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Studio.Engine;

namespace Studio.Server;

internal static partial class ReviewRepair
{
    private const string CheckpointField = "repairCheckpoint";
    private const string StoppedCheckpointField = "stoppedRepairCheckpoint";
    internal const string InitialRetrySnapshotField = "initialRetrySnapshot";
    internal const string PreDispatchWaitField = "repairPreDispatchWait";
    private const int HardRoundLimit = Graph.MaxCorrectionRoundLimit;
    private const string PatchApplyFailed = "patch_apply_failed";
    private const string FormatInvalid = "correction_format_invalid";
    private const string CannotImplement = "coder_cannot_implement";
    internal const string QuestionSource = "repair_cannot_implement";
    private const string LegacyFormatSummary = "Provide a bounded Git diff or an explicit evidence-only correction reason.";
    private const string InvalidReviewSummary = "The native reviewer did not return a valid review verdict and findings.";
    internal const string ConnectionUnavailable = "correction_connection_unavailable";
    private const int PatchSummaryLimit = 1500;
    private const string MergeRepairKind = "merge-conflict";
    private const string TargetChanged = "merge_target_changed";
    private const string McpReplayError = "The correction would repeat steps that can use MCP tools. Check their effects before starting another run.";
    private const string ConfirmationMessage = "Review the findings and test results before starting the next correction round.";
    internal const string EvidenceLimit = "Run evidence limit reached after the step finished.";

    internal sealed record MergeConflict(string ReviewedSnapshot, string TargetSnapshot);
    internal sealed record Request(int Round, string ReviewerId, string CoderId, string ExpectedSnapshot, string[] Findings,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] MergeConflict? MergeConflict = null);
    internal sealed record CoderConnection(Guid Id, string Provider, Guid? OwnerId);
    internal sealed record Checkpoint(Request Request, string[] TestIds, int Position = 0, string? DeliveryId = null,
        MergeConflict? Conflict = null, CoderConnection? CoderOverride = null, bool ManualRound = false)
    {
        [JsonIgnore]
        public string NodeId => Position == 0 ? Request.CoderId :
            Position <= TestIds.Length ? TestIds[Position - 1] :
            Position == TestIds.Length + 1 ? Request.ReviewerId : DeliveryId!;
        [JsonIgnore]
        public string OwnerId => DeliveryId ?? Request.ReviewerId;
        [JsonIgnore]
        public IEnumerable<string> OrdinaryNodes => TestIds.Prepend(Request.CoderId).Append(Request.ReviewerId);
        [JsonIgnore]
        public Request? DispatchRequest => NodeId == DeliveryId ? null :
            Conflict is not null && (Position == 0 || NodeId == Request.ReviewerId)
                ? Request with { MergeConflict = Conflict } : Request;
    }

    internal sealed record Transition(string Status, string? Error = null)
    {
        /// <summary>The step that holds the gate when it is not the dispatched step (a repair question waits on the reviewer).</summary>
        public string? PendingNodeId { get; init; }
    }
    internal sealed record OwnerDecision(bool Skip, string Actor, Guid ActorId, int ClarificationRound, string? Note);
    internal sealed record Recovery(Checkpoint Checkpoint, string FailedNodeId, bool CanRetryStep, bool CanContinue,
        bool CanContinueAutomatically, int NextRound, int HistoryLength);
    private sealed record StoppedCheckpoint(Checkpoint Checkpoint, bool RoundStarted);

    public static Checkpoint? Pending(JsonObject steps) => steps.Select(pair => pair.Value?[CheckpointField])
        .OfType<JsonObject>().SingleOrDefault()?.Deserialize<Checkpoint>(Api.JsonOptions);

    public static void HideCheckpoint(JsonObject steps, string status)
    {
        foreach (var step in steps.Select(pair => pair.Value).OfType<JsonObject>())
        {
            step.Remove(StoppedCheckpointField);
            step.Remove(InitialRetrySnapshotField);
            if (step["repairHistory"] is JsonArray history)
                foreach (var entry in history.OfType<JsonObject>())
                    entry.Remove(PreDispatchWaitField);
            if ((step.Remove(CheckpointField) || step.Remove(StagingRepair.CheckpointField)) && status is "canceled" or "failed" or "interrupted")
                step["repairState"] = "stopped";
        }
    }

    internal const string AgentTraceField = "agentTrace";

    public static JsonObject ForPrevious(JsonObject step)
    {
        var previous = step.DeepClone().AsObject();
        previous.Remove(CheckpointField);
        previous.Remove(StoppedCheckpointField);
        previous.Remove(InitialRetrySnapshotField);
        previous.Remove(StagingRepair.CheckpointField);
        previous.Remove("repairState");
        previous.Remove("repairMode");
        previous.Remove("repairHistory");
        previous.Remove("repairKind");
        // The agent session trace is display-only evidence and never feeds later prompts.
        (previous["output"] as JsonObject)?.Remove(AgentTraceField);
        return previous;
    }

    public static Transition? Begin(JsonObject graph, JsonObject steps, JsonObject completed, JsonObject profiles, string reviewerId)
    {
        var reviewer = steps[reviewerId]!.AsObject();
        var output = reviewer["output"] as JsonObject;
        if (Text(output?["verdict"]) != "request_changes" || Findings(output) is not { } findings ||
            Snapshot(output) is not { } snapshot)
            return null;
        if (Graph.ReviewRepairPath(graph, completed, reviewerId, snapshot, out var blockedBy) is not { } path)
            return Stop(reviewer, "stopped", blockedBy is null
                ? "Automatic correction needs the latest coder and passing tests on an active path to this reviewer, for the same snapshot, before delivery."
                : $"Automatic correction would invalidate the completed {blockedBy} step. Review its decision or evidence before a new run.");

        var history = new JsonArray();
        reviewer["repairHistory"] = history;
        AddHistory(history, 0, path.CoderId, "coder", completed[path.CoderId]!.AsObject());
        foreach (var testId in path.TestIds)
            AddHistory(history, 0, testId, "test", completed[testId]!.AsObject());
        AddHistory(history, 0, reviewerId, "reviewer", reviewer);
        return StartRound(graph, steps, reviewer, profiles, reviewerId, path.CoderId, path.TestIds, snapshot, findings, path.TestIds.Length + 1);
    }

    public static Transition? BeginMerge(JsonObject graph, JsonObject steps, JsonObject completed, JsonObject approvals,
        string deliveryId)
    {
        var delivery = steps[deliveryId]!.AsObject();
        var output = delivery["output"] as JsonObject;
        if (Text(output?["errorCode"]) != TargetChanged)
            return null;
        if (ReadConflict(output) is not { } conflict)
            return new Transition("failed", "The merge target changed without valid reviewed and target snapshots. Review the delivery evidence.");
        if (steps.Any(step => Text(step.Value?["repairKind"]) == MergeRepairKind))
            return new Transition("failed", "This run has already used its automatic merge correction. Review the delivery evidence before starting a new run.");
        if (Graph.MergeRepairPath(graph, completed, approvals, deliveryId, conflict.ReviewedSnapshot, out var blockedBy) is not { } path)
            return new Transition("failed", blockedBy is null
                ? "Automatic merge correction needs the latest coder, passing tests, and an independent approval for the reviewed snapshot on an active path to delivery."
                : $"Automatic merge correction would invalidate the completed {blockedBy} step. Review its decision or evidence before a new run.");

        var history = new JsonArray();
        AddHistory(history, 0, path.CoderId, "coder", completed[path.CoderId]!.AsObject());
        foreach (var testId in path.TestIds)
            AddHistory(history, 0, testId, "test", completed[testId]!.AsObject());
        AddHistory(history, 0, path.ReviewerId, "reviewer", completed[path.ReviewerId]!.AsObject());
        AddHistory(history, 0, deliveryId, "deliver", delivery);
        delivery["repairKind"] = MergeRepairKind;
        delivery["repairHistory"] = history;
        var request = new Request(1, path.ReviewerId, path.CoderId, conflict.TargetSnapshot,
            ["Reapply the reviewed task to the updated merge target, preserving its independent changes and the original acceptance criteria."]);
        return Queue(delivery, new Checkpoint(request, path.TestIds, DeliveryId: deliveryId, Conflict: conflict));
    }

    public static Transition? BeginFromTest(JsonObject graph, JsonObject steps, JsonObject completed, JsonObject profiles, string testId)
    {
        var failedTest = steps[testId]!.AsObject();
        var output = failedTest["output"] as JsonObject;
        if (!HasTestFailureEvidence(output) || Snapshot(output) is not { } snapshot)
            return null;
        if (Graph.InitialTestRepairPath(graph, completed, testId, snapshot, out var blockedBy) is not { } path)
            return new Transition("failed", blockedBy is null
                ? "Automatic correction needs a connected coder, test, and independent reviewer for this snapshot."
                : $"Automatic correction would invalidate the completed {blockedBy} step. Review its decision or evidence before a new run.");

        var history = new JsonArray();
        AddHistory(history, 0, path.CoderId, "coder", completed[path.CoderId]!.AsObject());
        foreach (var id in path.TestIds.Where(id => id != testId))
            if (steps[id] is JsonObject result)
                AddHistory(history, 0, id, "test", result);
        AddHistory(history, 0, testId, "test", failedTest);

        var reviewer = new JsonObject { ["status"] = "pending", ["output"] = null, ["repairHistory"] = history };
        steps[path.ReviewerId] = reviewer;
        return StartRound(graph, steps, reviewer, profiles, path.ReviewerId, path.CoderId, path.TestIds, snapshot,
            TestFindings(testId), Array.IndexOf(path.TestIds, testId) + 1);
    }

    private static string[] TestFindings(string testId) =>
        [$"Fix the recorded test failure in {testId}. Use its diagnostic and acceptance evidence to correct the implementation or missing verification."];

    private static Transition StartRound(JsonObject graph, JsonObject steps, JsonObject reviewer, JsonObject profiles, string reviewerId, string coderId,
        string[] tests, string snapshot, string[] findings, int failedPosition)
    {
        var round = NextRound(steps);
        var limit = Graph.CorrectionRoundLimit(graph);
        var request = new Request(round, reviewerId, coderId, snapshot, findings);
        var checkpoint = new Checkpoint(request, tests, ManualRound: Graph.RequiresCorrectionConfirmation(graph));
        if (!CanReplaySequence(profiles, reviewer["repairHistory"]!.AsArray(), checkpoint.OrdinaryNodes))
            return Stop(reviewer, "stopped", McpReplayError);
        if (checkpoint.ManualRound && round <= HardRoundLimit)
            return Stop(reviewer, "awaiting_confirmation", ConfirmationMessage,
                checkpoint with { Request = request with { Round = round - 1 }, Position = failedPosition }, roundStarted: false);
        if (round <= limit)
            return Queue(reviewer, checkpoint);
        return Stop(reviewer, "exhausted", round > HardRoundLimit ? HardLimitMessage() : ExhaustedMessage(limit),
            checkpoint with { Request = request with { Round = round - 1 }, Position = failedPosition }, roundStarted: false);
    }

    public static Transition Advance(JsonObject steps, Checkpoint checkpoint, string type, JsonObject result, JsonObject graph, JsonObject profiles)
    {
        if (checkpoint.Conflict is not null)
            return AdvanceMerge(steps, checkpoint, type, result);

        var request = checkpoint.Request;
        var reviewer = steps[request.ReviewerId]!.AsObject();
        var history = reviewer["repairHistory"]!.AsArray();
        var status = Text(result["status"]);
        if (status == "waiting_connection")
            return WaitForConnection(history, checkpoint, type, result);

        var output = result["output"] as JsonObject;
        var snapshot = Snapshot(output);
        var sameSnapshot = snapshot == request.ExpectedSnapshot;
        var success = status == "succeeded" && (type switch
        {
            "coder" => snapshot is not null && snapshot.Length == request.ExpectedSnapshot.Length && output?["changed"] is JsonValue changed &&
                changed.TryGetValue<bool>(out var edited) && edited != sameSnapshot,
            "test" => sameSnapshot,
            "reviewer" => sameSnapshot && Text(output?["verdict"]) == "approve" && output?["findings"] is JsonArray { Count: 0 },
            _ => false
        });
        if (status == "succeeded" && !success)
        {
            result["status"] = "failed";
            result["output"] = new JsonObject
            {
                ["summary"] = "The correction step did not verify its expected snapshot or return an admissible result.",
                ["snapshot"] = snapshot
            };
        }
        AddHistory(history, request.Round, checkpoint.NodeId, type, result);

        if (type == "reviewer")
            reviewer["output"] = result["output"]?.DeepClone();
        if (success && type == "reviewer")
        {
            reviewer["status"] = "succeeded";
            reviewer["repairState"] = "approved";
            reviewer.Remove(CheckpointField);
            return new Transition("queued");
        }
        if (success)
        {
            steps[checkpoint.NodeId] = result;
            return Queue(reviewer, checkpoint with
            {
                Position = checkpoint.Position + 1,
                Request = request with { ExpectedSnapshot = snapshot! }
            });
        }

        string[]? findings = null;
        if (status == "failed" && sameSnapshot)
        {
            if (type == "reviewer" && Text(output?["verdict"]) == "request_changes")
                findings = Findings(output);
            if (type == "test" && HasTestFailureEvidence(output))
                findings = request.Findings;
            if (type == "coder" && checkpoint.Position == 0 && CoderDiagnostic(output) is not null)
                findings = request.Findings;
        }
        var recoverable = status == "failed" && !HasRecordedEffects(output) && (type switch
        {
            "coder" => sameSnapshot && IsUnchanged(output) || IsLegacyFormatFailure(output) ||
                Text(output?["errorCode"]) == ConnectionUnavailable,
            "test" => sameSnapshot,
            "reviewer" => sameSnapshot || snapshot is null && Text(output?["summary"]) == InvalidReviewSummary,
            _ => false
        });
        if (findings is null)
            return Stop(reviewer, "stopped", $"The {type} step could not finish review correction round {request.Round}. Review the step evidence.",
                recoverable ? checkpoint : null);
        if (!CanReplaySequence(profiles, history, checkpoint.OrdinaryNodes))
            return Stop(reviewer, "stopped", McpReplayError, recoverable ? checkpoint : null);
        var next = checkpoint with { Position = 0, Request = request with { Round = NextRound(steps), Findings = findings } };
        var roundLimit = Graph.CorrectionRoundLimit(graph);
        if (next.Request.Round > HardRoundLimit && checkpoint.ManualRound)
            return Stop(reviewer, "exhausted", HardLimitMessage(), checkpoint);
        if (checkpoint.ManualRound && Graph.RequiresCorrectionConfirmation(graph) && next.Request.Round <= HardRoundLimit)
            return Stop(reviewer, "awaiting_confirmation", ConfirmationMessage, checkpoint);
        if (checkpoint.ManualRound || next.Request.Round > roundLimit)
            return Stop(reviewer, "exhausted", checkpoint.ManualRound
                ? "The manually requested correction round did not pass. Review its findings and test results."
                : ExhaustedMessage(roundLimit), checkpoint);
        return Queue(reviewer, next);
    }

    /// <summary>
    /// True when a standard correction coder reported it cannot implement the findings without changing anything,
    /// so the owner may be asked instead of stopping the run.
    /// </summary>
    public static bool CanAskOwner(JsonObject steps, Checkpoint checkpoint, string type, JsonObject result, JsonObject profiles)
    {
        if (type != "coder" || checkpoint.Position != 0 || checkpoint.Conflict is not null || checkpoint.DeliveryId is not null ||
            checkpoint.Request.MergeConflict is not null || Text(result["status"]) != "failed" ||
            result["output"] is not JsonObject output || Text(output["errorCode"]) != CannotImplement ||
            string.IsNullOrWhiteSpace(Text(output["reason"])) || Snapshot(output) != checkpoint.Request.ExpectedSnapshot ||
            !IsUnchanged(output) || HasRecordedEffects(output) || steps[checkpoint.OwnerId]?["repairHistory"] is not JsonArray history)
            return false;
        return CanReplayRole(profiles, checkpoint.Request.CoderId) && CanReplaySequence(profiles, history, checkpoint.OrdinaryNodes);
    }

    /// <summary>Skipping is only offered for reviewer findings on the tested snapshot, never for a test-origin round.</summary>
    public static bool OffersSkip(JsonObject steps, Checkpoint checkpoint)
    {
        var last = (steps[checkpoint.OwnerId]?["repairHistory"] as JsonArray)?.OfType<JsonObject>()
            .LastOrDefault(entry => Text(entry["type"]) == "reviewer");
        var output = last?["output"] as JsonObject;
        return Text(output?["verdict"]) == "request_changes" && Snapshot(output) == checkpoint.Request.ExpectedSnapshot &&
            Findings(output) is { } findings && findings.SequenceEqual(checkpoint.Request.Findings);
    }

    /// <summary>Records the coder's report and parks the run on the reviewer step with the owner's question.</summary>
    public static Transition AskOwner(JsonObject steps, Checkpoint checkpoint, JsonObject result, JsonObject gate)
    {
        var reviewer = steps[checkpoint.OwnerId]!.AsObject();
        AddHistory(reviewer["repairHistory"]!.AsArray(), checkpoint.Request.Round, checkpoint.Request.CoderId, "coder", result);
        reviewer["status"] = "waiting_approval";
        reviewer["output"] = gate;
        reviewer["repairState"] = "active";
        return new Transition("waiting_approval") { PendingNodeId = checkpoint.OwnerId };
    }

    /// <summary>Applies the owner's answer to the gated reviewer. The repair checkpoint stays for an explanation and is removed by a skip.</summary>
    public static void ResumeAfterAnswer(JsonObject steps, string ownerId, OwnerDecision decision)
    {
        var request = Pending(steps)!.Request;
        var reviewer = steps[ownerId]!.AsObject();
        var last = reviewer["repairHistory"]!.AsArray().OfType<JsonObject>().LastOrDefault(entry => Text(entry["type"]) == "reviewer");
        reviewer["output"] = last?["output"]?.DeepClone();
        if (!decision.Skip)
        {
            reviewer["status"] = "pending";
            return;
        }
        var owner = new JsonObject
        {
            ["decision"] = "skip_findings",
            ["actor"] = decision.Actor,
            ["actorId"] = decision.ActorId.ToString(),
            ["decidedAt"] = DateTimeOffset.UtcNow.ToString("O"),
            ["correctionRound"] = request.Round,
            ["clarificationRound"] = decision.ClarificationRound
        };
        if (decision.Note is not null)
            owner["note"] = decision.Note;
        var output = reviewer["output"] as JsonObject ?? new JsonObject();
        output["skippedFindings"] = JsonSerializer.SerializeToNode(request.Findings, Api.JsonOptions);
        output["ownerDecision"] = owner;
        reviewer["output"] = output;
        reviewer["status"] = "succeeded";
        reviewer["repairState"] = "skipped";
        reviewer.Remove(CheckpointField);
        reviewer.Remove(StoppedCheckpointField);
    }

    private static string HardLimitMessage() =>
        $"The run has used its review correction limit of {HardRoundLimit} rounds. Review the remaining findings and test results.";

    private static string ExhaustedMessage(int roundLimit) => roundLimit == 2
        ? "The run has used both review correction rounds. Review the remaining findings and test results."
        : $"The run has used its automatic review correction limit of {roundLimit} rounds. Review the remaining findings and test results.";

    public static Recovery? Recover(JsonObject graph, JsonObject steps, JsonObject profiles)
    {
        var candidates = steps.Where(pair => Text(pair.Value?["repairKind"]) is null &&
            Text(pair.Value?["repairState"]) is "stopped" or "exhausted" or "awaiting_confirmation" && pair.Value?["repairHistory"] is JsonArray).ToArray();
        if (candidates is not [{ Key: var ownerId, Value: JsonObject owner }] || owner["repairHistory"] is not JsonArray history ||
            history.Count < 2 || history[^1] is not JsonObject failure || Text(failure["status"]) != "failed" ||
            Text(failure["nodeId"]) is not { } failedNodeId || owner.ContainsKey(CheckpointField))
            return null;

        var stopped = (owner[StoppedCheckpointField] as JsonObject)?.Deserialize<StoppedCheckpoint>(Api.JsonOptions);
        var initialEntries = history.OfType<JsonObject>().TakeWhile(entry => Round(entry) == 0).ToArray();
        var originalFailure = initialEntries.LastOrDefault();
        if (Text(originalFailure?["status"]) != "failed" || Snapshot(originalFailure?["output"] as JsonObject) is not { } originalSnapshot)
            return null;

        var initial = Completed(steps);
        foreach (var id in stopped?.Checkpoint.TestIds ?? [])
            initial.Remove(id);
        foreach (var entry in initialEntries)
            if (Text(entry["nodeId"]) is { } id)
            {
                if (Text(entry["status"]) == "succeeded")
                    initial[id] = entry.DeepClone();
                else
                    initial.Remove(id);
            }

        string coderId;
        string[] testIds;
        string[] originalFindings;
        if (Text(originalFailure?["type"]) == "reviewer" && Text(originalFailure?["nodeId"]) == ownerId &&
            Text(originalFailure?["output"]?["verdict"]) == "request_changes" && Findings(originalFailure?["output"] as JsonObject) is { } findings &&
            Graph.ReviewRepairPath(graph, initial, ownerId, originalSnapshot, out _) is { } reviewPath)
        {
            (coderId, testIds) = reviewPath;
            originalFindings = findings;
        }
        else if (stopped is not null && Text(originalFailure?["type"]) == "test" && Text(originalFailure?["nodeId"]) is { } failedTestId &&
            HasTestFailureEvidence(originalFailure?["output"] as JsonObject) &&
            Graph.InitialTestRepairPath(graph, initial, failedTestId, originalSnapshot, out _) is { } testPath && testPath.ReviewerId == ownerId)
        {
            (coderId, testIds) = (testPath.CoderId, testPath.TestIds);
            originalFindings = TestFindings(failedTestId);
        }
        else
            return null;

        if (initialEntries[0] is not { } originalCoder || Text(originalCoder["nodeId"]) != coderId ||
            Text(originalCoder["type"]) != "coder" || Text(originalCoder["status"]) != "succeeded" ||
            Snapshot(originalCoder["output"] as JsonObject) != originalSnapshot)
            return null;

        var legacy = stopped is null;
        if (legacy)
        {
            if (Text(owner["repairState"]) != "stopped" || history.Count != initialEntries.Length + 1 ||
                Round(failure) != 1 || Text(failure["type"]) != "coder" || failedNodeId != coderId ||
                !IsLegacyFormatFailure(failure["output"] as JsonObject) || initialEntries.Length != testIds.Length + 2 ||
                initialEntries.Skip(1).Take(testIds.Length).Where(entry => Text(entry["type"]) == "test" &&
                    Text(entry["status"]) == "succeeded" && Snapshot(entry["output"] as JsonObject) == originalSnapshot)
                    .Select(entry => Text(entry["nodeId"])).SequenceEqual(testIds) == false)
                return null;
            stopped = new(new Checkpoint(new Request(1, ownerId, coderId, originalSnapshot, originalFindings), testIds), true);
        }

        var checkpoint = stopped!.Checkpoint;
        var request = checkpoint.Request;
        var nextRound = NextRound(steps);
        var verifiedCoder = history.OfType<JsonObject>().LastOrDefault(entry => Text(entry["nodeId"]) == coderId &&
            Text(entry["type"]) == "coder" && Text(entry["status"]) == "succeeded");
        if (checkpoint.DeliveryId is not null || checkpoint.Conflict is not null || request.MergeConflict is not null ||
            request.ReviewerId != ownerId || request.CoderId != coderId || !testIds.SequenceEqual(checkpoint.TestIds) ||
            checkpoint.Position < 0 || checkpoint.Position > testIds.Length + 1 || checkpoint.NodeId != failedNodeId ||
            request.Round > HardRoundLimit || (stopped.RoundStarted ? request.Round < 1 : request.Round != nextRound - 1) ||
            Round(failure) != (stopped.RoundStarted ? request.Round : 0) ||
            Snapshot(verifiedCoder?["output"] as JsonObject) != request.ExpectedSnapshot ||
            Text(steps[coderId]?["status"]) != "succeeded" || Snapshot(steps[coderId]?["output"] as JsonObject) != request.ExpectedSnapshot)
            return null;

        var failedOutput = failure["output"] as JsonObject;
        var noReportedEffects = !HasRecordedEffects(failedOutput);
        var retryStep = stopped.RoundStarted && CanReplaySequence(profiles, history, checkpoint.OrdinaryNodes.Skip(checkpoint.Position));
        var safeCoderInput = Text(failure["type"]) switch
        {
            "coder" => retryStep,
            "test" => HasTestFailureEvidence(failedOutput),
            "reviewer" => Text(failedOutput?["verdict"]) == "request_changes" && Findings(failedOutput) is not null,
            _ => false
        };
        var continueRound = nextRound <= HardRoundLimit && safeCoderInput && noReportedEffects &&
            CanReplaySequence(profiles, history, checkpoint.OrdinaryNodes);
        return retryStep || continueRound ? new Recovery(checkpoint, failedNodeId, retryStep, continueRound,
            continueRound && nextRound <= Graph.CorrectionRoundLimit(graph), nextRound, history.Count) : null;
    }

    public static Checkpoint Requeue(JsonObject steps, Recovery recovery, bool continueRound, bool automatic, CoderConnection? coderOverride)
    {
        var checkpoint = recovery.Checkpoint;
        var owner = steps[checkpoint.OwnerId]!.AsObject();
        if (continueRound)
        {
            var last = owner["repairHistory"]!.AsArray()[^1];
            checkpoint = checkpoint with
            {
                Position = 0,
                ManualRound = !automatic,
                Request = checkpoint.Request with
                {
                    Round = recovery.NextRound,
                    Findings = Text(last?["type"]) == "reviewer" && Findings(last?["output"] as JsonObject) is { } findings
                        ? findings : checkpoint.Request.Findings
                }
            };
        }
        if (coderOverride is not null)
            checkpoint = checkpoint with { CoderOverride = coderOverride };
        owner["status"] = "pending";
        Queue(owner, checkpoint);
        return checkpoint;
    }

    public static bool CanReplayRole(JsonObject profiles, string nodeId) =>
        profiles[nodeId] is null || profiles[nodeId]?["profile"]?["mcpServers"] is JsonArray { Count: 0 };

    public static Transition? BlockUnsafeDispatch(JsonObject steps, Checkpoint checkpoint, JsonObject profiles)
    {
        if (checkpoint.Conflict is not null)
            return null;
        var owner = steps[checkpoint.OwnerId]!.AsObject();
        return CanReplaySequence(profiles, owner["repairHistory"]!.AsArray(), checkpoint.OrdinaryNodes.Skip(checkpoint.Position))
            ? null : Stop(owner, "stopped", McpReplayError);
    }

    public static bool HasOrdinaryCheckpoint(JsonObject steps) => steps.Any(pair => Text(pair.Value?["repairKind"]) is null &&
        (pair.Value?[CheckpointField] is JsonObject || pair.Value?["repairHistory"] is JsonArray &&
            Text(pair.Value?["repairState"]) is "stopped" or "exhausted" or "awaiting_confirmation"));

    private static JsonObject Completed(JsonObject steps) => new(steps.Where(pair => Text(pair.Value?["status"]) is "succeeded" or "skipped")
        .Select(pair => KeyValuePair.Create(pair.Key, (JsonNode?)ForPrevious(pair.Value!.AsObject()))));

    private static Transition AdvanceMerge(JsonObject steps, Checkpoint checkpoint, string type, JsonObject result)
    {
        var request = checkpoint.Request;
        var delivery = steps[checkpoint.OwnerId]!.AsObject();
        var history = delivery["repairHistory"]!.AsArray();
        var status = Text(result["status"]);
        if (status == "waiting_connection")
            return WaitForConnection(history, checkpoint, type, result);
        if (type == "deliver" && status is "waiting_external" or "interrupted")
        {
            if (status == "waiting_external" && Snapshot(result["output"] as JsonObject) != request.ExpectedSnapshot)
            {
                result["status"] = "failed";
                AddHistory(history, request.Round, checkpoint.NodeId, type, result);
                return Stop(delivery, "stopped", "The pending pull request did not match the reviewed correction snapshot.");
            }
            if (Text(history[^1]?["status"]) == "waiting_external")
                history.RemoveAt(history.Count - 1);
            AddHistory(history, request.Round, checkpoint.NodeId, type, result);
            delivery["status"] = status;
            delivery["output"] = result["output"]?.DeepClone();
            return new Transition(status);
        }

        var output = result["output"] as JsonObject;
        var snapshot = Snapshot(output);
        var sameSnapshot = snapshot == request.ExpectedSnapshot;
        var noChange = type == "coder" && sameSnapshot && output?["changed"] is JsonValue changed &&
            changed.TryGetValue<bool>(out var edited) && !edited;
        var success = status == "succeeded" && (type switch
        {
            "coder" => snapshot is not null && snapshot.Length == request.ExpectedSnapshot.Length && !sameSnapshot &&
                snapshot != checkpoint.Conflict!.ReviewedSnapshot && output?["changed"] is JsonValue edit &&
                edit.TryGetValue<bool>(out var applied) && applied,
            "test" => sameSnapshot,
            "reviewer" => sameSnapshot && Text(output?["verdict"]) == "approve" && output?["findings"] is JsonArray { Count: 0 },
            "deliver" => sameSnapshot && Text(output?["mergeState"]) is "merged" or "pending",
            _ => false
        });
        if (status == "succeeded" && !success)
            result["status"] = "failed";
        AddHistory(history, request.Round, checkpoint.NodeId, type, result);

        if (type == "deliver")
        {
            delivery["output"] = result["output"]?.DeepClone();
            if (success)
            {
                delivery["status"] = "succeeded";
                delivery["repairState"] = "approved";
                delivery.Remove(CheckpointField);
                return new Transition("queued");
            }
            if (status == "failed" && Text(output?["errorCode"]) == TargetChanged)
                return sameSnapshot && ReadConflict(output) is not null
                    ? Stop(delivery, "exhausted", "The merge target changed again after automatic correction. Review the delivery evidence before starting a new run.")
                    : Stop(delivery, "stopped", "The repeated merge attempt returned invalid target change evidence. Review the delivery receipt.");
        }
        if (noChange)
            return Stop(delivery, "stopped", "The merge correction produced no new changes. Review the updated target and the retained delivery evidence.");
        if (!success)
            return Stop(delivery, "stopped", status == "succeeded"
                ? $"The {type} step did not verify its expected snapshot or return an admissible merge correction result."
                : $"The {type} step could not finish automatic merge correction. Review the step evidence.");

        if (type == "reviewer")
        {
            // Keep any review correction rounds that finished before the target moved.
            var reviewer = steps[checkpoint.NodeId]!.AsObject();
            reviewer["status"] = "succeeded";
            reviewer["output"] = output!.DeepClone();
        }
        else
            steps[checkpoint.NodeId] = result;
        return Queue(delivery, checkpoint with
        {
            Position = checkpoint.Position + 1,
            Request = request with { ExpectedSnapshot = snapshot! }
        });
    }

    private static Transition WaitForConnection(JsonArray history, Checkpoint checkpoint, string type, JsonObject result)
    {
        var beforeDispatch = checkpoint.Conflict is null && IsPreDispatchWait(result);
        // Repeated resume attempts before a binding is available are the same suspended operation.
        if (history[^1] is JsonObject previous && Text(previous["status"]) == "waiting_connection" &&
            Text(previous["nodeId"]) == checkpoint.NodeId && Round(previous) == checkpoint.Request.Round && !HasRecordedEffects(previous["output"]))
        {
            // A later local pause cannot erase the possibility of an earlier dispatch.
            beforeDispatch &= IsPreDispatchWait(previous);
            history.RemoveAt(history.Count - 1);
        }
        AddHistory(history, checkpoint.Request.Round, checkpoint.NodeId, type, result);
        if (beforeDispatch)
            history[^1]![PreDispatchWaitField] = true;
        return new Transition("waiting_connection");
    }

    private static bool IsPreDispatchWait(JsonObject step) => Text(step["status"]) == "waiting_connection" &&
        step[PreDispatchWaitField] is JsonValue value && value.TryGetValue<bool>(out var beforeDispatch) && beforeDispatch;

    public static JsonObject DispatchEvidence(JsonObject completed, JsonObject steps, Checkpoint checkpoint)
    {
        // Native workers consume the structured summaries, so keep bulky artifacts in the run history.
        var evidence = (JsonObject)completed.DeepClone();
        foreach (var step in evidence.Select(pair => pair.Value).OfType<JsonObject>())
            (step["output"] as JsonObject)?.Remove("artifacts");

        if (checkpoint.DeliveryId is { } deliveryId)
        {
            if (checkpoint.Position == 0)
            {
                var delivery = ForPrevious(steps[deliveryId]!.AsObject());
                (delivery["output"] as JsonObject)?.Remove("artifacts");
                evidence[deliveryId] = delivery;
                return evidence;
            }

            // The same hash cannot stand in for a freshly dispatched test or review.
            var freshlyRunTests = Math.Min(checkpoint.Position - 1, checkpoint.TestIds.Length);
            foreach (var testId in checkpoint.TestIds.Skip(freshlyRunTests))
                evidence.Remove(testId);
            if (checkpoint.NodeId != deliveryId)
                evidence.Remove(checkpoint.Request.ReviewerId);
        }

        if (checkpoint.Position > 0)
        {
            foreach (var testId in checkpoint.TestIds)
            {
                if (!evidence.TryGetPropertyValue(testId, out var test))
                    continue;
                evidence.Remove(testId);
                if (Snapshot(test?["output"] as JsonObject) == checkpoint.Request.ExpectedSnapshot)
                    evidence.Add(testId, test);
            }
        }

        if (checkpoint.Position == 0)
        {
            var history = steps[checkpoint.OwnerId]!["repairHistory"]!.AsArray();
            var priorRound = history.OfType<JsonObject>().Where(entry => Round(entry) <= checkpoint.Request.Round &&
                Text(entry["status"]) != "waiting_connection").ToArray();
            var failure = priorRound.LastOrDefault();
            if (Text(failure?["type"]) == "coder" && Text(failure?["status"]) == "failed" &&
                failure?["output"] is JsonObject patch && (Snapshot(patch) == checkpoint.Request.ExpectedSnapshot || IsLegacyFormatFailure(patch)) &&
                (CoderDiagnostic(patch) ?? (IsLegacyFormatFailure(patch) ? FormatInvalid : null)) is { } errorCode)
            {
                var originalFailure = priorRound.LastOrDefault(entry => Text(entry["type"]) != "coder");
                AddTestFailureEvidence(evidence, originalFailure, checkpoint.Request.ExpectedSnapshot);

                var summary = Text(patch["summary"]) ?? "The previous patch could not be applied to this snapshot.";
                if (summary.Length > PatchSummaryLimit)
                    summary = summary[..(char.IsHighSurrogate(summary[PatchSummaryLimit - 1]) ? PatchSummaryLimit - 1 : PatchSummaryLimit)];
                // Keep the successful checkout result and append the diagnostic where the runner's evidence tail will retain it.
                evidence[errorCode == FormatInvalid ? "Previous correction format" : "Previous patch application"] = new JsonObject
                {
                    ["status"] = "failed",
                    ["output"] = new JsonObject
                    {
                        ["errorCode"] = errorCode,
                        ["snapshot"] = checkpoint.Request.ExpectedSnapshot,
                        ["changed"] = false,
                        ["summary"] = summary
                    }
                };
            }
            else if (Text(failure?["type"]) == "coder" && Text(failure?["output"]?["errorCode"]) == CannotImplement)
                AddTestFailureEvidence(evidence, priorRound.LastOrDefault(entry => Text(entry["type"]) != "coder"), checkpoint.Request.ExpectedSnapshot);
            else
                AddTestFailureEvidence(evidence, failure, checkpoint.Request.ExpectedSnapshot);
        }
        return evidence;
    }

    private static void AddTestFailureEvidence(JsonObject evidence, JsonObject? failure, string snapshot)
    {
        if (Text(failure?["type"]) != "test" || Text(failure?["status"]) != "failed" ||
            failure?["output"] is not JsonObject output || Snapshot(output) != snapshot)
            return;

        var outputCopy = output.DeepClone().AsObject();
        outputCopy.Remove("artifacts");
        var log = (output["artifacts"] as JsonArray)?.OfType<JsonObject>()
            .FirstOrDefault(item => Text(item["type"]) == "logs");
        if (Text(log?["content"]) is { Length: > 0 } text)
            outputCopy["summary"] = $"{Text(output["summary"])}\n\nTest log tail:\n{text[^Math.Min(text.Length, 3600)..]}";
        var testId = Text(failure["nodeId"])!;
        evidence.Remove(testId);
        evidence[testId] = new JsonObject { ["status"] = "failed", ["output"] = outputCopy };
    }

    public static void StopForEvidenceLimit(JsonObject steps, string reviewerId) =>
        Stop(steps[reviewerId]!.AsObject(), "stopped", EvidenceLimit);

    private static Transition Queue(JsonObject reviewer, Checkpoint next)
    {
        reviewer.Remove(StoppedCheckpointField);
        reviewer["repairState"] = "active";
        if (next.Conflict is null)
            reviewer["repairMode"] = next.ManualRound ? "manual" : "automatic";
        reviewer[CheckpointField] = JsonSerializer.SerializeToNode(next, Api.JsonOptions);
        return new Transition("queued");
    }

    private static Transition Stop(JsonObject reviewer, string state, string error, Checkpoint? recover = null, bool roundStarted = true)
    {
        reviewer["status"] = "failed";
        reviewer["repairState"] = state;
        reviewer.Remove(CheckpointField);
        if (recover is not null)
        {
            reviewer["repairMode"] = recover.ManualRound ? "manual" : "automatic";
            reviewer[StoppedCheckpointField] = JsonSerializer.SerializeToNode(new StoppedCheckpoint(recover, roundStarted), Api.JsonOptions);
        }
        else
            reviewer.Remove(StoppedCheckpointField);
        return new Transition("failed", error);
    }

    private static int NextRound(JsonObject steps) => steps.Where(pair => Text(pair.Value?["repairKind"]) is null).SelectMany(pair =>
        (pair.Value?["repairHistory"] as JsonArray)?.OfType<JsonObject>() ?? [])
        .Select(Round).DefaultIfEmpty().Max() + 1;

    private static int Round(JsonObject entry) => entry["round"]!.GetValue<int>();

    private static void AddHistory(JsonArray history, int round, string nodeId, string type, JsonObject result) =>
        history.Add(new JsonObject
        {
            ["round"] = round,
            ["nodeId"] = nodeId,
            ["type"] = type,
            ["status"] = result["status"]!.DeepClone(),
            ["output"] = result["output"]?.DeepClone()
        });

    private static string[]? Findings(JsonObject? output)
    {
        if (output?["findings"] is not JsonArray { Count: > 0 and <= 12 } items)
            return null;
        var findings = new List<string>(items.Count);
        foreach (var item in items)
        {
            if (Text(item) is not { } finding || string.IsNullOrWhiteSpace(finding) || finding.Contains('\0') ||
                finding.EnumerateRunes().Take(2001).Count() > 2000)
                return null;
            findings.Add(finding);
        }
        return findings.Sum(Encoding.UTF8.GetByteCount) <= 16_384 ? findings.ToArray() : null;
    }

    private static bool HasTestFailureEvidence(JsonObject? output) =>
        Text(output?["errorCode"]) != "verification_unavailable" &&
        (output?["checks"] is JsonArray { Count: > 0 } ||
         output?["exitCode"] is JsonValue code && code.TryGetValue<int>(out var exitCode) && exitCode > 0);

    private static string? CoderDiagnostic(JsonObject? output) =>
        Text(output?["errorCode"]) is (PatchApplyFailed or FormatInvalid) and var code &&
        IsUnchanged(output) && !HasRecordedEffects(output) ? code : null;

    private static bool IsUnchanged(JsonObject? output) => output?["changed"] is JsonValue value &&
        value.TryGetValue<bool>(out var changed) && !changed;

    private static bool CanReplaySequence(JsonObject profiles, JsonArray history, IEnumerable<string> nodes)
    {
        var scheduled = nodes.ToHashSet(StringComparer.Ordinal);
        return !history.OfType<JsonObject>().Any(entry => Text(entry["nodeId"]) is { } id && scheduled.Contains(id) &&
            (HasRecordedEffects(entry["output"]) || !IsPreDispatchWait(entry) && !CanReplayRole(profiles, id)));
    }

    private static bool HasRecordedEffects(JsonNode? output) => output is JsonObject details &&
        details["mcpCalls"] is not (null or JsonArray { Count: 0 });

    private static bool IsLegacyFormatFailure(JsonObject? output) => Text(output?["summary"]) == LegacyFormatSummary &&
        output?["snapshot"] is null && output?["errorCode"] is null && output?["mcpCalls"] is null;

    internal static string? Snapshot(JsonObject? output, string field = "snapshot") =>
        Text(output?[field]) is { } snapshot && SnapshotId().IsMatch(snapshot) ? snapshot : null;

    private static MergeConflict? ReadConflict(JsonObject? output) =>
        Snapshot(output) is { } reviewed && Snapshot(output, "targetSnapshot") is { } target &&
        reviewed.Length == target.Length && reviewed != target ? new MergeConflict(reviewed, target) : null;

    private static string? Text(JsonNode? value) => value is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;

    [GeneratedRegex(@"\A[0-9a-f]{40}(?:[0-9a-f]{24})?\z")]
    private static partial Regex SnapshotId();
}
