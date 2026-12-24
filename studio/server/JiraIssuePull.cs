using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

/// <summary>Starts a run from a Jira issue key typed in the panel. The run has the same input and origin shape as a webhook run.</summary>
internal static partial class JiraIssuePull
{
    private const string NotLinked = "Bu akış tek bir ortak Jira görev kaynağına bağlı değil.";
    private const string Republished = "Yayımlanan akış değişti. Güncel akışı yükleyip görevi yeniden başlatın.";
    private const string RequestReused = "Bu istek numarası başka bir görev veya akış için kullanılmış. Görevi yeniden getirip başlatın.";
    // Seed for this feature's advisory locks, so they cannot collide with another feature hashing the same text.
    private const long LockSeed = 4_807_162_315;

    public static void Map(RouteGroupBuilder api)
    {
        api.MapGet("/projects/{projectId:guid}/flows/{flowId:guid}/jira-issues/{key}", Preview).RequireRateLimiting(IntegrationOAuth.ClientName);
        api.MapPost("/projects/{projectId:guid}/runs/jira", Start).RequireRateLimiting(IntegrationOAuth.ClientName);
    }

    private static async Task<IResult> Preview(Guid projectId, Guid flowId, string key, HttpContext ctx, Store store, ExternalActions actions,
        CancellationToken ct)
    {
        var actor = ctx.User();
        ExternalResources.Resource resource;
        await using (var db = await store.Open(ct))
        await using (var tx = await db.BeginTransactionAsync(ct))
        {
            await Projects.Require(db, projectId, actor, ct, owner: true);
            CheckKey(key);
            resource = await Resolve(db, projectId, flowId, actor, key, ct);
            await tx.CommitAsync(ct);
        }
        var pull = await actions.FetchJiraIssue(projectId, actor.Id, resource, key, ct);
        await using var read = await store.Open(ct);
        await using var readTx = await read.BeginTransactionAsync(ct);
        await Projects.Require(read, projectId, actor, ct, owner: true);
        var active = await ActiveRuns(read, projectId, resource.Id, key, ct);
        await readTx.CommitAsync(ct);
        return Results.Ok(new
        {
            key, title = pull.Title, issueType = pull.IssueType, status = pull.Status, url = pull.Url, resourceId = resource.Id,
            projectKey = ExternalResources.Text(resource.Config, "projectKey", 250),
            activeRuns = active.Select(run => new { run.Id, run.Status, run.CreatedAt })
        });
    }

    private static async Task<IResult> Start(Guid projectId, StartRequest body, HttpContext ctx, Store store, ExternalActions actions, CancellationToken ct)
    {
        var actor = ctx.User();
        var key = body.Key ?? "";
        ExternalResources.Resource resource;
        await using (var db = await store.Open(ct))
        await using (var tx = await db.BeginTransactionAsync(ct))
        {
            await Projects.Require(db, projectId, actor, ct, owner: true);
            if (body.RequestId is not { } requestId || requestId == Guid.Empty)
                throw ApiError.BadRequest("Provide a request ID for this start.");
            if (body.ExpectedVersion is <= 0)
                throw ApiError.BadRequest("Provide a positive published version.");
            CheckKey(key);
            if (await Existing(db, projectId, requestId, ct) is { } existing)
            {
                CheckReplay(existing, body.FlowId, key);
                var view = await Runs.Visible(db, projectId, actor, existing, ct);
                await tx.CommitAsync(ct);
                return Results.Ok(view);
            }
            resource = await Resolve(db, projectId, body.FlowId, actor, key, ct, body.ExpectedVersion);
            await tx.CommitAsync(ct);
        }

        // The issue is read outside any transaction; Jira may take up to the client timeout.
        var pull = await actions.FetchJiraIssue(projectId, actor.Id, resource, key, ct);

        await using var write = await store.Open(ct);
        await using var writeTx = await write.BeginTransactionAsync(ct);
        await Projects.Require(write, projectId, actor, ct, owner: true);
        var published = await Flows.Current(write, projectId, body.FlowId, ct, actor.Id, lockFlow: true);
        if (body.ExpectedVersion is int expected && expected != published.Version)
            throw ApiError.Conflict(Republished);
        var again = await Resolve(write, projectId, body.FlowId, actor, key, ct, published: published);
        if (again.Id != resource.Id || ExternalResources.Text(again.Config, "cloudId", 40) != ExternalResources.Text(resource.Config, "cloudId", 40))
            throw ApiError.Conflict(NotLinked);
        var request = body.RequestId!.Value;
        await write.Execute($"SELECT pg_advisory_xact_lock(hashtextextended(@p0,{LockSeed}))", ct, $"{projectId}:jira-pull:{request}");
        if (await Existing(write, projectId, request, ct) is { } duplicate)
        {
            CheckReplay(duplicate, body.FlowId, key);
            var view = await Runs.Visible(write, projectId, actor, duplicate, ct);
            await writeTx.CommitAsync(ct);
            return Results.Ok(view);
        }
        await write.Execute($"SELECT pg_advisory_xact_lock(hashtextextended(@p0,{LockSeed}))", ct, $"{projectId}:jira:{resource.Id}:{key}");
        if (await ActiveRuns(write, projectId, resource.Id, key, ct) is { Count: > 0 } && body.AllowActive != true)
            throw ApiError.Conflict($"{key} için devam eden bir çalıştırma var.");
        var origin = new JsonObject
        {
            ["provider"] = "jira", ["intake"] = "pull", ["eventId"] = "pull:" + request,
            ["taskIdentity"] = new JsonObject { ["resourceId"] = resource.Id, ["taskId"] = key }
        };
        var run = await Runs.StartFromPanel(write, projectId, actor, body.FlowId, published, body.ConnectionIds, body.GitHubSourceConnectionId,
            pull.Input, origin, ct);
        var visible = await Runs.Visible(write, projectId, actor, run, ct);
        await writeTx.CommitAsync(ct);
        return Results.Created($"/api/projects/{projectId}/runs/{run.Id}", visible);
    }

    private static void CheckKey(string key)
    {
        if (!JiraKey().IsMatch(key))
            throw ApiError.BadRequest("Geçerli bir Jira görev numarası yazın (örneğin OPS-7).");
    }

    /// <summary>The published graph names the Jira resource through its write-back actions; exactly one shared resource must be named.</summary>
    private static async Task<ExternalResources.Resource> Resolve(NpgsqlConnection db, Guid projectId, Guid flowId, User actor, string key,
        CancellationToken ct, int? expectedVersion = null, Flows.Published? published = null)
    {
        published ??= await Flows.Current(db, projectId, flowId, ct, actor.Id, lockFlow: expectedVersion is not null);
        if (expectedVersion is int expected && expected != published.Version)
            throw ApiError.Conflict(Republished);
        if (Graph.RequiresGitHubIssue(published.Graph))
            throw ApiError.Conflict(GitHubIssueTask.RequiresWebhook);
        var ids = (published.Graph?["nodes"] as JsonArray)?.OfType<JsonObject>()
            .Select(node => node["config"] as JsonObject)
            .Where(config => config?["action"] is JsonValue action && action.TryGetValue<string>(out var id) && id is "task.comment" or "task.update")
            .Select(config => config!["resourceId"] is JsonValue value && value.TryGetValue<string>(out var text) && Guid.TryParse(text, out var guid) ? guid : Guid.Empty)
            .Distinct().ToArray() ?? [];
        if (ids is not [{ } resourceId] || resourceId == Guid.Empty ||
            await ExternalResources.Find(db, projectId, resourceId, null, ct) is not { Kind: "task", Provider: "jira", OwnerId: null } resource ||
            resource.Config["siteUrl"] is not JsonValue || resource.Config["cloudId"] is not JsonValue ||
            resource.Config["projectKey"] is not JsonValue project || !project.TryGetValue<string>(out var projectKey))
            throw ApiError.Conflict(NotLinked);
        if (!key.StartsWith(projectKey + "-", StringComparison.Ordinal))
            throw ApiError.BadRequest($"Bu akış yalnızca {projectKey} projesindeki görevleri alabilir.");
        return resource;
    }

    private static void CheckReplay(Runs.Run existing, Guid flowId, string key)
    {
        if (existing.FlowId != flowId || existing.Trigger["taskIdentity"]?["taskId"]?.GetValue<string>() != key)
            throw ApiError.Conflict(RequestReused);
    }

    private static Task<Runs.Run?> Existing(NpgsqlConnection db, Guid projectId, Guid requestId, CancellationToken ct) =>
        db.One($"SELECT {Runs.Fields} FROM studio_runs WHERE project_id=@p0 AND origin->>'eventId'=@p1 AND origin->>'intake'='pull' AND parent_run_id IS NULL ORDER BY created_at LIMIT 1",
            Runs.Read, ct, projectId, "pull:" + requestId);

    private static Task<List<ActiveRun>> ActiveRuns(NpgsqlConnection db, Guid projectId, Guid resourceId, string key, CancellationToken ct) =>
        db.Query("""
            SELECT id,status,created_at FROM studio_runs
            WHERE project_id=@p0 AND origin->>'provider'='jira'
              AND NOT EXISTS (SELECT 1 FROM studio_run_subflows s WHERE s.child_run_id=studio_runs.id)
              AND origin #>> '{taskIdentity,resourceId}'=@p1 AND origin #>> '{taskIdentity,taskId}'=@p2
              AND status NOT IN ('succeeded','failed','canceled')
            ORDER BY created_at DESC LIMIT 3
            """, row => new ActiveRun(row.GetGuid(0), row.GetString(1), row.GetDateTime(2)), ct, projectId, resourceId.ToString(), key);

    internal sealed record StartRequest(Guid FlowId, string? Key, Guid? RequestId, int? ExpectedVersion, Dictionary<string, Guid>? ConnectionIds,
        Guid? GitHubSourceConnectionId, bool? AllowActive);
    private sealed record ActiveRun(Guid Id, string Status, DateTime CreatedAt);

    [GeneratedRegex(@"\A[A-Z][A-Z0-9_]*-[1-9][0-9]*\z", RegexOptions.CultureInvariant)]
    private static partial Regex JiraKey();
}
