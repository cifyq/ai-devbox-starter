using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

internal sealed class RunQueue(Store store, IHttpClientFactory clients)
{
    private static readonly string RunFields = string.Join(',', Runs.Fields.Split(',').Select(field => $"r.{field}"));

    public async Task<Claim?> ClaimNext(CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await db.Execute("""
            WITH expired AS (
                SELECT id,steps FROM studio_runs WHERE status='running' AND claim_expires_at<=now()
                    AND steps->pending_node->>'staffBatch'='true' FOR UPDATE SKIP LOCKED
            ), recovered AS (
                SELECT expired.id,
                    jsonb_object_agg(step.key, CASE WHEN step.value->>'staffBatch'='true' AND step.value->>'status'='dispatching'
                        THEN step.value || '{"status":"interrupted","output":{"summary":"The staff runner did not confirm its result."}}'::jsonb
                        ELSE step.value END) AS steps,
                    (array_agg(step.key ORDER BY CASE step.value->>'status'
                        WHEN 'dispatching' THEN 0 WHEN 'interrupted' THEN 0 WHEN 'failed' THEN 1 ELSE 2 END,step.key)
                        FILTER (WHERE step.value->>'staffBatch'='true' AND step.value->>'status' IN
                            ('dispatching','interrupted','failed','waiting_connection')))[1] AS stop
                FROM expired CROSS JOIN LATERAL jsonb_each(expired.steps) step GROUP BY expired.id
            )
            UPDATE studio_runs r SET steps=recovered.steps,pending_node=recovered.stop,step_spans=studio_interrupt_spans(r.step_spans),
                status=coalesce(recovered.steps->recovered.stop->>'status','queued'),
                error=CASE WHEN recovered.steps->recovered.stop->>'status' IN ('failed','interrupted')
                    THEN 'The dispatcher lost its lease. Check the recorded staff step evidence.' END,
                claim_id=NULL,claim_expires_at=NULL,updated_at=now()
            FROM recovered WHERE r.id=recovered.id
            """, ct);
        await db.Execute("""
            UPDATE studio_runs r SET
                status=CASE WHEN EXISTS (SELECT 1 FROM studio_action_operations op
                    WHERE op.run_id=r.id AND op.node_id=r.pending_node) OR
                    EXISTS (SELECT 1 FROM studio_run_subflows sub WHERE sub.parent_run_id=r.id AND sub.node_id=r.pending_node) OR
                    EXISTS (SELECT 1 FROM jsonb_each(r.steps) step WHERE step.value ? 'stagingCheckpoint') OR
                    r.steps->r.pending_node->'output'->>'mergeState'='pending' THEN 'queued' ELSE 'interrupted' END,
                claim_id=NULL,claim_expires_at=NULL,updated_at=now(),step_spans=studio_interrupt_spans(step_spans),
                error='The dispatcher lost its lease. Check the recorded step evidence.'
            WHERE status='running' AND claim_expires_at<=now() AND steps->pending_node->>'staffBatch' IS DISTINCT FROM 'true'
            """, ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var claimId = Guid.NewGuid();
        var claim = await db.One($"""
            WITH RECURSIVE candidate AS (
                SELECT id FROM studio_runs WHERE status='queued' OR (status='waiting_external' AND action_poll_at<=now())
                ORDER BY updated_at,id FOR UPDATE SKIP LOCKED LIMIT 1
            ), lineage AS (
                SELECT s.parent_run_id,r.status FROM candidate c JOIN studio_run_subflows s ON s.child_run_id=c.id
                JOIN studio_runs r ON r.id=s.parent_run_id
                UNION ALL
                SELECT s.parent_run_id,r.status FROM lineage l JOIN studio_run_subflows s ON s.child_run_id=l.parent_run_id
                JOIN studio_runs r ON r.id=s.parent_run_id
            ), abandoned AS (
                UPDATE studio_runs SET {Runs.CancellationFields}
                WHERE id=(SELECT id FROM candidate) AND EXISTS (SELECT 1 FROM lineage WHERE status='canceled')
            ), claimed AS (
                UPDATE studio_runs SET status='running',claim_id=@p0,claim_expires_at=now()+interval '30 seconds',updated_at=now()
                WHERE id=(SELECT id FROM candidate) AND NOT EXISTS (SELECT 1 FROM lineage WHERE status='canceled') RETURNING *
            )
            SELECT {RunFields},r.project_id,v.graph,v.agent_profiles
            FROM claimed r JOIN studio_versions v ON (v.project_id,v.flow_id,v.version)=(r.project_id,r.flow_id,r.version)
            """, row => new Claim(claimId, row.GetGuid(18), Runs.Read(row), row.Object(19), row.Object(20)), ct, claimId);
        await tx.CommitAsync(ct);
        return claim;
    }

    public async Task<bool> Renew(Claim claim, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await db.Execute("""
            UPDATE studio_runs SET claim_expires_at=now()+interval '30 seconds'
            WHERE id=@p0 AND claim_id=@p1 AND status IN ('running','canceled') AND claim_expires_at>now()
            """, ct, claim.Run.Id, claim.Id) == 1;
    }

    public async Task<bool> MarkNode(Claim claim, string nodeId, CancellationToken ct, string? kind = null, int? round = null)
    {
        await using var db = await store.Open(ct);
        return await db.Execute("""
            UPDATE studio_runs SET pending_node=@p0,updated_at=now(),step_spans=studio_open_span(step_spans,@p0::text,@p3::text,@p4::integer)
            WHERE id=@p1 AND claim_id=@p2 AND status='running' AND claim_expires_at>now()
            """, ct, nodeId, claim.Run.Id, claim.Id, kind, round) == 1;
    }

    /// <param name="spanStatus">The executed node's result status for its timing span. It falls back to the pending step's status.</param>
    public async Task Save(Claim claim, string status, string? nodeId, string? error, CancellationToken ct, string? spanStatus = null)
    {
        await using var db = await store.Open(ct);
        await db.Execute("""
            UPDATE studio_runs SET status=CASE WHEN status='canceled' THEN status ELSE @p0 END,
                steps=(CASE WHEN status='canceled' THEN steps || @p1::jsonb ELSE @p1::jsonb END) || coalesce((
                    SELECT jsonb_object_agg(step.key,coalesce(@p1::jsonb->step.key,step.value) || '{"deliveryDispatch":true}'::jsonb)
                    FROM jsonb_each(steps) step WHERE step.value->>'deliveryDispatch'='true'
                ),'{}'::jsonb),
                pending_node=CASE WHEN status<>'canceled' THEN @p2::text END,
                error=CASE WHEN status='canceled' THEN error ELSE @p3 END,claim_id=NULL,claim_expires_at=NULL,
                action_poll_at=CASE WHEN status<>'canceled' AND @p0='waiting_external' THEN now()+interval '3 seconds' END,updated_at=now(),
                step_spans=studio_close_spans(step_spans,NULL,coalesce(@p6::text,@p1::jsonb->(@p2::text)->>'status','unknown'))
            WHERE id=@p4 AND claim_id=@p5 AND status IN ('running','canceled') AND claim_expires_at>now()
            """, ct, status, claim.Run.Steps.ToJsonString(), nodeId, error, claim.Run.Id, claim.Id, spanStatus);
    }

    public async Task<bool> ReserveStaff(Claim claim, string[] nodes, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await db.Execute("""
            UPDATE studio_runs SET pending_node=@p0,updated_at=now(),steps=steps || (
                SELECT jsonb_object_agg(node_id,'{"status":"queued","staffBatch":true}'::jsonb) FROM unnest(@p1) AS nodes(node_id)),
                step_spans=studio_open_spans(step_spans,@p1,'staff',NULL)
            WHERE id=@p2 AND claim_id=@p3 AND status='running' AND claim_expires_at>now()
            """, ct, nodes[0], nodes, claim.Run.Id, claim.Id) == 1;
    }

    public async Task<bool> AdmitRemote(Claim claim, string nodeId, bool delivery, CancellationToken ct,
        ReviewRepair.CoderConnection? correctionCoder = null)
    {
        await using var db = await store.Open(ct);
        return await db.Execute("""
            UPDATE studio_runs SET steps=CASE
                WHEN @p0 OR steps->@p1->>'staffBatch'='true' THEN jsonb_set(steps,ARRAY[@p1],coalesce(steps->@p1,'{}') ||
                    CASE WHEN @p0 THEN '{"deliveryDispatch":true}'::jsonb ELSE '{"status":"dispatching"}'::jsonb END,true)
                ELSE steps END
            WHERE id=@p2 AND claim_id=@p3 AND status='running' AND claim_expires_at>now()
                AND (@p4::uuid IS NULL OR EXISTS (
                    SELECT 1 FROM studio_connections c WHERE c.id=@p4 AND c.project_id=studio_runs.project_id AND c.provider=@p5
                        AND c.auth_mode IN ('key','device') AND c.endpoint IS NULL AND c.owner_id IS NOT DISTINCT FROM @p6::uuid
                        AND (c.owner_id IS NULL OR c.owner_id=studio_runs.actor_id)))
            """, ct, delivery, nodeId, claim.Run.Id, claim.Id, correctionCoder?.Id, correctionCoder?.Provider, correctionCoder?.OwnerId) == 1;
    }

    /// <param name="closeSpan">Closes only this node's timing span with the result status. Checkpoint saves leave spans alone.</param>
    public async Task<bool> SaveStaffResult(Claim claim, string nodeId, JsonObject result, CancellationToken ct, bool closeSpan = false)
    {
        await using var db = await store.Open(ct);
        return await db.Execute("""
            UPDATE studio_runs SET steps=jsonb_set(steps,ARRAY[@p0],@p1::jsonb,true),updated_at=now(),
                step_spans=CASE WHEN @p4 THEN studio_close_spans(step_spans,@p0::text,coalesce(@p1::jsonb->>'status','unknown')) ELSE step_spans END
            WHERE id=@p2 AND claim_id=@p3 AND status IN ('running','canceled') AND claim_expires_at>now()
            """, ct, nodeId, result.ToJsonString(), claim.Run.Id, claim.Id, closeSpan) == 1;
    }

    public async Task Interrupt(Claim claim, string? nodeId, string error, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await db.Execute("""
            UPDATE studio_runs SET status=CASE WHEN status='canceled' OR steps->pending_node->>'staffBatch'='true' THEN status ELSE 'interrupted' END,
                pending_node=CASE WHEN status<>'canceled' THEN @p0::text END,
                error=CASE WHEN status='canceled' THEN error ELSE @p1 END,
                claim_id=NULL,claim_expires_at=CASE WHEN status='running' AND steps->pending_node->>'staffBatch'='true' THEN now() END,
                updated_at=now(),step_spans=studio_interrupt_spans(step_spans)
            WHERE id=@p2 AND status IN ('running','canceled') AND claim_id=@p3 AND claim_expires_at>now()
            """, ct, nodeId, error, claim.Run.Id, claim.Id);
    }

    public async Task<bool> IsAuthorized(Claim claim, CancellationToken ct)
    {
        if (claim.Run.RequestedBy is not { } actor)
            return true;
        await using var db = await store.Open(ct);
        return await db.One("SELECT role FROM studio_members WHERE project_id=@p0 AND user_id=@p1", row => row.GetString(0),
            ct, claim.ProjectId, actor) is not null;
    }

    public async Task<List<RunnerConnection>> Credentials(Claim claim, IEnumerable<string> aliases, Settings settings, CancellationToken ct,
        IReadOnlyDictionary<string, string>? requiredProviders)
    {
        var pinned = new Dictionary<string, Guid>(StringComparer.Ordinal);
        foreach (var alias in aliases.Distinct(StringComparer.Ordinal))
        {
            if (claim.Run.ConnectionIds[alias] is JsonValue value && value.TryGetValue<string>(out var storedId) &&
                Guid.TryParse(storedId, out var id))
                pinned.Add(alias, id);
        }
        if (pinned.Count == 0)
            return [];
        await using var db = await store.Open(ct);
        return await LoadCredentials(db, claim.ProjectId, claim.Run.RequestedBy, pinned, settings, ct, requiredProviders: requiredProviders);
    }

    public async Task<RunnerConnection?> CorrectionCredential(Claim claim, ReviewRepair.CoderConnection selection, string alias,
        Settings settings, CancellationToken ct)
    {
        if (selection.OwnerId is { } owner && owner != claim.Run.RequestedBy)
            return null;
        await using var db = await store.Open(ct);
        var connections = await LoadCredentials(db, claim.ProjectId, selection.OwnerId,
            new(StringComparer.Ordinal) { [alias] = selection.Id }, settings, ct,
            requiredProviders: new Dictionary<string, string>(StringComparer.Ordinal) { [alias] = selection.Provider });
        return connections.SingleOrDefault(connection => connection.Endpoint is null &&
            connection.Scope == (selection.OwnerId is null ? "project" : "personal"));
    }

    public async Task<RunnerConnection> GitHubSourceCredential(Claim claim, Guid connectionId, SourceSpec source, Settings settings,
        CancellationToken ct)
    {
        if (claim.Run.RequestedBy is not { } actor)
            throw ApiError.BadRequest(GitHubSource.InvalidCredential);
        var repository = GitHubSource.Repository(source.Location!);
        var credential = await FindGitHubSourceCredential(claim.ProjectId, actor, connectionId, repository, ct) ??
            throw ApiError.BadRequest(GitHubSource.InvalidCredential);
        using var client = clients.CreateClient(GitHubSource.ClientName);
        var secret = await GitHubSource.CheckoutToken(credential, claim.ProjectId, connectionId, repository, settings, client, ct);
        if (credential.App is not null)
            GitHubSource.RequireSameConnection(credential, await FindGitHubSourceCredential(claim.ProjectId, actor, connectionId, repository, ct));
        return new RunnerConnection(connectionId, "github-source", "github", credential.OwnerId is null ? "project" : "personal", null, secret, "key");
    }

    private async Task<GitHubSource.SourceCredential?> FindGitHubSourceCredential(Guid projectId, Guid actor, Guid connectionId,
        string repository, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await GitHubSource.Connection(db, projectId, actor, connectionId, repository, ct);
    }

    public static async Task<List<RunnerConnection>> LoadCredentials(NpgsqlConnection db, Guid projectId, Guid? actorId,
        Dictionary<string, Guid> pinned, Settings settings, CancellationToken ct, bool lockRows = false,
        IReadOnlyDictionary<string, string>? requiredProviders = null)
    {
        if (pinned.Count == 0)
            return [];
        var records = (await db.Query($"""
            SELECT id,provider,owner_id,endpoint,secret,auth_mode FROM studio_connections
            WHERE project_id=@p0 AND (owner_id IS NULL OR owner_id=@p1::uuid) AND id=ANY(@p2) AND auth_mode IN ('key','device')
            {(lockRows ? "FOR SHARE" : "")}
            """, row => new StoredConnection(row.GetGuid(0), row.GetString(1), row.OptionalId(2),
                row.OptionalString(3), row.GetFieldValue<byte[]>(4), row.GetString(5)), ct, projectId, actorId,
                pinned.Values.Distinct().ToArray())).ToDictionary(record => record.Id);
        var connections = new List<RunnerConnection>();
        foreach (var (alias, id) in pinned)
        {
            if (!records.TryGetValue(id, out var record) ||
                requiredProviders?.TryGetValue(alias, out var provider) == true && provider != record.Provider)
                continue;
            var secret = settings.Decrypt(record.Secret, Connections.ConnectionContext(projectId, record.Id));
            connections.Add(new RunnerConnection(record.Id, alias, record.Provider, record.Owner is null ? "project" : "personal", record.Endpoint, secret, record.AuthMode));
        }
        return connections;
    }

    public async Task<List<RunnerConnection>> ProfileCredentials(Guid projectId, Dictionary<string, Guid> pinned, Settings settings, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await LoadCredentials(db, projectId, null, pinned, settings, ct);
    }

    internal sealed record Claim(Guid Id, Guid ProjectId, Runs.Run Run, JsonObject Graph, JsonObject AgentProfiles);
    private sealed record StoredConnection(Guid Id, string Provider, Guid? Owner, string? Endpoint, byte[] Secret, string AuthMode);
    internal sealed record RunnerConnection(Guid Id, string Name, string Provider, string Scope, string? Endpoint, string Secret, string AuthMode);
}
