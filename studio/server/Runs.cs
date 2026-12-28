using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal static class Runs
{
    internal const string Fields = "id,flow_id,version,status,input,steps,created_at,updated_at,pending_node,parent_run_id,bindings,error,actor_id,approvals,source,origin,github_source_connection_id,step_spans";

    public static void Map(RouteGroupBuilder api)
    {
        var runs = api.MapGroup("/projects/{projectId:guid}/runs");
        runs.MapGet("", List);
        runs.MapPost("", Create);
        JiraIssuePull.Map(api);
        runs.MapGet("/{runId:guid}", Get);
        runs.MapPost("/{runId:guid}/approve", Approve);
        runs.MapPost("/{runId:guid}/answer", Clarifications.Answer);
        runs.MapPost("/{runId:guid}/resume", Resume);
        runs.MapPost("/{runId:guid}/restart", Restart);
        runs.MapPost("/{runId:guid}/retry", Retry);
        runs.MapPost("/{runId:guid}/cancel", Cancel);
    }

    public static async Task<Run> Start(NpgsqlConnection db, Guid projectId, Guid flowId, Flows.Published published, Guid? requestor,
        JsonNode? input, JsonObject bindings, Guid? parent, CancellationToken ct, JsonObject? origin = null,
        Guid? githubSourceConnectionId = null, bool fresh = true)
    {
        if (Graph.RequiresGitHubIssue(published.Graph))
        {
            if (GitHubIssueTask.FromOrigin(origin, input, published.Source) is null)
                throw ApiError.Conflict(GitHubIssueTask.RequiresWebhook);
            requestor = null;
        }
        (string NodeId, JsonObject Step)? blocked = null;
        if (published.Graph is { } graph)
        {
            if (fresh)
                await Flows.ApplyNativeDefaults(db, projectId, requestor, published, ct);
            blocked = (await DeliveryReadiness.Check(db, projectId, requestor, graph, published.Source, bindings, ct,
                origin?["explicitGithubCheckout"]?.GetValue<bool>() == true)).Blocker();
        }
        var steps = new JsonObject();
        if (blocked is { } problem)
            steps[problem.NodeId] = problem.Step;
        return (await db.One($"""
            INSERT INTO studio_runs(id,project_id,flow_id,version,actor_id,parent_run_id,source,input,bindings,origin,github_source_connection_id,
                status,pending_node,steps)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5,@p6::jsonb,@p7::jsonb,@p8::jsonb,@p9::jsonb,@p10,@p11,@p12,@p13::jsonb) RETURNING {Fields}
            """, Read, ct, Guid.NewGuid(), projectId, flowId, published.Version, requestor, parent, published.Source.ToJsonString(),
            input?.ToJsonString() ?? "{}", bindings.ToJsonString(), (origin ?? new JsonObject { ["provider"] = "manual" }).ToJsonString(),
            githubSourceConnectionId, blocked is null ? "queued" : "waiting_connection", blocked?.NodeId, steps.ToJsonString()))!;
    }

    private static async Task<List<RunSummary>> List(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct);
        var runs = await RunOverview.List(db, projectId, ct);
        await tx.CommitAsync(ct);
        return runs;
    }

    private static async Task<Run> Get(Guid projectId, Guid runId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        var run = await Find(db, projectId, runId, ct, includeTaskTitle: true);
        var version = await Version(db, projectId, run, ct);
        var capabilities = await Capabilities(db, actor, run, version, project.Role == "owner" || run.RequestedBy == actor.Id, project.Role == "owner", ct);
        run = (await Visible(db, projectId, actor, run, ct)) with
        {
            Graph = AgentProfiles.ForDisplay(version.Graph, version.Profiles),
            Operations = await ActionOperations.History(db, run.Id, ct),
            Capabilities = capabilities,
            Clarifications = await Clarifications.Views(db, run.Id, ct)
        };
        await tx.CommitAsync(ct);
        return run;
    }

    // Binding, GitHub-source and readiness handling shared by the panel's manual start and its Jira pull.
    internal static async Task<Run> StartFromPanel(NpgsqlConnection db, Guid projectId, User actor, Guid flowId, Flows.Published published,
        Dictionary<string, Guid>? connectionIds, Guid? gitHubSourceConnectionId, JsonNode? input, JsonObject? origin, CancellationToken ct)
    {
        Merge(published.Bindings, await Connections.ValidateBindings(db, projectId, actor.Id, connectionIds ?? [], ct));
        var source = published.Source.Deserialize<SourceSpec>(Api.JsonOptions);
        var repository = source?.Kind == "git" ? GitHubSource.TryRepository(source.Location) : null;
        var githubSource = gitHubSourceConnectionId;
        if (githubSource is Guid selected)
        {
            if (repository is null ||
                (await GitHubSource.Connection(db, projectId, actor.Id, selected, repository, ct, lockRows: true))?.App is null)
                throw ApiError.BadRequest("Choose a GitHub App installed for this workflow's repository.");
            origin ??= new JsonObject { ["provider"] = "manual" };
            origin["explicitGithubCheckout"] = true;
        }
        else if (repository is not null && RepositoryGrants.CheckoutId(published.Graph!, source) is null)
            githubSource = await GitHubSource.SavedConnection(db, projectId, actor.Id, published.Source, ct) ??
                await GitHubSource.MatchingApp(db, projectId, actor.Id, repository, ct);
        return await Start(db, projectId, flowId, published, actor.Id, input, published.Bindings, null, ct, origin,
            githubSourceConnectionId: githubSource);
    }

    private static async Task<IResult> Create(Guid projectId, StartRequest body, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct, owner: true);
        if (body.ExpectedVersion is <= 0)
            throw ApiError.BadRequest("Provide a positive published version.");
        var published = await Flows.Current(db, projectId, body.FlowId, ct, actor.Id, lockFlow: body.ExpectedVersion is not null);
        if (body.ExpectedVersion is int expected && expected != published.Version)
            throw ApiError.Conflict("A newer flow version is published. Reload the flow before starting a run.");
        if (Graph.RequiresGitHubIssue(published.Graph))
            throw ApiError.Conflict(GitHubIssueTask.RequiresWebhook);
        var run = await StartFromPanel(db, projectId, actor, body.FlowId, published, body.ConnectionIds, body.GitHubSourceConnectionId, body.Input, null, ct);
        var visible = await Visible(db, projectId, actor, run, ct);
        await tx.CommitAsync(ct);
        return Results.Created($"/api/projects/{projectId}/runs/{run.Id}", visible);
    }

    private static async Task<Run> Approve(Guid projectId, Guid runId, ApprovalRequest body, HttpContext ctx, Store store, CancellationToken ct)
    {
        if (body.Approved is not bool approved || body.NodeId is not { Length: > 0 and <= Graph.MaxNodeIdLength })
            throw ApiError.BadRequest("Specify the pending node ID and your approval decision.");
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var run = await RequireAction(db, projectId, runId, actor, ct);
        if (run.Status != "waiting_approval" || run.PendingNodeId is not { } nodeId || nodeId != body.NodeId)
            throw ApiError.Conflict("The pending approval has changed. Reload the run and review the current step.");
        var correction = StagingRepair.Pending(run.Steps);
        var correctionApproval = correction?.Stage is { NodeId: var stagedId, Type: "approval" } && stagedId == nodeId;
        var gate = run.Steps[nodeId]?["output"] as JsonObject;
        if (ReadText(gate?["kind"]) == Clarifications.Kind)
            throw ApiError.Conflict("This step is waiting for an answer to its question. Answer it or cancel the run.");
        var approvedSnapshot = correction?.MergeSnapshot ?? correction?.ExpectedSnapshot;
        if (correctionApproval && (correction is not { ApprovalRequested: true } ||
            ReadText(gate?["gateToken"]) is not { } token || token != body.GateToken ||
            gate?["stagingCorrectionCycle"] is not JsonValue cycle || !cycle.TryGetValue<int>(out var gateCycle) ||
            gateCycle != correction.Cycle || ReadText(gate?["snapshot"]) != approvedSnapshot))
            throw ApiError.Conflict("The pending correction approval has changed. Reload the run and review its exact snapshot.");
        var graph = await db.One("SELECT graph FROM studio_versions WHERE project_id=@p0 AND flow_id=@p1 AND version=@p2",
            row => row.Object(0), ct, projectId, run.FlowId, run.Version);
        var decision = new JsonObject
        {
            ["approved"] = approved,
            ["input"] = body.Input?.DeepClone(),
            ["actor"] = actor.Username,
            ["actorId"] = actor.Id,
            ["actedAt"] = DateTimeOffset.UtcNow
        };
        if (correctionApproval)
        {
            decision["gateToken"] = body.GateToken;
            decision["snapshot"] = approvedSnapshot;
            decision["stagingCorrectionCycle"] = correction!.Cycle;
        }
        run.Approvals[nodeId] = decision;
        var node = (graph!["nodes"] as JsonArray)!.Single(item => item!["id"]!.GetValue<string>() == nodeId)!;
        var localApproval = node["type"]!.GetValue<string>() == "approval";
        var followsRejection = localApproval && !correctionApproval && ((JsonArray)graph["edges"]!).Any(edge =>
            edge!["source"]!.GetValue<string>() == nodeId && edge["when"]?.GetValue<string>() == "false");
        var continues = approved || followsRejection;
        if (localApproval || !approved)
        {
            run.Steps[nodeId] = new JsonObject
            {
                ["status"] = continues ? "succeeded" : "rejected",
                ["output"] = decision.DeepClone(),
                ["actor"] = actor.Username,
                ["actedAt"] = decision["actedAt"]!.DeepClone()
            };
        }
        if (correction is not null && correctionApproval && !approved)
            StagingRepair.Advance(run.Steps, correction, run.Steps[nodeId]!.AsObject());
        var updated = await db.One($"""
            UPDATE studio_runs SET status=@p0,pending_node=NULL,steps=@p1::jsonb,approvals=@p2::jsonb,error=@p3,updated_at=now()
            WHERE id=@p4 RETURNING {Fields}
            """, Read, ct, continues ? "queued" : "canceled", run.Steps.ToJsonString(), run.Approvals.ToJsonString(),
            continues ? null : "The approval was declined.", runId);
        var visible = await Visible(db, projectId, actor, updated!, ct);
        await tx.CommitAsync(ct);
        return visible;
    }

    private static async Task<Run> Resume(Guid projectId, Guid runId, ResumeRequest? body, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var run = await RequireAction(db, projectId, runId, actor, ct);
        if (run.Status != "waiting_connection")
            throw ApiError.Conflict("Only a run waiting for a connection can resume here.");
        var changes = await Connections.ValidateBindings(db, projectId, actor.Id, body?.ConnectionIds ?? [], ct);
        var usable = await Connections.VisibleBindings(db, projectId, run.RequestedBy, changes, ct);
        if (usable.Count != changes.Count)
            throw ApiError.BadRequest(run.Trigger["githubIssue"] is JsonObject
                ? "GitHub issue runs require project connections." : "The run cannot use personal connections belonging to someone else.");
        Merge(run.ConnectionIds, usable);
        (string NodeId, JsonObject Step)? blocked = null;
        if (run.PendingNodeId is { } pending && DeliveryReadiness.IsPreflight(run.Steps[pending]))
        {
            var version = await Version(db, projectId, run, ct);
            blocked = (await DeliveryReadiness.Check(db, projectId, run.RequestedBy, version.Graph, run.Source, run.ConnectionIds, ct,
                run.Trigger["explicitGithubCheckout"]?.GetValue<bool>() == true)).Blocker();
            run.Steps.Remove(pending);
            if (blocked is { } problem)
                run.Steps[problem.NodeId] = problem.Step;
        }
        var updated = await db.One($"""
            UPDATE studio_runs SET status=@p0,pending_node=@p1,error=NULL,bindings=@p2::jsonb,steps=@p3::jsonb,updated_at=now()
            WHERE id=@p4 RETURNING {Fields}
            """, Read, ct, blocked is null ? "queued" : "waiting_connection", blocked?.NodeId,
            run.ConnectionIds.ToJsonString(), run.Steps.ToJsonString(), runId);
        var visible = await Visible(db, projectId, actor, updated!, ct);
        await tx.CommitAsync(ct);
        return visible;
    }

    private static async Task<IResult> Restart(Guid projectId, Guid runId, RestartRequest body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        if (body.RequestId == Guid.Empty)
            throw ApiError.BadRequest("A restart request UUID is required.");
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var previous = await RequireAction(db, projectId, runId, actor, ct, ownerOnly: true);
        if (await Subflows.IsManagedChild(db, previous.Id, ct))
            throw ApiError.Conflict("A managed subflow cannot be restarted separately. Use the existing child run or start a new workflow run.");
        var version = await Version(db, projectId, previous, ct);
        // RequireAction holds the parent row lock until a new restart is recorded.
        var existing = await FindRestart(db, previous.Id, Graph.RequiresGitHubIssue(version.Graph) ? null : body.RequestId, ct);
        if (existing is not null)
        {
            var original = await Find(db, projectId, existing.Id, ct);
            var visible = await Visible(db, projectId, actor, original, ct);
            await tx.CommitAsync(ct);
            return Results.Ok(visible);
        }
        if (previous.Status is not ("succeeded" or "failed" or "canceled" or "interrupted"))
            throw ApiError.Conflict("Finish or cancel the current run before restarting it.");
        if (await HasRestartFence(db, previous, version, ct))
            throw ApiError.Conflict("This run has recorded external operations. Use the step's retry or status check to preserve its receipts.");
        if (!await CanReuseCheckout(db, projectId, previous, actor, ct))
            throw ApiError.Conflict("Bu çalıştırmanın GitHub okuma bağlantısı kişisel veya kaldırılmış. Kendi bağlantınızla yeni bir çalıştırma başlatın.");
        settings.Approve(previous.Source.Deserialize<SourceSpec>(Api.JsonOptions));
        var published = new Flows.Published(previous.Version, previous.Source, previous.ConnectionIds, version.Graph);
        var run = await Start(db, projectId, previous.FlowId, published, previous.RequestedBy is null ? null : actor.Id, previous.Input,
            published.Bindings, previous.Id, ct, previous.Trigger,
            githubSourceConnectionId: previous.GitHubSourceConnectionId, fresh: false);
        await db.Execute("INSERT INTO studio_run_restarts(parent_run_id,request_id,run_id) VALUES(@p0,@p1,@p2)", ct, runId, body.RequestId, run.Id);
        var result = await Visible(db, projectId, actor, run, ct);
        await tx.CommitAsync(ct);
        return Results.Created($"/api/projects/{projectId}/runs/{run.Id}", result);
    }

    private static Task<RestartedRun?> FindRestart(NpgsqlConnection db, Guid runId, Guid? requestId, CancellationToken ct) =>
        db.One("""
            SELECT run_id FROM studio_run_restarts WHERE parent_run_id=@p0 AND (@p1::uuid IS NULL OR request_id=@p1)
            ORDER BY request_id LIMIT 1
            """, row => new RestartedRun(row.GetGuid(0)), ct, runId, requestId);

    private static async Task<Run> Retry(Guid projectId, Guid runId, RetryRequest body, HttpContext ctx, Store store, CancellationToken ct)
    {
        if (body.RequestId == Guid.Empty || body.NodeId is not { Length: > 0 and <= Graph.MaxNodeIdLength } nodeId)
            throw ApiError.BadRequest("Specify the step ID and a retry request UUID.");
        if (body.Mode is not (null or "continue-correction" or "continue-correction-automatic" or "retry-correction-step") ||
            (body.Mode is null ? body.HistoryLength is not null || body.ConnectionId is not null
                : body.HistoryLength is null or < 1 || body.ConnectionId == Guid.Empty))
            throw ApiError.BadRequest("Specify a valid correction retry mode, history length, and optional connection UUID.");
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var run = await RequireAction(db, projectId, runId, actor, ct);
        var existing = await db.One("SELECT node_id,mode,history_length,connection_id FROM studio_run_retries WHERE run_id=@p0 AND request_id=@p1",
            row => new RetryRequest(row.GetString(0), body.RequestId, row.OptionalString(1),
                row.IsDBNull(2) ? null : row.GetInt32(2), row.OptionalId(3)), ct, runId, body.RequestId);
        if (existing is not null)
        {
            if (existing != body)
                throw ApiError.Conflict("That retry request UUID already applies to a different request.");
            var current = await Visible(db, projectId, actor, run, ct);
            await tx.CommitAsync(ct);
            return current;
        }
        if (run.Status is not ("failed" or "interrupted" or "succeeded"))
            throw ApiError.Conflict("Retry a failed or interrupted step after the current run has stopped.");
        if (await RunVolumeCleanup.RecoveryExpired(db, run.Id, ct))
            throw ApiError.Conflict("This run's 30-day recovery window has expired. Check any recorded external operations in their provider.");
        if (await Subflows.HasCanceledAncestor(db, run.Id, ct))
            throw ApiError.Conflict("A canceled parent run prevents rechecking this child run.");

        var version = await Version(db, projectId, run, ct);
        if (body.Mode is not null)
        {
            var recovery = StagingRepair.Pending(run.Steps) is null ? CorrectionRecovery(run, version) : null;
            var automatic = body.Mode == "continue-correction-automatic";
            var continueRound = body.Mode is "continue-correction" or "continue-correction-automatic";
            if (recovery is null || recovery.Checkpoint.OwnerId != nodeId || recovery.HistoryLength != body.HistoryLength ||
                (automatic ? !recovery.CanContinueAutomatically : continueRound ? !recovery.CanContinue : !recovery.CanRetryStep))
                throw ApiError.Conflict("The correction is no longer available for this retry. Reload the run to see its current evidence.");
            ReviewRepair.CoderConnection? coderOverride = null;
            if (body.ConnectionId is { } selected)
            {
                if (!continueRound && recovery.FailedNodeId != recovery.Checkpoint.Request.CoderId)
                    throw ApiError.BadRequest("A different coder connection can only be used when the coder step will run.");
                coderOverride = (await CorrectionConnections(db, run, version, actor, recovery.Checkpoint, selected, ct)).SingleOrDefault() ??
                    throw ApiError.BadRequest("Choose a different native coder connection available for this run in this project.");
            }
            var checkpoint = ReviewRepair.Requeue(run.Steps, recovery, continueRound, automatic, coderOverride);
            return await SaveRetry(db, tx, projectId, actor, run, body, checkpoint.NodeId, ct);
        }
        if (ReviewRepair.HasOrdinaryCheckpoint(run.Steps))
            throw ApiError.Conflict("Use the recorded correction recovery action to retry this run.");

        var node = Nodes(version).SingleOrDefault(item => ReadText(item["id"]) == nodeId);
        var staging = StagingRepair.Pending(run.Steps);
        var stagingRecheck = staging?.Stage.NodeId == nodeId && run.PendingNodeId == nodeId && run.Status == "interrupted";
        if (staging is not null && !stagingRecheck || staging is null && run.Steps.Any(step =>
            step.Value?["repairKind"]?.GetValue<string>() == "staging" && step.Value?["repairState"]?.GetValue<string>() is "stopped" or "exhausted"))
            throw ApiError.Conflict("Recheck the current staging correction step using its recorded evidence.");
        var mergeRecheck = CanRecheckMerge(run, node, nodeId);
        if (run.Status == "succeeded" && !mergeRecheck)
            throw ApiError.Conflict("Only a recorded pending pull request can be checked after the run succeeds.");
        var childRecheck = node?["type"]?.GetValue<string>() == "subflow" && run.PendingNodeId == nodeId &&
            run.Steps[nodeId]?["output"]?["retryable"]?.GetValue<bool>() == true;
        var staffRetry = IsStaffRetry(run, version, node, nodeId);
        var initialStepRetry = InitialRetry(run, version, node, nodeId);
        if (stagingRecheck)
        {
            if (staging!.Stage.Type == "action")
                await ActionOperations.RecheckCorrection(db, runId, nodeId, staging.Cycle, ct);
            if (mergeRecheck)
                run.Steps[nodeId]!["output"]!["mergePolls"] = 0;
        }
        else if (mergeRecheck)
        {
            run.Steps[nodeId]!["output"]!["mergePolls"] = 0;
            run.Steps[nodeId]!["status"] = "waiting_external";
        }
        else if (node?["type"]?.GetValue<string>() == "action" && run.PendingNodeId == nodeId)
            await ActionOperations.PrepareRetry(db, run.Id, nodeId, ct);
        else if (staffRetry)
        {
            if (!await StaffAttemptsAvailable(db, runId, nodeId, ct))
                throw ApiError.Conflict("The staff step has used all retry attempts.");
        }
        else if (!childRecheck && (initialStepRetry is null || initialStepRetry.Snapshot is null &&
            !await CanReuseCheckout(db, projectId, run, actor, ct)))
            throw ApiError.Conflict("This step is unavailable for an individual retry.");

        if (staffRetry)
            run.Steps[nodeId] = new JsonObject { ["status"] = "queued", ["staffBatch"] = true };
        else if (initialStepRetry?.Snapshot is { } retained)
            run.Steps[nodeId] = new JsonObject { ["status"] = "queued", [ReviewRepair.InitialRetrySnapshotField] = retained };
        else if (!mergeRecheck && !stagingRecheck)
            run.Steps.Remove(nodeId);
        return await SaveRetry(db, tx, projectId, actor, run, body, nodeId, ct);
    }

    private static async Task<Run> SaveRetry(NpgsqlConnection db, NpgsqlTransaction tx, Guid projectId, User actor,
        Run run, RetryRequest body, string pendingNodeId, CancellationToken ct)
    {
        var updated = await db.One($"""
            UPDATE studio_runs SET status='queued',pending_node=@p0,error=NULL,steps=@p1::jsonb,action_poll_at=NULL,updated_at=now()
            WHERE id=@p2 RETURNING {Fields}
            """, Read, ct, pendingNodeId, run.Steps.ToJsonString(), run.Id);
        await db.Execute("""
            INSERT INTO studio_run_retries(run_id,request_id,node_id,mode,history_length,connection_id)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5)
            """, ct, run.Id, body.RequestId, body.NodeId, body.Mode, body.HistoryLength, body.ConnectionId);
        var visible = await Visible(db, projectId, actor, updated!, ct);
        await tx.CommitAsync(ct);
        return visible;
    }

    private static Task<List<ReviewRepair.CoderConnection>> CorrectionConnections(NpgsqlConnection db, Run run, PublishedVersion version,
        User actor, ReviewRepair.Checkpoint checkpoint, Guid? selected, CancellationToken ct)
    {
        var coderId = checkpoint.Request.CoderId;
        var coder = Nodes(version).Single(node => ReadText(node["id"]) == coderId);
        var config = coder["config"]!.DeepClone().AsObject();
        var profilePins = AgentProfiles.Prepare(config, version.Profiles[coderId] as JsonObject);
        var alias = ReadText(config["connection"]) ?? ReadText(config["agent"]);
        Guid? current = checkpoint.CoderOverride?.Id;
        if (current is null && alias is not null)
        {
            if (profilePins.TryGetValue(alias, out var pinned))
                current = pinned;
            else if (Guid.TryParse(ReadText(run.ConnectionIds[alias]), out var bound))
                current = bound;
        }
        return db.Query("""
            SELECT id,provider,owner_id FROM studio_connections
            WHERE project_id=@p0 AND (owner_id IS NULL OR owner_id=@p1::uuid)
                AND id IS DISTINCT FROM @p2::uuid AND (@p3::uuid IS NULL OR id=@p3)
                AND provider IN ('codex','claude','copilot') AND auth_mode IN ('key','device') AND endpoint IS NULL
            ORDER BY id FOR SHARE
            """, row => new ReviewRepair.CoderConnection(row.GetGuid(0), row.GetString(1), row.OptionalId(2)),
            ct, version.ProjectId, run.RequestedBy == actor.Id ? actor.Id : null, current, selected);
    }

    internal static bool IsMergeRecheck(JsonNode? step) => step?["output"] is JsonObject output &&
        HasExactMergeRequest(output) && (output.ContainsKey("mergePolls") || ReadText(output["mergeState"]) == "pending");

    internal static bool HasExactMergeRequest(JsonNode? output) => ActionOperations.IsRevision(ReadText(output?["snapshot"])) &&
        Uri.TryCreate(ReadText(output?["pullRequestUrl"]), UriKind.Absolute, out var url) && url.Scheme == Uri.UriSchemeHttps &&
        string.IsNullOrEmpty(url.UserInfo);

    private static string? ReadText(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static bool CanRecheckMerge(Run run, JsonObject? node, string nodeId) =>
        ReadText(node?["type"]) == "deliver" && ReadText(node?["config"]?["mode"]) == "merge-pr" &&
        IsMergeRecheck(run.Steps[nodeId]) && (run.PendingNodeId == nodeId || run.Status == "succeeded" &&
            ReadText(run.Steps[nodeId]?["output"]?["mergeState"]) == "pending");

    private static bool IsStaffRetry(Run run, PublishedVersion version, JsonObject? node, string nodeId)
    {
        if (ReadText(node?["type"]) != "staff" || version.Profiles[nodeId]?["profile"]?["mcpServers"] is not JsonArray { Count: 0 })
            return false;
        if (ReadText(run.Steps[nodeId]?["status"]) is "failed" or "interrupted")
            return true;
        if (run.Status != "interrupted" || run.Steps.ContainsKey(nodeId) || run.PendingNodeId is not { } pending ||
            run.Steps[pending]?["staffBatch"]?.GetValue<bool>() == true ||
            !Nodes(version).Any(item => ReadText(item["id"]) == pending && ReadText(item["type"]) == "staff") ||
            version.Profiles[pending]?["profile"]?["mcpServers"] is not JsonArray { Count: 0 })
            return false;

        // A dispatcher from before per-sibling checkpoints may have left an eligible sibling unrecorded.
        var completed = new JsonObject(run.Steps.Where(step => ReadText(step.Value?["status"]) is "succeeded" or "skipped")
            .Select(step => KeyValuePair.Create(step.Key, step.Value?.DeepClone())));
        return Graph.ReadyStaff(version.Graph, completed, nodeId) is not null;
    }

    private static InitialStepRetry? InitialRetry(Run run, PublishedVersion version, JsonObject? node, string nodeId)
    {
        if (run.Status != "failed" || ReadText(node?["type"]) is not ("coder" or "test" or "reviewer") ||
            run.Steps[nodeId] is not JsonObject step || ReadText(step["status"]) != "failed" || step["output"] is not JsonObject output ||
            output["mcpCalls"] is not (null or JsonArray { Count: 0 }) || !ReviewRepair.CanReplayRole(version.Profiles, nodeId) ||
            run.Error == ReviewRepair.EvidenceLimit)
            return null;
        var completed = new JsonObject(run.Steps.Where(step => ReadText(step.Value?["status"]) is "succeeded" or "skipped")
            .Select(step => KeyValuePair.Create(step.Key, step.Value?.DeepClone())));
        if (Graph.NextNodeId(version.Graph, completed) != nodeId || Graph.ActivePredecessors(version.Graph, completed, nodeId).Length == 0)
            return null;
        var checkoutId = Graph.LatestCompletedCheckoutId(version.Graph, completed, nodeId);
        var snapshot = ReviewRepair.Snapshot(step, ReviewRepair.InitialRetrySnapshotField) ??
            (checkoutId is null ? null : ReviewRepair.Snapshot(completed[checkoutId]?["output"] as JsonObject)) ??
            ReviewRepair.Snapshot(output);
        if (snapshot is not null)
            return new(snapshot);
        // A failed capture can be retried. A generic failure without an observed checkout cannot authorize a fresh import.
        return checkoutId is null && ReadText(output["errorCode"]) is ("source_initialization_failed" or "git_access_denied" or
            "git_unavailable" or "git_ref_not_found" or "git_fetch_failed") ? new(null) : null;
    }

    private static ReviewRepair.Recovery? CorrectionRecovery(Run run, PublishedVersion version) =>
        run.Status == "failed" && run.Error != ReviewRepair.EvidenceLimit
            ? ReviewRepair.Recover(version.Graph, run.Steps, version.Profiles) : null;

    private static async Task<bool> StaffAttemptsAvailable(NpgsqlConnection db, Guid runId, string nodeId, CancellationToken ct) =>
        (await db.One("SELECT count(*) FROM studio_run_retries WHERE run_id=@p0 AND node_id=@p1",
            row => Tuple.Create(row.GetInt64(0)), ct, runId, nodeId))!.Item1 < 2;

    private static async Task<RecoveryCapabilities> Capabilities(NpgsqlConnection db, User actor, Run run, PublishedVersion version,
        bool canAct, bool owner, CancellationToken ct)
    {
        var pausedCorrection = run.Status == "failed" && run.Steps.Any(step => ReadText(step.Value?["repairState"]) == "awaiting_confirmation");
        var unavailable = new RecoveryCapabilities(false, [], CorrectionAvailable: pausedCorrection ? false : null);
        if ((!canAct && !pausedCorrection) || run.Status is not ("succeeded" or "failed" or "interrupted" or "canceled") ||
            await Subflows.HasCanceledAncestor(db, run.Id, ct))
            return unavailable;
        var restart = owner && canAct && (!Graph.RequiresGitHubIssue(version.Graph) || GitHubIssueTask.FromRun(run) is not null &&
                await FindRestart(db, run.Id, null, ct) is null) &&
            !await Subflows.IsManagedChild(db, run.Id, ct) && !await HasRestartFence(db, run, version, ct) &&
            await CanReuseCheckout(db, version.ProjectId, run, actor, ct);
        var capabilities = unavailable with { CanRestart = restart };
        if (run.Status == "canceled" || await RunVolumeCleanup.RecoveryExpired(db, run.Id, ct))
            return capabilities;
        var staging = StagingRepair.Pending(run.Steps);
        if (staging is not null)
            return capabilities with { RetryableNodeIds = canAct && run.Status == "interrupted" && run.PendingNodeId == staging.Stage.NodeId
                ? [staging.Stage.NodeId] : [] };
        if (run.Steps.Any(step => ReadText(step.Value?["repairKind"]) == "staging" &&
            ReadText(step.Value?["repairState"]) is "stopped" or "exhausted"))
            return capabilities;
        if (ReviewRepair.HasOrdinaryCheckpoint(run.Steps))
        {
            var recovery = CorrectionRecovery(run, version);
            if (pausedCorrection)
                capabilities = capabilities with { CorrectionAvailable = recovery?.CanContinue == true };
            if (recovery is null || !canAct)
                return capabilities;
            var checkpoint = recovery.Checkpoint;
            var replacements = recovery.CanContinue || recovery.CanRetryStep && recovery.FailedNodeId == checkpoint.Request.CoderId
                ? (await CorrectionConnections(db, run, version, actor, checkpoint, null, ct)).Select(item => item.Id).ToArray() : [];
            return capabilities with { Correction = new(checkpoint.OwnerId, recovery.FailedNodeId, recovery.CanRetryStep, recovery.CanContinue,
                checkpoint.Request.Round, recovery.HistoryLength, replacements.Length > 0, replacements,
                recovery.CanContinueAutomatically, recovery.NextRound) };
        }
        if (!canAct)
            return capabilities;

        List<string> retryable = [];
        foreach (var node in Nodes(version))
        {
            var id = ReadText(node["id"])!;
            var type = ReadText(node["type"]);
            if (CanRecheckMerge(run, node, id) || run.Status is ("failed" or "interrupted") &&
                (type == "subflow" && run.PendingNodeId == id && run.Steps[id]?["output"]?["retryable"]?.GetValue<bool>() == true ||
                 type == "action" && run.PendingNodeId == id && await ActionOperations.CanRetry(db, run.Id, id, ct) ||
                 IsStaffRetry(run, version, node, id) && await StaffAttemptsAvailable(db, run.Id, id, ct) ||
                 InitialRetry(run, version, node, id) is { } initial && (initial.Snapshot is not null ||
                     await CanReuseCheckout(db, version.ProjectId, run, actor, ct))))
                retryable.Add(id);
        }
        return capabilities with { RetryableNodeIds = retryable.ToArray() };
    }

    private static async Task<PublishedVersion> Version(NpgsqlConnection db, Guid projectId, Run run, CancellationToken ct) =>
        (await db.One("SELECT graph,agent_profiles FROM studio_versions WHERE project_id=@p0 AND flow_id=@p1 AND version=@p2",
            row => new PublishedVersion(projectId, row.Object(0), row.Object(1)), ct, projectId, run.FlowId, run.Version))!;

    private static IEnumerable<JsonObject> Nodes(PublishedVersion version) => version.Graph["nodes"]!.AsArray().OfType<JsonObject>();

    private static async Task<bool> HasRestartFence(NpgsqlConnection db, Run run, PublishedVersion version, CancellationToken ct) =>
        Nodes(version).Where(node => ReadText(node["type"]) == "deliver")
            .Any(node => HasDeliveryDispatch(run.Steps[ReadText(node["id"])!])) ||
        await ActionOperations.HasAttempt(db, run.Id, ct) || await Subflows.HasChild(db, run.Id, ct);

    private static bool HasDeliveryDispatch(JsonNode? step) =>
        step?["deliveryDispatch"]?.GetValue<bool>() == true || HasPullRequestReceipt(step?["output"]) ||
        step?["repairHistory"] is JsonArray history && history.Any(entry => HasPullRequestReceipt(entry?["output"]));

    private static bool HasPullRequestReceipt(JsonNode? output) => ReadText(output?["pullRequestUrl"]) is { Length: > 0 } ||
        ReadText(output?["mergeState"]) is "merged" or "pending";

    private static async Task<bool> CanReuseCheckout(NpgsqlConnection db, Guid projectId, Run run, User actor, CancellationToken ct) =>
        run.GitHubSourceConnectionId is not { } checkoutId || run.RequestedBy == actor.Id ||
        await db.One("""
            SELECT provider FROM studio_connections WHERE project_id=@p0 AND id=@p1 AND owner_id IS NULL
                AND provider='github' AND auth_mode='key' AND endpoint IS NULL FOR SHARE
            """, row => row.GetString(0), ct, projectId, checkoutId) is not null;

    internal const string CancellationFields = """
        status='canceled',pending_node=NULL,action_poll_at=NULL,
        claim_id=CASE WHEN status='running' THEN claim_id END,claim_expires_at=CASE WHEN status='running' THEN claim_expires_at END,
        error=CASE WHEN status IN ('running','waiting_external') THEN 'The provider may still be processing the recorded operation.' END,
        step_spans=studio_interrupt_spans(step_spans),updated_at=now()
        """;

    private static async Task<Run> Cancel(Guid projectId, Guid runId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var run = await RequireAction(db, projectId, runId, actor, ct);
        if (run.Status is not ("queued" or "running" or "waiting_connection" or "waiting_approval" or "waiting_external"))
            throw ApiError.Conflict("This run has already ended.");
        var updated = await db.One($"""
            UPDATE studio_runs SET {CancellationFields} WHERE id=@p0 RETURNING {Fields}
            """, Read, ct, runId);
        await Subflows.CancelChildren(db, projectId, runId, ct);
        var visible = await Visible(db, projectId, actor, updated!, ct);
        await tx.CommitAsync(ct);
        return visible;
    }

    internal static async Task<Run> RequireAction(NpgsqlConnection db, Guid projectId, Guid runId, User actor, CancellationToken ct, bool ownerOnly = false)
    {
        var project = await Projects.Require(db, projectId, actor, ct, owner: ownerOnly);
        var run = await Find(db, projectId, runId, ct, lockRow: true);
        if (run.RequestedBy != actor.Id && project.Role != "owner")
            throw ApiError.Forbidden("Only the run requester or a project owner can perform this action.");
        return run;
    }

    private static async Task<Run> Find(NpgsqlConnection db, Guid projectId, Guid runId, CancellationToken ct, bool lockRow = false,
        bool includeTaskTitle = false) =>
        await db.One($"SELECT {Fields}{(includeTaskTitle ? "," + RunOverview.TitleField : "")} FROM studio_runs r " +
            $"WHERE project_id=@p0 AND id=@p1{(lockRow ? " FOR UPDATE" : "")}",
            row => includeTaskTitle ? Read(row) with { TaskTitle = RunOverview.DisplayText(row.OptionalString(18)) } : Read(row),
            ct, projectId, runId) ?? throw ApiError.Missing();

    internal static async Task<Run> Visible(NpgsqlConnection db, Guid projectId, User actor, Run run, CancellationToken ct)
    {
        ReviewRepair.HideCheckpoint(run.Steps, run.Status);
        var viewer = run.Trigger["githubIssue"] is JsonObject ? (Guid?)null : actor.Id;
        return run with { ConnectionIds = await Connections.VisibleBindings(db, projectId, viewer, run.ConnectionIds, ct) };
    }

    private static void Merge(JsonObject target, JsonObject incoming)
    {
        foreach (var (alias, id) in incoming)
            target[alias] = id?.DeepClone();
    }

    internal static Run Read(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetGuid(1), row.GetInt32(2), row.GetString(3),
        row.Json(4), row.Object(5), row.GetDateTime(6), row.GetDateTime(7), row.OptionalString(8), row.OptionalId(9),
        row.Object(10), row.OptionalString(11), row.OptionalId(12), row.Object(13), row.Object(14), row.Object(15),
        GitHubSourceConnectionId: row.OptionalId(16), StepSpans: row.Json(17) as JsonArray);

    internal sealed record StartRequest(Guid FlowId, JsonNode? Input, Dictionary<string, Guid>? ConnectionIds, int? ExpectedVersion,
        Guid? GitHubSourceConnectionId);
    internal sealed record ApprovalRequest(string? NodeId, bool? Approved, JsonNode? Input, string? GateToken);
    internal sealed record RestartRequest(Guid RequestId);
    internal sealed record RetryRequest(string? NodeId, Guid RequestId, string? Mode = null, int? HistoryLength = null,
        Guid? ConnectionId = null);
    internal sealed record ResumeRequest(Dictionary<string, Guid>? ConnectionIds);
    private sealed record RestartedRun(Guid Id);
    private sealed record PublishedVersion(Guid ProjectId, JsonObject Graph, JsonObject Profiles);
    private sealed record InitialStepRetry(string? Snapshot);
    internal sealed record RecoveryCapabilities(bool CanRestart, string[] RetryableNodeIds,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] CorrectionCapability? Correction = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] bool? CorrectionAvailable = null);
    internal sealed record CorrectionCapability(string OwnerId, string FailedNodeId, bool CanRetryStep, bool CanContinue,
        int Round, int HistoryLength, bool CanSwitchCoder, Guid[] ReplacementConnectionIds, bool CanContinueAutomatically, int NextRound);
    internal sealed record RunSummary(Guid Id, Guid FlowId, int Version, string Status, DateTime CreatedAt,
        DateTime UpdatedAt, string? PendingNodeId, Guid? ParentRunId, Guid? RequestedBy, JsonObject Trigger,
        string? TaskTitle, RunOverview.Outcome? Outcome);
    internal sealed record Run(Guid Id, Guid FlowId, int Version, string Status, JsonNode? Input, JsonObject Steps, DateTime CreatedAt,
        DateTime UpdatedAt, string? PendingNodeId, Guid? ParentRunId, JsonObject ConnectionIds, string? Error, Guid? RequestedBy,
        JsonObject Approvals, JsonObject Source, JsonObject Trigger, JsonObject? Graph = null,
        [property: JsonIgnore] Guid? GitHubSourceConnectionId = null,
        IReadOnlyList<ActionOperations.AttemptView>? Operations = null, RecoveryCapabilities? Capabilities = null, string? TaskTitle = null,
        IReadOnlyList<Clarifications.ClarificationView>? Clarifications = null, JsonArray? StepSpans = null);
}
