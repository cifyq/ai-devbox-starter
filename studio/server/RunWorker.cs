using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Studio.Engine;

namespace Studio.Server;

internal sealed class RunWorker(RunQueue queue, ActionOperations actions, Subflows subflows, IHttpClientFactory clients, Settings settings,
    ILogger<RunWorker> logger, RepositoryGrants repositoryGrants, Store store) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        while (!stoppingToken.IsCancellationRequested)
        {
            try
            {
                var claim = await queue.ClaimNext(stoppingToken);
                if (claim is not null)
                {
                    await Process(claim, stoppingToken);
                    continue;
                }
            }
            catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
            {
                return;
            }
            catch (Exception error)
            {
                logger.LogWarning("Studio queue operation failed ({ErrorType}).", error.GetType().Name);
            }
            await Task.Delay(TimeSpan.FromMilliseconds(750), stoppingToken);
        }
    }

    private async Task Process(RunQueue.Claim claim, CancellationToken stoppingToken)
    {
        using var lease = CancellationTokenSource.CreateLinkedTokenSource(stoppingToken);
        var heartbeat = KeepLease(claim, lease);
        string? activeNode = null;
        try
        {
            if (!await queue.IsAuthorized(claim, lease.Token))
            {
                await queue.Save(claim, "failed", null, "The run requester no longer has access to this project.", lease.Token);
                return;
            }
            async Task Mark(string nodeId, CancellationToken ct, string? kind = null, int? round = null)
            {
                activeNode = nodeId;
                if (!await queue.MarkNode(claim, nodeId, ct, kind, round))
                {
                    await lease.CancelAsync();
                    ct.ThrowIfCancellationRequested();
                    throw new OperationCanceledException(ct);
                }
            }

            var steps = claim.Run.Steps.DeepClone().AsObject();
            var completed = new JsonObject(steps.Where(pair => pair.Value?["status"]?.GetValue<string>() is "succeeded" or "skipped")
                .Select(pair => KeyValuePair.Create<string, JsonNode?>(pair.Key, ReviewRepair.ForPrevious(pair.Value!.AsObject()))));
            var repair = ReviewRepair.Pending(steps);
            var staging = StagingRepair.Pending(steps);
            string? nodeId;
            string next;
            string? error = null;
            string? gateNode = null;
            string? spanStatus = null;
            if (staging is not null)
            {
                nodeId = staging.Stage.NodeId;
                var node = claim.Graph["nodes"]!.AsArray().OfType<JsonObject>()
                    .Single(item => item["id"]!.GetValue<string>() == nodeId).DeepClone().AsObject();
                await Mark(nodeId, lease.Token, "staging", staging.Cycle);
                (next, error) = await ExecuteStagingRepair(claim, steps, completed, staging, node, lease.Token, status => spanStatus = status);
            }
            else if (repair is not null && ReviewRepair.BlockUnsafeDispatch(steps, repair, claim.AgentProfiles) is { } blockedRepair)
            {
                nodeId = repair.NodeId;
                (next, error) = blockedRepair;
            }
            else if (repair is not null)
            {
                nodeId = repair.NodeId;
                var node = claim.Graph["nodes"]!.AsArray().OfType<JsonObject>()
                    .Single(item => item["id"]!.GetValue<string>() == nodeId).DeepClone().AsObject();
                await Mark(nodeId, lease.Token, "correction", repair.Request.Round);
                JsonObject RepairEvidence(JsonObject previous) => ReviewRepair.DispatchEvidence(previous, steps, repair);
                var type = node["type"]!.GetValue<string>();
                var result = type == "deliver"
                    ? await ExecuteDelivery(claim, node, node["config"]!.AsObject(), completed, lease.Token, prepareEvidence: RepairEvidence)
                    : await ExecuteRemote(claim, node, node["config"]!.AsObject(), completed, lease.Token,
                        repair.DispatchRequest, repair.TestIds, prepareEvidence: RepairEvidence,
                        correctionCoder: type == "coder" ? repair.CoderOverride : null);
                spanStatus = result["status"]?.GetValue<string>();
                ReviewRepair.Transition? transition = null;
                if (ReviewRepair.CanAskOwner(steps, repair, type, result, claim.AgentProfiles))
                {
                    var state = await Clarifications.Load(store, claim.Run.Id, repair.OwnerId, eligible: true, lease.Token);
                    var autonomous = Graph.IsAutonomous(claim.Graph["nodes"]!.AsArray().OfType<JsonObject>()
                        .FirstOrDefault(item => item["id"]?.GetValue<string>() == repair.Request.CoderId));
                    if (Clarifications.RepairGate(repair.Request, result, !autonomous && ReviewRepair.OffersSkip(steps, repair), state) is { } gate)
                    {
                        if (!autonomous)
                            transition = ReviewRepair.AskOwner(steps, repair, result, gate);
                        else if (await Clarifications.StoreAutoExplain(store, claim.Run.Id, repair.OwnerId, gate, lease.Token))
                        {
                            // The owner chose autonomous mode: answer "explain" once per reviewer and retry within the round limit.
                            ReviewRepair.AskOwner(steps, repair, result, gate);
                            ReviewRepair.ResumeAfterAnswer(steps, repair.OwnerId, new ReviewRepair.OwnerDecision(false, Clarifications.AutoActor,
                                Guid.Empty, gate["round"]!.GetValue<int>(), null));
                            transition = new ReviewRepair.Transition("queued");
                        }
                    }
                }
                transition ??= ReviewRepair.Advance(steps, repair, type, result, claim.Graph, claim.AgentProfiles);
                (next, error) = transition;
                gateNode = transition.PendingNodeId;
            }
            else
            {
                if (claim.Run.PendingNodeId is { } requested && IsUndispatchedStaff(steps[requested]) &&
                    Graph.ReadyStaff(claim.Graph, completed, requested) is { } requestedStaff && CanRunParallelStaff(claim, requested))
                {
                    activeNode = requested;
                    await ExecuteStaffBatch(claim, [requestedStaff], steps, completed, lease.Token);
                    return;
                }
                if (Graph.NextNodeId(claim.Graph, completed) is { } nextId &&
                    steps[nextId]?["status"]?.GetValue<string>() is "failed" or "interrupted" &&
                    Graph.ReadyStaff(claim.Graph, completed, nextId) is not null && CanRunParallelStaff(claim, nextId))
                {
                    await queue.Save(claim, steps[nextId]!["status"]!.GetValue<string>(), nextId,
                        "A staff step needs attention before the workflow can continue.", lease.Token);
                    return;
                }
                var batch = Graph.ParallelStaff(claim.Graph, completed, id =>
                    IsUndispatchedStaff(steps[id]) && CanRunParallelStaff(claim, id));
                if (batch.Length > 0)
                {
                    activeNode = batch[0]["id"]!.GetValue<string>();
                    await ExecuteStaffBatch(claim, batch, steps, completed, lease.Token);
                    return;
                }

                JsonObject? executedNode = null;
                var step = await Graph.StepAsync(claim.Graph, completed, async (node, ct) =>
                {
                    await Mark(node["id"]!.GetValue<string>(), ct, node["type"]?.GetValue<string>() == "staff" ? "staff" : "step");
                    executedNode = node;
                    return await ExecuteNode(claim, node, completed, ct);
                }, lease.Token);
                var status = step["status"]!.GetValue<string>();
                spanStatus = executedNode is null ? null : status;
                nodeId = step["nodeId"]?.GetValue<string>();
                if (nodeId is not null)
                {
                    // A later credential check can pause before reaching the broker, so keep the captured revision.
                    if (status == "waiting_connection" && claim.Run.Source["kind"]?.GetValue<string>() == "local" &&
                        PausedCheckoutRevision(claim.Run.Steps[nodeId]) is { } captured && step["output"] is JsonObject waiting)
                        waiting["snapshot"] = captured;
                    if (executedNode?["type"]?.GetValue<string>() == "deliver" && Runs.IsMergeRecheck(steps[nodeId]))
                    {
                        steps[nodeId]!["status"] = status;
                        steps[nodeId]!["output"] = step["output"]?.DeepClone();
                    }
                    else
                        steps[nodeId] = Result(status, step["output"]);
                    var previousStep = claim.Run.Steps[nodeId];
                    if (status == "waiting_approval" && executedNode?["type"]?.GetValue<string>() == "coder" &&
                        Clarifications.KindOf(steps[nodeId]?["output"]) == Clarifications.Kind &&
                        (ReviewRepair.Snapshot(steps[nodeId]!["output"] as JsonObject) ??
                            ReviewRepair.Snapshot(previousStep as JsonObject, ReviewRepair.InitialRetrySnapshotField)) is { } paused)
                        steps[nodeId]![ReviewRepair.InitialRetrySnapshotField] = paused;
                    if (status is ("waiting_connection" or "failed") && executedNode?["type"]?.GetValue<string>() is ("coder" or "test" or "reviewer") &&
                        (ReviewRepair.Snapshot(previousStep as JsonObject, ReviewRepair.InitialRetrySnapshotField) ??
                            PausedCheckoutRevision(previousStep)) is { } retained)
                        steps[nodeId]![ReviewRepair.InitialRetrySnapshotField] = retained;
                }
                ReviewRepair.Transition? correction = null;
                if (status == "failed" && nodeId is not null && executedNode is not null)
                {
                    if (executedNode["type"]?.GetValue<string>() == "reviewer")
                        correction = ReviewRepair.Begin(claim.Graph, steps, completed, claim.AgentProfiles, nodeId);
                    else if (Graph.UsesAdaptiveVerification(executedNode))
                        correction = ReviewRepair.BeginFromTest(claim.Graph, steps, completed, claim.AgentProfiles, nodeId);
                    else if (executedNode["type"]?.GetValue<string>() == "deliver" &&
                        !Runs.IsMergeRecheck(claim.Run.Steps[nodeId]) &&
                        executedNode["config"]?["mode"] is JsonValue deliveryMode &&
                        deliveryMode.TryGetValue<string>(out var mode) && mode == "merge-pr" &&
                        claim.Run.Source["kind"]?.GetValue<string>() == "git")
                        correction = ReviewRepair.BeginMerge(claim.Graph, steps, completed, claim.Run.Approvals, nodeId);
                    else
                        correction = StagingRepair.Begin(claim, steps, completed, executedNode);
                }
                (next, error) = correction ?? new ReviewRepair.Transition(status switch
                {
                    "succeeded" or "skipped" => "queued",
                    "completed" => "succeeded",
                    "waiting_connection" or "waiting_approval" or "waiting_external" or "failed" or "interrupted" => status,
                    _ => throw new DispatchUncertain()
                });
            }

            if (nodeId is not null && JsonSerializer.SerializeToUtf8Bytes(steps, Api.JsonOptions).Length > 4 * 1024 * 1024)
            {
                steps = claim.Run.Steps;
                if (staging is not null)
                    StagingRepair.Stop(steps[staging.VerifyId]!.AsObject(), "stopped", ReviewRepair.EvidenceLimit);
                else if (repair is null)
                    steps[nodeId] = Result("failed", new JsonObject { ["summary"] = ReviewRepair.EvidenceLimit });
                else
                    ReviewRepair.StopForEvidenceLimit(steps, repair.OwnerId);
                next = "failed";
                error = ReviewRepair.EvidenceLimit;
                spanStatus = "failed";
            }
            var pending = next is "waiting_connection" or "waiting_approval" or "waiting_external" or "interrupted" ||
                next == "failed" && steps[nodeId ?? ""]?["output"] is JsonObject details &&
                (details.ContainsKey("operationId") || details.ContainsKey("retryable")) ? gateNode ?? nodeId : null;
            if (next == "failed")
                error ??= "A workflow step failed. Review the step evidence.";
            await queue.Save(claim with { Run = claim.Run with { Steps = steps } }, next, pending, error, lease.Token, spanStatus);
        }
        catch (OperationCanceledException) when (lease.IsCancellationRequested)
        {
            // Cancellation or loss of the lease prevents checkpointing. Expiration marks uncertain runs interrupted.
        }
        catch (Exception error) when (!lease.IsCancellationRequested)
        {
            logger.LogWarning("Studio run {RunId} could not checkpoint a step ({ErrorType}).", claim.Run.Id, error.GetType().Name);
            var message = "The result of the current step is uncertain. Check external effects before restarting this run.";
            await queue.Interrupt(claim, activeNode, message, lease.Token);
        }
        finally
        {
            await lease.CancelAsync();
            await heartbeat;
        }
    }

    private async Task<ReviewRepair.Transition> ExecuteStagingRepair(RunQueue.Claim claim, JsonObject steps, JsonObject completed,
        StagingRepair.Checkpoint checkpoint, JsonObject node, CancellationToken ct, Action<string?> executed)
    {
        var stage = checkpoint.Stage;
        var verify = steps[checkpoint.VerifyId]!.AsObject();
        var config = node["config"]!.AsObject();
        if (stage.Type == "approval")
        {
            if (!checkpoint.ApprovalRequested)
            {
                steps[stage.NodeId] = Result("waiting_approval", new JsonObject
                {
                    ["prompt"] = config["prompt"]?.DeepClone(), ["stagingCorrectionCycle"] = checkpoint.Cycle,
                    ["snapshot"] = checkpoint.MergeSnapshot ?? checkpoint.ExpectedSnapshot,
                    ["gateToken"] = Guid.NewGuid().ToString("D")
                });
                StagingRepair.SaveCheckpoint(verify, checkpoint with { ApprovalRequested = true });
                executed("waiting_approval");
                return new("waiting_approval");
            }
            executed(steps[stage.NodeId]?["status"]?.GetValue<string>());
            return StagingRepair.Advance(steps, checkpoint, steps[stage.NodeId]!.AsObject());
        }

        JsonObject RepairEvidence(JsonObject previous) => StagingRepair.DispatchEvidence(previous, steps, checkpoint);
        JsonObject result;
        if (stage.Type == "condition")
            result = await ExecuteNode(claim, node, RepairEvidence(completed), ct);
        else if (stage.Type == "action")
        {
            var previousOperation = stage.NodeId == checkpoint.PipelineId ? checkpoint.PipelineOperationId : checkpoint.VerifyOperationId;
            var revision = checkpoint.MergeSnapshot ?? throw new InvalidOperationException("A corrected merge must precede staging actions.");
            result = await actions.Execute(claim, node, RepairEvidence(completed), ct,
                new ActionOperations.Correction(checkpoint.Cycle, previousOperation, revision));
        }
        else if (stage.Type == "deliver")
        {
            var recheck = checkpoint.MergeSubmitted;
            if (!recheck)
            {
                checkpoint = checkpoint with { MergeSubmitted = true };
                StagingRepair.SaveCheckpoint(verify, checkpoint);
                if (!await queue.SaveStaffResult(claim, checkpoint.VerifyId, verify, ct))
                    throw new OperationCanceledException("The staging correction lost its merge claim.");
            }
            config["base"] = checkpoint.TargetRef["refs/heads/".Length..];
            result = await ExecuteDelivery(claim, node, config, completed, ct, checkpoint, recheck, RepairEvidence);
            if (!recheck && result["status"]?.GetValue<string>() == "waiting_connection")
            {
                checkpoint = checkpoint with { MergeSubmitted = false };
                StagingRepair.SaveCheckpoint(verify, checkpoint);
            }
        }
        else
            result = await ExecuteRemote(claim, node, config, completed, ct, checkpoint.Repair, checkpoint.TestIds,
                staging: checkpoint.Source, prepareEvidence: RepairEvidence);
        executed(result["status"]?.GetValue<string>());
        return StagingRepair.Advance(steps, checkpoint, result);
    }

    internal static bool CanRunParallelStaff(RunQueue.Claim claim, string id) =>
        claim.AgentProfiles[id]?["profile"]?["mcpServers"] is JsonArray { Count: 0 };

    private static bool IsUndispatchedStaff(JsonNode? step) => step is null || step["status"]?.GetValue<string>() == "queued";

    private async Task ExecuteStaffBatch(RunQueue.Claim claim, JsonObject[] nodes, JsonObject steps, JsonObject completed, CancellationToken ct)
    {
        var ids = nodes.Select(node => node["id"]!.GetValue<string>()).ToArray();
        if (!await queue.ReserveStaff(claim, ids, ct))
            throw new OperationCanceledException("The staff batch lost its run claim.");
        var results = await Task.WhenAll(nodes.Select(async node =>
        {
            var id = node["id"]!.GetValue<string>();
            JsonObject result;
            try
            {
                result = await ExecuteNode(claim, node, completed, ct);
                if (result["status"]?.GetValue<string>() is not ("succeeded" or "failed" or "waiting_connection"))
                    throw new DispatchUncertain();
            }
            catch (Exception error) when (error is not OperationCanceledException && !ct.IsCancellationRequested)
            {
                logger.LogWarning("Staff step {NodeId} could not confirm its result ({ErrorType}).", id, error.GetType().Name);
                result = Result("interrupted", new JsonObject { ["summary"] = "The staff runner did not confirm its result." });
            }
            result["staffBatch"] = true;
            if (!await queue.SaveStaffResult(claim, id, result, ct, closeSpan: true))
                throw new OperationCanceledException("The staff batch lost its run claim.");
            return (Id: id, Result: result, Status: result["status"]!.GetValue<string>());
        }));

        foreach (var (id, result, _) in results)
            steps[id] = result;
        var stop = results.OrderBy(completedStep => completedStep.Status switch
            { "interrupted" => 0, "failed" => 1, "waiting_connection" => 2, _ => 3 }).First();
        var queued = stop.Status == "succeeded";
        await queue.Save(claim with { Run = claim.Run with { Steps = steps } }, queued ? "queued" : stop.Status,
            queued ? null : stop.Id, queued || stop.Status == "waiting_connection" ? null : "A staff step needs attention before the workflow can continue.", ct);
    }

    private async Task KeepLease(RunQueue.Claim claim, CancellationTokenSource lease)
    {
        try
        {
            using var timer = new PeriodicTimer(TimeSpan.FromSeconds(2));
            while (await timer.WaitForNextTickAsync(lease.Token))
            {
                if (!await queue.Renew(claim, lease.Token))
                    break;
            }
        }
        catch (OperationCanceledException) when (lease.IsCancellationRequested)
        {
            return;
        }
        catch (Exception error)
        {
            logger.LogWarning("Studio could not renew run {RunId} ({ErrorType}).", claim.Run.Id, error.GetType().Name);
        }
        await lease.CancelAsync();
    }

    private async Task<JsonObject> ExecuteNode(RunQueue.Claim claim, JsonObject node, JsonObject completed, CancellationToken ct)
    {
        var type = node["type"]!.GetValue<string>();
        var config = node["config"] as JsonObject ?? new JsonObject();
        var input = claim.Run.Input;
        if (type is "trigger" or "transform" or "condition" && Graph.RequiresGitHubIssue(claim.Graph))
        {
            if (GitHubIssueTask.FromRun(claim.Run) is not { } issue)
                return Result("failed", new JsonObject { ["summary"] = GitHubIssueTask.RequiresWebhook });
            input = issue.Input();
        }
        var selected = type is "transform" or "condition" ? SelectInput(config, completed, input) : default;
        return type switch
        {
            "trigger" => Result("succeeded", TaskOrigin.Output(claim.Run.Trigger, input)),
            "transform" => Transform(config, selected.Value),
            "condition" => Result("succeeded", Evaluate(config, selected)),
            "approval" => Result("waiting_approval", new JsonObject { ["prompt"] = config["prompt"]?.DeepClone() }),
            "join" => Result("succeeded", new JsonObject { ["results"] = new JsonObject(Graph.ActivePredecessors(claim.Graph, completed,
                node["id"]!.GetValue<string>()).Select(id => KeyValuePair.Create(id, completed[id]?["output"]?.DeepClone()))) }),
            "action" => await actions.Execute(claim, node, completed, ct),
            "subflow" => await subflows.Execute(claim, node, completed, ct),
            "deliver" => await ExecuteDelivery(claim, node, config, completed, ct),
            _ => await ExecuteRemote(claim, node, config, completed, ct)
        };
    }

    private static JsonObject Transform(JsonObject config, JsonNode? selected)
    {
        var value = config.ContainsKey("value") ? config["value"] : selected;
        if (config["parseJson"]?.GetValue<bool>() != true)
            return Result("succeeded", value);
        if (value is JsonValue scalar && scalar.TryGetValue<string>(out var text) && text.Length <= 32 * 1024)
        {
            try
            {
                var parsed = JsonNode.Parse(text, documentOptions: new JsonDocumentOptions { MaxDepth = 16 });
                if (parsed is JsonObject or JsonArray)
                    return Result("succeeded", parsed);
            }
            catch (JsonException)
            {
                // Explain the required output format without echoing the agent's raw response.
            }
        }
        return Result("failed", new JsonObject { ["summary"] = "The selected text must contain a JSON object or array of up to 32 KiB." });
    }

    private async Task<JsonObject> ExecuteDelivery(RunQueue.Claim claim, JsonObject node, JsonObject config, JsonObject completed, CancellationToken ct,
        StagingRepair.Checkpoint? staging = null, bool stagingRecheck = false, Func<JsonObject, JsonObject>? prepareEvidence = null)
    {
        var nodeId = node["id"]!.GetValue<string>();
        var old = claim.Run.Steps[nodeId]?["output"] as JsonObject;
        if (staging is not null && old?["snapshot"]?.GetValue<string>() != staging.ExpectedSnapshot)
            old = null;
        if (old?["mergeState"]?.GetValue<string>() == "pending" && !Runs.HasExactMergeRequest(old))
            return UnidentifiedPullRequest(old);
        var recheck = Runs.HasExactMergeRequest(old) &&
            (old!["mergeState"]?.GetValue<string>() == "pending" || old.ContainsKey("mergePolls"));
        var polls = recheck && old!["mergePolls"] is JsonValue count && count.TryGetValue<int>(out var previousPolls) ? previousPolls : 0;
        if (polls >= 120)
        {
            var stopped = old!.DeepClone().AsObject();
            stopped["summary"] = "The provider has not confirmed the merge. Recheck the same pull request to continue.";
            stopped["retryable"] = true;
            return Result("interrupted", stopped);
        }
        if (config["mode"]?.GetValue<string>() is "draft-pr" or "approved-pr" or "merge-pr")
        {
            var trusted = await Clarifications.OwnerSkippedReviewers(store, claim, ct);
            var suggested = SuggestedSnapshots(claim.Graph, claim.Run.Steps);
            var reviewed = claim.Run.Steps.Where(pair => trusted.Contains(pair.Key)).Select(pair => pair.Value?["output"]).OfType<JsonObject>()
                .Where(output => output["skippedFindings"] is JsonArray).Select(output => ReviewRepair.Snapshot(output)).FirstOrDefault(item => item is not null) ??
                (suggested.Count == 0 ? null : suggested[0]);
            var shown = reviewed ?? DeliveredCoderSnapshot(claim.Graph, claim.Run.Steps);
            var original = config["body"] is JsonValue text && text.TryGetValue<string>(out var configured) ? configured : $"Reviewed Studio snapshot `{shown}`.";
            var skipped = reviewed is not null ? SkippedFindingsSection(claim.Run.Steps, trusted, MaxPullRequestBody - original.Length) : null;
            var unsupported = NotImplementedSection(claim.Run.Steps, claim.Graph, MaxPullRequestBody - original.Length - (skipped?.Length ?? 0));
            var suggestions = SuggestionsSection(claim.Run.Steps, claim.Graph, suggested,
                Math.Min(MaxPullRequestBody - original.Length - (skipped?.Length ?? 0) - (unsupported?.Length ?? 0), MaxSuggestionsSection));
            var blocked = EnvironmentBlockedSection(claim.Run.Steps, claim.Graph, suggested,
                Math.Min(MaxPullRequestBody - original.Length - (skipped?.Length ?? 0) - (unsupported?.Length ?? 0) - (suggestions?.Length ?? 0), MaxSuggestionsSection));
            if (reviewed is not null && (skipped is not null || suggestions is not null || blocked is not null) || unsupported is not null)
            {
                node = node.DeepClone().AsObject();
                config = node["config"] as JsonObject ?? new JsonObject();
                node["config"] = config;
                config["body"] = original + (reviewed is not null ? skipped : null) + unsupported + (reviewed is not null ? suggestions : null) + (reviewed is not null ? blocked : null);
            }
        }
        var result = await ExecuteRemote(claim, node, config, completed, ct, recheckMerge: recheck || stagingRecheck,
            staging: staging?.Source, prepareEvidence: prepareEvidence);
        var status = result["status"]!.GetValue<string>();
        var output = result["output"] as JsonObject;
        if (recheck && status != "waiting_connection" &&
            (!JsonNode.DeepEquals(old!["snapshot"], output?["snapshot"]) ||
             !JsonNode.DeepEquals(old["pullRequestUrl"], output?["pullRequestUrl"]) ||
             status == "succeeded" && output?["mergeState"]?.GetValue<string>() is not ("pending" or "merged")))
        {
            var uncertain = old.DeepClone().AsObject();
            uncertain["summary"] = "The provider response did not match the recorded pull request. Recheck its status to continue.";
            uncertain["retryable"] = true;
            return Result("interrupted", uncertain);
        }
        if (status == "succeeded" && output?["mergeState"]?.GetValue<string>() == "pending" && !Runs.HasExactMergeRequest(output))
            return UnidentifiedPullRequest(output);
        if (status == "succeeded" && output?["mergeState"]?.GetValue<string>() == "pending" &&
            (recheck || staging is not null || claim.Run.Trigger["confirmMergeForParent"]?.GetValue<bool>() == true ||
                Graph.RequiresMergeCompletion(claim.Graph, nodeId)))
        {
            output["mergePolls"] = recheck ? polls + 1 : 0;
            result["status"] = "waiting_external";
        }
        else if (recheck && status == "waiting_connection")
        {
            var waiting = old!.DeepClone().AsObject();
            if (output is not null)
                foreach (var key in new[] { "summary", "aliases" })
                    if (output.TryGetPropertyValue(key, out var value))
                        waiting[key] = value?.DeepClone();
            result["output"] = waiting;
        }
        return result;
    }

    /// <summary>The pull request body section for review findings the project owner chose to skip, or null when none were skipped.</summary>
    internal static string? SkippedFindingsSection(JsonObject steps, IReadOnlySet<string> trusted, int limit)
    {
        limit = Math.Min(limit, 4000);
        var findings = steps.Where(pair => trusted.Contains(pair.Key)).Select(pair => pair.Value?["output"]).OfType<JsonObject>().Where(output => output["ownerDecision"] is JsonObject)
            .SelectMany(output => (output["skippedFindings"] as JsonArray)?.Select(item => item is JsonValue value && value.TryGetValue<string>(out var text) ? text : null) ?? [])
            .Where(item => item is not null).Select(item => Clarifications.Collapse(item!, 300)).Where(item => item.Length > 0).ToArray();
        if (findings.Length == 0)
            return null;
        var section = new StringBuilder("\n\nSkipped review findings (project owner decision in Studio):");
        var header = section.Length;
        foreach (var finding in findings)
        {
            var line = "\n- " + finding;
            if (section.Length + line.Length > limit)
                break;
            section.Append(line);
        }
        return section.Length > header ? section.ToString() : null;
    }

    /// <summary>
    /// True when the run was started by an external event (webhook, GitHub issue, tracker key pull) rather than by a member from the panel or API,
    /// or by a schedule. Decided from the stored origin, never from whether the intake text could be parsed. Subflow children and restarts keep the origin.
    /// </summary>
    internal static bool ExternalOrigin(JsonObject trigger) =>
        trigger["provider"] is not JsonValue provider || !provider.TryGetValue<string>(out var name) || name is not ("manual" or "schedule") ||
        trigger.ContainsKey("githubIssue") || trigger.ContainsKey("taskIdentity") || trigger.ContainsKey("intake");

    /// <summary>The snapshot of the last coder step that recorded one, for a default body when no reviewer snapshot is known.</summary>
    private static string? DeliveredCoderSnapshot(JsonObject graph, JsonObject steps) =>
        graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "coder")
            .Select(item => ReviewRepair.Snapshot(steps[item["id"]!.GetValue<string>()]?["output"] as JsonObject)).LastOrDefault(item => item is not null);

    private const int MaxAgentContextBytes = 256 * 1024;

    /// <summary>
    /// Plain-text context files for an agent coder: findings.json (correction round, findings, merge-conflict snapshots) and
    /// answers.json (owner answers including the automatic explain). Both are copies of what the dispatch already carries.
    /// </summary>
    internal static JsonObject AgentContext(JsonObject body, ReviewRepair.Request? repair)
    {
        var files = new JsonObject();
        if (repair is not null)
            files["findings.json"] = new JsonObject
            {
                ["correctionRound"] = repair.Round, ["expectedSnapshot"] = repair.ExpectedSnapshot,
                ["findings"] = new JsonArray(repair.Findings.Select(item => (JsonNode)Clarifications.Collapse(item, 2000)).ToArray()),
                ["mergeConflict"] = repair.MergeConflict is { } conflict
                    ? new JsonObject { ["reviewedSnapshot"] = conflict.ReviewedSnapshot, ["targetSnapshot"] = conflict.TargetSnapshot } : null
            }.ToJsonString(Api.JsonOptions);
        var answers = new JsonObject();
        if (body["clarification"]?["answers"] is JsonArray asked && asked.Count > 0)
            answers["clarifications"] = asked.DeepClone();
        if (body["repairClarification"] is JsonObject explained)
            answers["repairClarification"] = explained.DeepClone();
        if (answers.Count > 0)
            files["answers.json"] = answers.ToJsonString(Api.JsonOptions);
        return Encoding.UTF8.GetByteCount(files.ToJsonString()) <= MaxAgentContextBytes ? files : new JsonObject();
    }

    private const int MaxNotImplementedSection = 4000;

    /// <summary>
    /// The pull request body section for operations a coder step reported as unsupported by Studio (and parts it did not implement).
    /// Only succeeded coder-type nodes contribute; unique entries of up to 300 characters; null when none or no room.
    /// </summary>
    internal static string? NotImplementedSection(JsonObject steps, JsonObject graph, int limit)
    {
        limit = Math.Min(limit, MaxNotImplementedSection);
        var items = new List<string>();
        foreach (var node in graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "coder"))
        {
            if (steps[node["id"]!.GetValue<string>()] is not JsonObject step || step["status"]?.GetValue<string>() != "succeeded" ||
                step["output"] is not JsonObject output)
                continue;
            if (output["unsupportedOperations"] is JsonArray operations)
                foreach (var entry in operations.OfType<JsonObject>())
                    items.Add(entry["operation"] is JsonValue operation && operation.TryGetValue<string>(out var text) ? text : "");
            if (output["notImplemented"] is JsonValue missing && missing.TryGetValue<string>(out var note))
                items.Add(note);
        }
        var unique = items.Select(item => Clarifications.Collapse(item, 300)).Where(item => item.Length > 0)
            .Distinct(StringComparer.Ordinal).ToArray();
        if (unique.Length == 0)
            return null;
        var section = new StringBuilder("\n\nNot implemented (unsupported by Studio):");
        var header = section.Length;
        foreach (var item in unique)
        {
            var line = "\n- " + item;
            if (section.Length + line.Length > limit)
                break;
            section.Append(line);
        }
        return section.Length > header ? section.ToString() : null;
    }

    private const int MaxSuggestionsSection = 2000;

    private static IEnumerable<JsonObject> ReviewerOutputs(JsonObject graph, JsonObject steps) =>
        graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "reviewer")
            .Select(item => steps[item["id"]!.GetValue<string>()]?["output"] as JsonObject).OfType<JsonObject>();

    /// <summary>The snapshots of coder steps that a reviewer output with suggestions refers to, in step order.</summary>
    private static List<string> SuggestedSnapshots(JsonObject graph, JsonObject steps)
    {
        var coders = graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "coder")
            .Select(item => ReviewRepair.Snapshot(steps[item["id"]!.GetValue<string>()]?["output"] as JsonObject)).Where(item => item is not null).ToHashSet();
        return ReviewerOutputs(graph, steps).Where(output => output["suggestions"] is JsonArray || output["environmentBlocked"] is JsonArray)
            .Select(output => ReviewRepair.Snapshot(output)).Where(item => item is not null && coders.Contains(item)).Select(item => item!).Distinct().ToList();
    }

    /// <summary>The pull request body section for the reviewer's non-blocking suggestions on the delivered snapshot, or null when there are none or no room.</summary>
    internal static string? SuggestionsSection(JsonObject steps, JsonObject graph, IReadOnlyCollection<string> snapshots, int limit)
    {
        var items = ReviewerOutputs(graph, steps)
            .Where(output => output["suggestions"] is JsonArray && ReviewRepair.Snapshot(output) is { } snapshot && snapshots.Contains(snapshot))
            .SelectMany(output => ((JsonArray)output["suggestions"]!).Select(item => item is JsonValue value && value.TryGetValue<string>(out var text) ? text : null))
            .Where(item => item is not null).Select(item => Clarifications.Collapse(item!, 300)).Where(item => item.Length > 0).Take(5).ToArray();
        if (items.Length == 0)
            return null;
        var section = new StringBuilder("\n\nNon-blocking review suggestions (Studio reviewer):");
        var header = section.Length;
        foreach (var item in items)
        {
            var line = "\n- " + item;
            if (section.Length + line.Length > Math.Min(limit, MaxSuggestionsSection))
                break;
            section.Append(line);
        }
        return section.Length > header ? section.ToString() : null;
    }

    /// <summary>The pull request body section for what the reviewer could not verify in the Studio environment, on the delivered snapshot, or null when there is none or no room.</summary>
    internal static string? EnvironmentBlockedSection(JsonObject steps, JsonObject graph, IReadOnlyCollection<string> snapshots, int limit)
    {
        var items = ReviewerOutputs(graph, steps)
            .Where(output => output["environmentBlocked"] is JsonArray && ReviewRepair.Snapshot(output) is { } snapshot && snapshots.Contains(snapshot))
            .SelectMany(output => ((JsonArray)output["environmentBlocked"]!).Select(item => item is JsonValue value && value.TryGetValue<string>(out var text) ? text : null))
            .Where(item => item is not null).Select(item => Clarifications.Collapse(item!, 300)).Where(item => item.Length > 0).Take(5).ToArray();
        if (items.Length == 0)
            return null;
        var section = new StringBuilder("\n\nNot verifiable in the Studio environment (Studio reviewer):");
        var header = section.Length;
        foreach (var item in items)
        {
            var line = "\n- " + item;
            if (section.Length + line.Length > Math.Min(limit, MaxSuggestionsSection))
                break;
            section.Append(line);
        }
        return section.Length > header ? section.ToString() : null;
    }

    private const int MaxPullRequestBody = 16_384;

    /// <summary>The owner's skip decision for the snapshot being delivered, sent so the runner can accept it in place of review evidence.</summary>
    internal static JsonObject? ReviewOverride(JsonObject graph, JsonObject completed, IReadOnlySet<string> trusted)
    {
        var coders = graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "coder")
            .Select(item => ReviewRepair.Snapshot(completed[item["id"]!.GetValue<string>()]?["output"] as JsonObject)).Where(item => item is not null).ToHashSet();
        foreach (var (id, step) in completed)
        {
            if (!trusted.Contains(id) || step?["output"] is not JsonObject output || output["ownerDecision"] is not JsonObject decision ||
                decision["decision"]?.GetValue<string>() != "skip_findings" || ReviewRepair.Snapshot(output) is not { } snapshot || !coders.Contains(snapshot))
                continue;
            var findings = (output["skippedFindings"] as JsonArray)?.Select(item => item is JsonValue value && value.TryGetValue<string>(out var text) ? text : null)
                .Where(item => item is not null).Select(item => Clarifications.Collapse(item!, 2000)).Where(item => item.Length > 0).Take(20)
                .Select(item => (JsonNode)item).ToArray() ?? [];
            if (findings.Length == 0 || decision["actorId"] is not JsonValue actor || decision["decidedAt"] is not JsonValue decided)
                continue;
            return new JsonObject
            {
                ["reviewerId"] = id, ["snapshot"] = snapshot, ["decision"] = "skip_findings", ["actorId"] = actor.ToString(),
                ["decidedAt"] = decided.ToString(), ["skippedFindings"] = new JsonArray(findings)
            };
        }
        return null;
    }

    private static JsonObject UnidentifiedPullRequest(JsonObject output)
    {
        var uncertain = output.DeepClone().AsObject();
        uncertain["summary"] = "The provider did not identify the submitted pull request. Check the provider before starting another run.";
        return Result("interrupted", uncertain);
    }

    private async Task<JsonObject> ExecuteRemote(RunQueue.Claim claim, JsonObject node, JsonObject config, JsonObject completed, CancellationToken ct,
        ReviewRepair.Request? repair = null, string[]? repairTests = null, bool recheckMerge = false, StagingRepair.Checkout? staging = null,
        Func<JsonObject, JsonObject>? prepareEvidence = null, ReviewRepair.CoderConnection? correctionCoder = null)
    {
        var type = node["type"]!.GetValue<string>();
        var issueTask = Graph.RequiresGitHubIssue(claim.Graph);
        var issue = issueTask ? GitHubIssueTask.FromRun(claim.Run) : null;
        if (issueTask && issue is null)
            return Result("failed", new JsonObject { ["summary"] = GitHubIssueTask.RequiresWebhook });
        // Jira runs give agent steps the trimmed issue fields. HTTP bodies, transforms and conditions keep the raw payload.
        var tracker = issue is null ? TrackerTask.FromRun(claim.Run) : null;
        var input = issue?.Input() ?? (tracker is not null && type is "council" or "coder" or "test" or "reviewer" or "staff" or "agent"
            ? tracker.Input() : claim.Run.Input);
        // Untrusted intake text (tracker task or GitHub issue) never reaches an agent-mode coder unless the node opts in.
        var downgraded = type == "coder" && Graph.IsAgentExecution(node) && node["config"]?["agentOnIntake"]?.GetValue<bool>() != true &&
            ExternalOrigin(claim.Run.Trigger);
        if (downgraded)
        {
            node = node.DeepClone().AsObject();
            var coderConfig = node["config"]!.AsObject();
            coderConfig["execution"] = "prompt";
            coderConfig.Remove("agentLimits");
            // Agent coders cannot ask, so a downgraded one keeps that behaviour unless the node says otherwise.
            coderConfig["interaction"] ??= "autonomous";
            config = coderConfig;
        }
        SourceSpec? source = null;
        var sourceData = claim.Run.Source;
        if (staging is not null)
        {
            sourceData = sourceData.DeepClone().AsObject();
            sourceData["ref"] = staging.BaseSnapshot;
        }
        try
        {
            // The broker checks the local path when capturing it and can reuse the checkout after the import is gone.
            if (UsesCheckout(type))
                source = settings.Approve(sourceData.Deserialize<SourceSpec>(Api.JsonOptions), checkLocalDirectory: false);
        }
        catch (ApiError error)
        {
            return Result("failed", new JsonObject { ["summary"] = error.Message });
        }
        if (type == "http" && config["bodyFrom"] is JsonObject selection)
        {
            var selected = SelectInput(selection, completed, input);
            if (!selected.Exists)
                return Result("failed", new JsonObject { ["summary"] = "The HTTP body selection is unavailable. Check its output node and path." });
            config.Remove("bodyFrom");
            config["body"] = selected.Value?.DeepClone();
        }
        var nodeId = node["id"]!.GetValue<string>();
        var retainedSnapshot = repair is null && staging is null && type is ("coder" or "test" or "reviewer")
            ? ReviewRepair.Snapshot(claim.Run.Steps[nodeId] as JsonObject, ReviewRepair.InitialRetrySnapshotField) : null;
        var profile = claim.AgentProfiles[nodeId] as JsonObject;
        if (type == "staff" && profile is null)
            return Result("failed", new JsonObject { ["summary"] = "Select a staff profile and publish the flow before running it." });
        var pinned = AgentProfiles.Prepare(config, profile);
        var approved = claim.Run.Approvals[nodeId]?["approved"]?.GetValue<bool>() == true;
        var explicitGitHub = claim.Run.Trigger["explicitGithubCheckout"]?.GetValue<bool>() == true;
        var pausedLocalRevision = source?.Kind == "local" && retainedSnapshot is null ? PausedCheckoutRevision(claim.Run.Steps[nodeId]) : null;
        var snapshotExists = retainedSnapshot is not null || staging is null && claim.Graph["nodes"]!.AsArray().Any(prior =>
            UsesCheckout(prior?["type"]?.GetValue<string>()) &&
            completed[prior!["id"]!.GetValue<string>()]?["status"]?.GetValue<string>() == "succeeded");
        // Frozen at the first dispatch of an agent step; later steps and retries of this run reuse the same value.
        // It is resolved before any repository credential is minted so an oversized record fails without side effects.
        JsonObject? frozenContext = null;
        if (type is "council" or "coder" or "reviewer" or "staff" or "agent")
        {
            frozenContext = await ProjectContext.Frozen(store, claim.Run.Id, claim.ProjectId, ct);
            if (frozenContext is null)
                return Result("failed", new JsonObject
                {
                    ["summary"] = "Proje bağlamı 16 KiB sınırını aşıyor. Proje bağlamını kısaltıp çalıştırmayı yeniden başlatın.",
                    ["errorCode"] = "project_context_too_large"
                });
        }
        var clarification = type == "coder"
            ? await Clarifications.Load(store, claim.Run.Id, nodeId, Clarifications.Eligible(claim, node, repair, staging), ct) : null;
        RepositoryGrants.Dispatch? repositoryCheckout = null;
        RepositoryGrants.Dispatch? repositoryDelivery = null;
        if (UsesCheckout(type) && source?.Kind == "git")
        {
            var checkoutGrantId = RepositoryGrants.CheckoutId(claim.Graph, source);
            try
            {
                if (checkoutGrantId is { } readId && !explicitGitHub &&
                    string.IsNullOrWhiteSpace(config["sourceConnection"]?.GetValue<string>()))
                {
                    var grant = (await repositoryGrants.Select(claim, readId, source, RepositoryGrants.Checkout, ct))!;
                    repositoryCheckout = snapshotExists || recheckMerge
                        ? new RepositoryGrants.Dispatch(RepositoryGrants.Location(grant.Provider, grant.Config), null)
                        : await repositoryGrants.Credential(claim, grant, source, RepositoryGrants.Checkout, ct);
                }
                if (type == "deliver" && RepositoryGrants.IsDelivery(config))
                {
                    var explicitId = RepositoryGrants.ExplicitDeliveryId(config);
                    var grantId = explicitId ?? (string.IsNullOrWhiteSpace(config["connection"]?.GetValue<string>()) ? checkoutGrantId : null);
                    if (grantId is { } writeId && await repositoryGrants.Select(claim, writeId, source, RepositoryGrants.PullRequest, ct,
                        optionalPurpose: explicitId is null) is { } grant)
                    {
                        repositoryDelivery = config["mode"]?.GetValue<string>() == "approved-pr" && !approved
                            ? new RepositoryGrants.Dispatch(RepositoryGrants.Location(grant.Provider, grant.Config), null)
                            : await repositoryGrants.Credential(claim, grant, source, RepositoryGrants.PullRequest, ct);
                    }
                }
            }
            catch (ApiError error)
            {
                return Result("failed", new JsonObject { ["summary"] = error.Message,
                    ["errorCode"] = error.Status is 400 or 409 ? "git_access_denied" : "git_unavailable" });
            }
        }
        var workflowAlias = repositoryCheckout is null && UsesCheckout(type) && source?.Kind == "git" &&
            claim.Run.Trigger["explicitGithubCheckout"]?.GetValue<bool>() != true &&
            string.IsNullOrWhiteSpace(config["sourceConnection"]?.GetValue<string>()) ? WorkflowSource.CheckoutAlias(claim.Graph) : null;
        if (workflowAlias is not null)
            config["sourceConnection"] = workflowAlias;
        var codexOnly = type == "council" && config["mode"]?.GetValue<string>() == Graph.CodexOnlyCouncilMode;
        if (codexOnly && source?.Kind != "git")
            config.Remove("sourceConnection");
        var configuredAliases = ConnectionAliases(type, config, codexOnly, repositoryDelivery is not null);
        RunQueue.RunnerConnection? replacement = null;
        if (correctionCoder is not null)
        {
            var alias = $"studio-correction-{correctionCoder.Id:N}";
            while (configuredAliases.Contains(alias) || pinned.ContainsKey(alias))
                alias += "_";
            replacement = await queue.CorrectionCredential(claim, correctionCoder, alias, settings, ct);
            if (replacement is null)
                return CorrectionConnectionUnavailable();
            if (config["connection"]?.GetValue<string>() is { } originalAlias)
            {
                configuredAliases.Remove(originalAlias);
                pinned.Remove(originalAlias);
            }
            if (config["agent"]?.GetValue<string>() != correctionCoder.Provider)
                config.Remove("model");
            config["agent"] = correctionCoder.Provider;
            config["connection"] = alias;
        }
        var aliases = configuredAliases.Except(pinned.Keys, StringComparer.Ordinal).ToArray();
        Dictionary<string, string>? requiredProviders = null;
        if (workflowAlias is not null)
        {
            if (pinned.ContainsKey(workflowAlias) || configuredAliases.Count(alias => alias == workflowAlias) > 1)
                return Result("failed", new JsonObject { ["summary"] = "Use a separate alias for the workflow repository checkout." });
            requiredProviders = new(StringComparer.Ordinal)
            {
                [workflowAlias] = new Uri(source!.Location!).IdnHost == "dev.azure.com" ? "azure-devops" : "github"
            };
        }
        if (codexOnly)
        {
            var codexAlias = config["connections"]!["codex"]!.GetValue<string>();
            requiredProviders ??= new(StringComparer.Ordinal);
            requiredProviders.Add(codexAlias, "codex");
            if (workflowAlias is null && config["sourceConnection"]?.GetValue<string>() is { } sourceAlias)
            {
                var sourceProvider = new Uri(source!.Location!).IdnHost == "dev.azure.com" ? "azure-devops" : "github";
                if (!requiredProviders.TryAdd(sourceAlias, sourceProvider))
                    return Result("failed", new JsonObject { ["summary"] = "The Council needs separate Codex and repository connection aliases." });
            }
        }
        var connections = await queue.Credentials(claim, aliases, settings, ct, requiredProviders);
        var missing = aliases.Except(connections.Select(connection => connection.Name), StringComparer.Ordinal).ToArray();
        if (missing.Length > 0)
        {
            var waiting = Result("waiting_connection", new JsonObject
            {
                ["summary"] = "Set the required connection bindings and resume this run.",
                ["aliases"] = JsonSerializer.SerializeToNode(missing, Api.JsonOptions)
            });
            if (repair is not null)
                waiting[ReviewRepair.PreDispatchWaitField] = true;
            return waiting;
        }
        if (pinned.Count > 0)
        {
            var profileConnections = await queue.ProfileCredentials(claim.ProjectId, pinned, settings, ct);
            if (profileConnections.Count != pinned.Count)
                return Result("failed", new JsonObject { ["summary"] = "A selected agent profile connection was revoked. Update the profile, then republish the flow." });
            connections.AddRange(profileConnections);
        }
        if (replacement is not null)
            connections.Add(replacement);
        // Checkout credentials travel separately from the grants used by workflow steps.
        GitHubCheckout? githubSource = null;
        if (repositoryCheckout is null && claim.Run.GitHubSourceConnectionId is { } checkoutId &&
            UsesCheckout(type) &&
            source?.Kind == "git" && new Uri(source.Location!).IdnHost == "github.com" && config["sourceConnection"] is null)
        {
            try
            {
                // The broker can reuse an initialized checkout with a null credential. If that volume is missing,
                // the presence of the GitHub checkout envelope prevents a fresh anonymous fetch.
                githubSource = new GitHubCheckout(snapshotExists ? null :
                    await queue.GitHubSourceCredential(claim, checkoutId, source, settings, ct));
            }
            catch (ApiError error)
            {
                var revoked = error.Status is 400 or 409;
                return Result("failed", new JsonObject
                {
                    ["summary"] = error.Message,
                    ["errorCode"] = revoked ? "git_access_denied" : "git_unavailable",
                    ["repoAccess"] = revoked ? "revoked" : "connection",
                    ["source"] = claim.Run.Source.DeepClone()
                });
            }
        }
        var staffNodes = claim.Graph["nodes"]!.AsArray().OfType<JsonObject>()
            .Where(item => item["type"]!.GetValue<string>() == "staff")
            .Select(item => item["id"]!.GetValue<string>()).ToHashSet(StringComparer.Ordinal);
        var predecessors = type == "staff" || type == "coder" && staffNodes.Count > 0
            ? Graph.ActivePredecessors(claim.Graph, completed, nodeId) : [];
        JsonObject previous;
        if (type == "staff")
            previous = CopyEvidence(completed, predecessors);
        else
        {
            var ancestors = Graph.ActiveAncestorIds(claim.Graph, completed, nodeId);
            // Coder corrections can use their earlier checkout result along with injected failure diagnostics.
            var includePriorCoder = type == "coder" && repair is not null;
            previous = CopyEvidence(completed, completed.Select(pair => pair.Key).Where(id =>
                !staffNodes.Contains(id) && (ancestors.Contains(id) || includePriorCoder && id == nodeId)));
        }
        var body = JsonSerializer.SerializeToNode(new
        {
            projectId = claim.ProjectId,
            runId = claim.Run.Id,
            node,
            input,
            source = source is null ? null : sourceData,
            connections,
            githubSource,
            previous = prepareEvidence?.Invoke(previous) ?? previous,
            approved
        }, Api.JsonOptions)!.AsObject();
        if (issue is not null)
            body["githubIssue"] = issue.Identity();
        else if (tracker is not null && type == "deliver")
            body["trackerTask"] = tracker.Identity();
        if (frozenContext is not null)
            body["projectContext"] = frozenContext;
        if (clarification is not null)
            body["clarification"] = Clarifications.Payload(clarification);
        if (type == "coder" && repair is { MergeConflict: null } && staging is null &&
            await Clarifications.RepairPayload(store, claim.Run.Id, repair, ct) is { } explained)
            body["repairClarification"] = explained;
        if (type == "coder" && Graph.IsAgentExecution(node) && AgentContext(body, repair) is { Count: > 0 } agentContext)
            body["agentContext"] = agentContext;
        if (type == "deliver" && ReviewOverride(claim.Graph, completed, await Clarifications.OwnerSkippedReviewers(store, claim, ct)) is { } reviewOverride)
            body["reviewOverride"] = reviewOverride;
        if (type == "staff")
        {
            body.Remove("source");
            body.Remove("githubSource");
            body.Remove("approved");
        }
        else if (type == "coder" && predecessors.Any(staffNodes.Contains))
            body["staffInputs"] = CopyEvidence(completed, predecessors.Where(staffNodes.Contains));
        if (repair is not null)
            body["repair"] = JsonSerializer.SerializeToNode(repair, Api.JsonOptions);
        if (recheckMerge)
            body["recheckMerge"] = true;
        if (repositoryCheckout is not null)
            body["repositoryCheckout"] = JsonSerializer.SerializeToNode(repositoryCheckout, Api.JsonOptions);
        if (repositoryDelivery is not null)
            body["repositoryDelivery"] = JsonSerializer.SerializeToNode(repositoryDelivery, Api.JsonOptions);
        if (staging is not null)
            body["stagingCorrection"] = JsonSerializer.SerializeToNode(staging, Api.JsonOptions);
        if (source?.Kind == "local" && (snapshotExists || pausedLocalRevision is not null))
            body["reuseLocalSource"] = true;
        if (pausedLocalRevision is not null)
            body["expectedLocalSourceRevision"] = pausedLocalRevision;
        if (retainedSnapshot is not null)
            body["expectedRetainedSnapshot"] = retainedSnapshot;
        if (type == "coder" && Graph.VerificationMode(claim.Graph, completed, nodeId, repairTests) is { } verificationMode)
            body["verificationMode"] = verificationMode;
        var payload = JsonSerializer.SerializeToUtf8Bytes(body, Api.JsonOptions);
        if (payload.Length > 2 * 1024 * 1024 || connections.Count > 10)
            return Result("failed", new JsonObject { ["summary"] = "The runner input, connection grants, and previous evidence exceed the dispatch limits." });
        using var request = new HttpRequestMessage(HttpMethod.Post, settings.RunnerUrl) { Content = new ByteArrayContent(payload) };
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.RunnerToken);
        request.Content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
        using var client = clients.CreateClient("runner");
        var mode = type == "deliver" ? config["mode"]?.GetValue<string>() : null;
        var delivery = mode is "merge-pr" or "draft-pr" || mode == "approved-pr" && approved;
        if (!await queue.AdmitRemote(claim, nodeId, delivery, ct, correctionCoder))
        {
            if (correctionCoder is not null)
                return CorrectionConnectionUnavailable();
            throw new OperationCanceledException("The runner dispatch no longer has an active run claim.");
        }
        using var response = await client.SendAsync(request, ct);
        if (!response.IsSuccessStatusCode)
            throw new DispatchUncertain();
        var result = await response.Content.ReadFromJsonAsync<JsonObject>(Api.JsonOptions, ct);
        var status = result?["status"]?.GetValue<string>();
        if (status is not ("succeeded" or "failed" or "waiting_connection" or "waiting_approval"))
            throw new DispatchUncertain();
        var output = result!["output"];
        if (downgraded && output is JsonObject downgradedOutput)
            downgradedOutput["executionDowngraded"] = "intake";
        if (status == "waiting_approval" && (type == "coder" || Clarifications.KindOf(output) == Clarifications.Kind))
        {
            // Only an eligible coder may ask, and only a valid question becomes a gate.
            var gate = clarification is not null && output is JsonObject asked ? Clarifications.Gate(asked, clarification) : null;
            if (gate is null)
                return Result("failed", Clarifications.Invalid(output as JsonObject));
            output = gate;
        }
        if (retainedSnapshot is not null && type is ("test" or "reviewer") && status is ("succeeded" or "failed") &&
            (status == "succeeded" || ReviewRepair.Snapshot(output as JsonObject) is not null) &&
            ReviewRepair.Snapshot(output as JsonObject) != retainedSnapshot)
            return Result("failed", new JsonObject { ["summary"] = "The retry did not confirm the retained checkout snapshot." });
        if (replacement is not null && status == "waiting_connection")
            return CorrectionConnectionUnavailable();
        var secrets = connections.Select(connection => connection.Secret)
            .Concat(githubSource?.Connection is { } checkout ? [checkout.Secret] : [])
            .Concat(repositoryCheckout?.Connection is { } oauthCheckout ? [oauthCheckout.Secret] : [])
            .Concat(repositoryDelivery?.Connection is { } oauthDelivery ? [oauthDelivery.Secret] : [])
            .Append(settings.RunnerToken).OrderByDescending(secret => secret.Length).ToArray();
        var profileRejection = output is JsonObject details && details["connectionScope"] is JsonValue scope &&
            scope.TryGetValue<string>(out var connectionScope) && connectionScope == "profile";
        if (pinned.Count > 0 && status == "waiting_connection" && (profileRejection || aliases.Length == 0))
            return Result("failed", new JsonObject { ["summary"] = "The agent profile connection was rejected. Update the profile, then republish the flow." });
        return Result(status, Redact(output, secrets));
    }

    private static JsonObject CorrectionConnectionUnavailable() => Result("failed", new JsonObject
    {
        ["summary"] = "The selected correction coder connection is no longer available. Choose a different connection and retry the coder step.",
        ["errorCode"] = ReviewRepair.ConnectionUnavailable
    });

    internal static bool UsesCheckout(string? type) => type is "council" or "coder" or "reviewer" or "test" or "deliver";

    private static string? PausedCheckoutRevision(JsonNode? step) => step?["status"]?.GetValue<string>() == "waiting_connection"
        ? ReviewRepair.Snapshot(step["output"] as JsonObject) : null;

    private static JsonObject CopyEvidence(JsonObject completed, IEnumerable<string> ids) =>
        new(ids.Select(id => KeyValuePair.Create(id, completed[id]?.DeepClone() is JsonObject copy
            ? ReviewRepair.ForPrevious(copy) : completed[id]?.DeepClone())));

    internal static List<string> ConnectionAliases(string type, JsonObject config, bool codexOnly, bool repositoryDelivery)
    {
        // Default alias labels are deterministic. Only a UUID chosen for that alias can grant a credential.
        var aliases = new List<string>();
        var configuredAlias = codexOnly ? null : config["connection"]?.GetValue<string>();
        var primaryAlias = !string.IsNullOrWhiteSpace(configuredAlias) ? configuredAlias : type switch
        {
            "coder" or "reviewer" or "staff" => config["agent"] is JsonValue agent && agent.TryGetValue<string>(out var name) ? name : null,
            "agent" => "openai",
            "deliver" when config["mode"] is JsonValue mode && mode.TryGetValue<string>(out var kind) &&
                kind is "approved-pr" or "draft-pr" or "merge-pr" => "delivery",
            _ => null
        };
        if (!repositoryDelivery && !string.IsNullOrWhiteSpace(primaryAlias))
        {
            config["connection"] = primaryAlias;
            aliases.Add(primaryAlias);
        }
        else
            config.Remove("connection");
        if (codexOnly)
        {
            var codexAlias = config["connections"]?["codex"]?.GetValue<string>() ?? "codex";
            config["connections"] = new JsonObject { ["codex"] = codexAlias };
            aliases.Add(codexAlias);
        }
        else if (type == "council")
        {
            if (config["connections"] is not JsonObject council)
            {
                council = new JsonObject();
                config["connections"] = council;
            }
            foreach (var provider in new[] { "codex", "claude" })
            {
                var alias = council[provider]?.GetValue<string>() ?? provider;
                council[provider] = alias;
                aliases.Add(alias);
            }
        }
        var sourceConnection = config["sourceConnection"]?.GetValue<string>();
        if (!string.IsNullOrWhiteSpace(sourceConnection))
            aliases.Add(sourceConnection);
        else
            config.Remove("sourceConnection");
        return aliases;
    }

    private static JsonNode? Redact(JsonNode? output, string[] secrets) => output switch
    {
        JsonObject obj => new JsonObject(obj.Select(pair => KeyValuePair.Create(Scrub(pair.Key, secrets), Redact(pair.Value, secrets)))
            .GroupBy(pair => pair.Key, StringComparer.Ordinal).Select(group => group.Last())),
        JsonArray array => new JsonArray(array.Select(item => Redact(item, secrets)).ToArray()),
        JsonValue value when value.TryGetValue<string>(out var text) => JsonValue.Create(Scrub(text, secrets)),
        _ => output?.DeepClone()
    };

    private static string Scrub(string text, string[] secrets)
    {
        foreach (var secret in secrets)
            text = text.Replace(secret, "[redacted]", StringComparison.Ordinal);
        return text;
    }

    private static (bool Exists, JsonNode? Value) SelectInput(JsonObject config, JsonObject completed, JsonNode? input)
    {
        if (config["source"]?.GetValue<string>() is { } source)
        {
            if (completed[source]?["status"]?.GetValue<string>() != "succeeded")
                return (false, null);
            input = completed[source]?["output"];
        }
        return Select(input, config["path"]?.GetValue<string>());
    }

    private static (bool Exists, JsonNode? Value) Select(JsonNode? input, string? path)
    {
        if (string.IsNullOrWhiteSpace(path))
            return (true, input);
        var current = input;
        foreach (var segment in path.Split('.'))
        {
            if (current is JsonObject obj && obj.TryGetPropertyValue(segment, out var property))
                current = property;
            else if (current is JsonArray list && int.TryParse(segment, out var index) && index >= 0 && index < list.Count)
                current = list[index];
            else
                return (false, null);
        }
        return (true, current);
    }

    private static bool Evaluate(JsonObject config, (bool Exists, JsonNode? Value) selected)
    {
        return config["operator"]?.GetValue<string>() switch
        {
            "equals" => selected.Exists && JsonNode.DeepEquals(selected.Value, config["value"]),
            "notEquals" => !selected.Exists || !JsonNode.DeepEquals(selected.Value, config["value"]),
            "exists" => selected.Exists,
            _ => selected.Value switch
            {
                null => false,
                JsonValue value when value.TryGetValue<bool>(out var boolean) => boolean,
                JsonValue value when value.TryGetValue<string>(out var text) => text.Length > 0,
                JsonValue value when value.TryGetValue<double>(out var number) => number != 0,
                JsonArray array => array.Count > 0,
                JsonObject obj => obj.Count > 0,
                _ => true
            }
        };
    }

    private static JsonObject Result(string status, JsonNode? output) => new() { ["status"] = status, ["output"] = output?.DeepClone() };

    private sealed record GitHubCheckout(RunQueue.RunnerConnection? Connection);
    private sealed class DispatchUncertain : Exception;
}
