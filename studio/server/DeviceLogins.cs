using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using Npgsql;

namespace Studio.Server;

internal sealed class DeviceLogins(Store store, Settings settings, IHttpClientFactory clients, ILogger<DeviceLogins> log,
    IHostApplicationLifetime lifetime)
    : BackgroundService
{
    private CancellationToken Stopping => lifetime.ApplicationStopping;
    private const int ActivePerUser = 3;
    private const int ActivePerStudio = 24;
    private const int StartsPerMinute = 12;
    private const string AttemptFields = "id,project_id,owner_id,provider,name,status,expires_at <= clock_timestamp()";

    public static void Map(RouteGroupBuilder api)
    {
        var group = api.MapGroup("/projects/{projectId:guid}/device-logins").RequireRateLimiting("device-login");
        group.MapPost("", Start);
        group.MapPost("/{id:guid}/poll", Poll);
        group.MapDelete("/{id:guid}", Cancel);
    }

    private static async Task<IResult> Start(Guid projectId, StartRequest body, HttpContext ctx, DeviceLogins logins, CancellationToken ct)
    {
        if (body.Provider is not ("codex" or "copilot"))
            throw ApiError.BadRequest("Choose Codex or GitHub Copilot for device sign-in.");
        var user = ctx.User();
        var attempt = await logins.Reserve(projectId, user, body.Provider, Api.Name(body.Name), ct);
        // A submitted start must reconcile its broker result even when the HTTP client closes the form.
        var serverToken = logins.Stopping;
        var reply = ct.IsCancellationRequested ? null :
            await logins.Runner("start", attempt.ProjectId, attempt.Id, attempt.Provider, serverToken);
        if (ct.IsCancellationRequested)
        {
            await logins.QueueLateStartCleanup(attempt.Id, serverToken, expirePending: true);
            return Results.StatusCode(StatusCodes.Status204NoContent);
        }

        LoginReply updated;
        try
        {
            updated = await logins.ApplyStatus(user, attempt, reply, serverToken);
        }
        catch (ApiError error) when (error.Status == 404)
        {
            await logins.QueueLateStartCleanup(attempt.Id, serverToken);
            throw;
        }
        // The browser can also disconnect during finalization after the initial cancellation check.
        if (ct.IsCancellationRequested || updated.Status == "expired" && reply?.Status != "expired")
            await logins.QueueLateStartCleanup(attempt.Id, serverToken, expirePending: ct.IsCancellationRequested);
        if (reply?.Status == "busy" && updated.Status == "failed")
            throw new ApiError(429, "The Studio runner could not start another browser sign-in. Try again shortly.");
        return Results.Json(updated, statusCode: StatusCodes.Status201Created);
    }

    private static async Task<LoginReply> Poll(Guid projectId, Guid id, HttpContext ctx, Store store, DeviceLogins logins, CancellationToken ct)
    {
        var owner = ctx.User();
        await using var db = await store.Open(ct);
        await Projects.Require(db, projectId, owner, ct);
        var attempt = await Find(db, projectId, owner.Id, id, ct);
        if (attempt.Status != "pending")
            return await ReadReply(db, attempt, ct);
        await db.CloseAsync();
        var reply = attempt.PastDeadline ? null : await logins.Runner("status", projectId, id, attempt.Provider, ct);
        return await logins.ApplyStatus(owner, attempt, reply, ct);
    }

    private static async Task<IResult> Cancel(Guid projectId, Guid id, HttpContext ctx, Store store, DeviceLogins logins, CancellationToken ct)
    {
        var owner = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, owner, ct);
        var attempt = await Find(db, projectId, owner.Id, id, ct, lockRow: true);
        if (attempt.Status == "connected")
            throw ApiError.Conflict("This account is connected. Remove it from the project connections to disconnect.");
        await Mark(db, attempt.Id, "expired", ct);
        await tx.CommitAsync(ct);
        await db.CloseAsync();
        await logins.Forget(projectId, id, attempt.Provider, ct);
        return Results.NoContent();
    }

    private async Task<Attempt> Reserve(Guid projectId, User owner, string provider, string name, CancellationToken ct)
    {
        var id = Guid.NewGuid();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, owner, ct);
        // One brief transaction admits starts across server instances. HTTP calls run after commit.
        await db.Execute("SELECT pg_advisory_xact_lock(812115244229011011)", ct);
        var limits = await db.One("""
            SELECT
                (SELECT count(*) FROM studio_device_logins WHERE status='pending' AND expires_at > now()),
                (SELECT count(*) FROM studio_device_logins WHERE owner_id=@p0 AND status='pending' AND expires_at > now()),
                (SELECT count(*) FROM studio_device_logins WHERE owner_id=@p0 AND created_at > now()-interval '1 minute')
            """, row => new LoginCounts(row.GetInt64(0), row.GetInt64(1), row.GetInt64(2)), ct, owner.Id);
        if (limits is { } counts && (counts.All >= ActivePerStudio || counts.User >= ActivePerUser || counts.Recent >= StartsPerMinute))
            throw new ApiError(429, "Too many device sign-ins are active or were just started. Close one or try again shortly.");
        var occupied = await db.One("""
            SELECT 1 FROM studio_connections WHERE project_id=@p0 AND owner_id=@p1 AND name=@p2
            UNION ALL
            SELECT 1 FROM studio_device_logins
                WHERE project_id=@p0 AND owner_id=@p1 AND name=@p2 AND status='pending' AND expires_at > now()
            LIMIT 1
            """, _ => string.Empty, ct, projectId, owner.Id, name);
        if (occupied is not null)
            throw ApiError.Conflict("Use a different personal connection name or remove the existing connection.");
        await db.Execute("""
            INSERT INTO studio_device_logins(id,project_id,owner_id,provider,name) VALUES(@p0,@p1,@p2,@p3,@p4)
            """, ct, id, projectId, owner.Id, provider, name);
        await tx.CommitAsync(ct);
        return new Attempt(id, projectId, owner.Id, provider, name, "pending", false);
    }

    private async Task<LoginReply> ApplyStatus(User owner, Attempt previous, RunnerReply? provider, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, previous.ProjectId, owner, ct);
        var attempt = await Find(db, previous.ProjectId, owner.Id, previous.Id, ct, lockRow: true);
        LoginReply reply;
        if (attempt.Status != "pending")
            reply = await ReadReply(db, attempt, ct);
        else if (attempt.PastDeadline || provider?.Status is "expired" or "failed" or "busy")
        {
            var status = attempt.PastDeadline || provider?.Status == "expired" ? "expired" : "failed";
            await Mark(db, attempt.Id, status, ct);
            reply = new(attempt.Id, status);
        }
        else if (provider?.Status == "connected")
        {
            var encrypted = settings.Encrypt(attempt.Id.ToString("D"), Connections.ConnectionContext(attempt.ProjectId, attempt.Id));
            var connection = await db.One($"""
                INSERT INTO studio_connections(id,project_id,owner_id,name,provider,secret,auth_mode)
                VALUES(@p0,@p1,@p2,@p3,@p4,@p5,'device') ON CONFLICT DO NOTHING
                RETURNING {Connections.Fields}
                """, Connections.Read, ct, attempt.Id, attempt.ProjectId, owner.Id, attempt.Name, attempt.Provider, encrypted);
            var status = connection is null ? "failed" : "connected";
            await Mark(db, attempt.Id, status, ct);
            reply = new(attempt.Id, status, Connection: connection);
        }
        else
            reply = new(attempt.Id, "pending", provider?.VerificationUrl, provider?.UserCode);

        await tx.CommitAsync(ct);
        return reply;
    }

    private static async Task<Attempt> Find(NpgsqlConnection db, Guid projectId, Guid ownerId, Guid id, CancellationToken ct, bool lockRow = false)
        => await db.One($"""
            SELECT {AttemptFields} FROM studio_device_logins WHERE id=@p0 AND project_id=@p1 AND owner_id=@p2
            {(lockRow ? "FOR UPDATE" : "")}
            """, ReadAttempt, ct, id, projectId, ownerId) ?? throw ApiError.Missing();

    private static Attempt ReadAttempt(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetGuid(1), row.GetGuid(2),
        row.GetString(3), row.GetString(4), row.GetString(5), row.GetBoolean(6));

    private static async Task<LoginReply> ReadReply(NpgsqlConnection db, Attempt attempt, CancellationToken ct)
    {
        if (attempt.Status != "connected")
            return new(attempt.Id, attempt.Status);
        var connection = await db.One($"""
            SELECT {Connections.Fields} FROM studio_connections
            WHERE id=@p0 AND project_id=@p1 AND owner_id=@p2 AND auth_mode='device'
            """, Connections.Read, ct, attempt.Id, attempt.ProjectId, attempt.OwnerId);
        return new(attempt.Id, connection is null ? "expired" : "connected", Connection: connection);
    }

    private static Task<int> Mark(NpgsqlConnection db, Guid id, string status, CancellationToken ct)
        => db.Execute("""
            UPDATE studio_device_logins SET status=@p1,cleanup_at=CASE WHEN @p1 IN ('expired','failed') THEN now() END,
                cleanup_version=cleanup_version+1
            WHERE id=@p0
            """, ct, id, status);

    private async Task QueueLateStartCleanup(Guid id, CancellationToken ct, bool expirePending = false)
    {
        // An in-flight forget can acknowledge older state after the late start. Requeue with a new version.
        await using var db = await store.Open(ct);
        await db.Execute("""
            UPDATE studio_device_logins SET status='expired',cleanup_at=now(),cleanup_version=cleanup_version+1
            WHERE id=@p0 AND (status='expired' OR (@p1 AND status='pending'))
            """, ct, id, expirePending);
    }

    internal async Task Forget(Guid projectId, Guid id, string provider, CancellationToken ct)
    {
        CleanupVersion? current;
        await using (var db = await store.Open(ct))
            current = await db.One("""
                SELECT cleanup_version FROM studio_device_logins
                WHERE id=@p0 AND project_id=@p1 AND cleanup_at IS NOT NULL
                """, row => new CleanupVersion(row.GetInt64(0)), ct, id, projectId);
        if (current is null || await Runner("forget", projectId, id, provider, ct) is not { Status: "expired" })
            return;
        await using var responseDb = await store.Open(ct);
        await responseDb.Execute("""
            UPDATE studio_device_logins SET cleanup_at=NULL WHERE id=@p0 AND project_id=@p1 AND cleanup_version=@p2
            """, ct, id, projectId, current.Version);
    }

    private async Task<RunnerReply?> Runner(string action, Guid projectId, Guid id, string provider, CancellationToken ct)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(12));
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(settings.RunnerUrl, $"/accounts/{action}"))
        {
            Content = new StringContent(Api.Json(new { projectId, connectionId = id, provider }), Encoding.UTF8, "application/json"),
        };
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.RunnerToken);
        try
        {
            using var client = clients.CreateClient("runner");
            using var response = await client.SendAsync(request, timeout.Token);
            if (action == "start" && response.StatusCode == HttpStatusCode.Conflict)
                return new("busy");
            if (!response.IsSuccessStatusCode)
                return null;
            var reply = await response.Content.ReadFromJsonAsync<RunnerReply>(cancellationToken: timeout.Token);
            if (reply?.Status is "connected" or "expired" or "failed")
                return new(reply.Status);
            if (reply?.Status != "pending")
                return new("failed");
            if (reply.VerificationUrl is null && reply.UserCode is null)
                return new("pending");
            var expectedUrl = provider == "codex" ? "https://auth.openai.com/codex/device" : "https://github.com/login/device";
            if (reply.VerificationUrl != expectedUrl || reply.UserCode is not { Length: >= 4 and <= 24 } code ||
                code.Any(character => !char.IsAsciiLetterOrDigit(character) && character != '-'))
                return new("failed");
            return reply;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or NotSupportedException ||
                                      error is OperationCanceledException && !ct.IsCancellationRequested)
        {
            return null;
        }
    }

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        using var timer = new PeriodicTimer(TimeSpan.FromSeconds(12));
        do
        {
            try
            {
                await Cleanup(stoppingToken);
            }
            catch (NpgsqlException error)
            {
                log.LogWarning("Device sign-in cleanup will retry. Database error: {ErrorType}", error.GetType().Name);
            }
        } while (await timer.WaitForNextTickAsync(stoppingToken));
    }

    private async Task Cleanup(CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await db.Execute("""
            UPDATE studio_device_logins SET status='expired',cleanup_at=now(),cleanup_version=cleanup_version+1 WHERE status='pending' AND expires_at <= now()
            """, ct);
        var attempts = await db.Query("""
            WITH ready AS (
                SELECT id FROM studio_device_logins WHERE cleanup_at <= now() ORDER BY cleanup_at LIMIT 4 FOR UPDATE SKIP LOCKED
            )
            UPDATE studio_device_logins SET cleanup_at=now()+interval '1 minute' FROM ready
            WHERE studio_device_logins.id=ready.id
            RETURNING studio_device_logins.id,project_id,provider
            """, row => new ForgetRequest(row.GetGuid(0), row.GetGuid(1), row.GetString(2)), ct);
        await db.Execute("""
            DELETE FROM studio_device_logins WHERE status IN ('expired','failed') AND cleanup_at IS NULL
                AND created_at < now()-interval '1 day'
            """, ct);
        await db.CloseAsync();
        foreach (var attempt in attempts)
            await Forget(attempt.ProjectId, attempt.Id, attempt.Provider, ct);
    }

    internal sealed record StartRequest(string? Provider, string? Name);
    private sealed record Attempt(Guid Id, Guid ProjectId, Guid OwnerId, string Provider, string Name, string Status, bool PastDeadline);
    private sealed record LoginCounts(long All, long User, long Recent);
    private sealed record CleanupVersion(long Version);
    private sealed record ForgetRequest(Guid Id, Guid ProjectId, string Provider);
    private sealed record RunnerReply(string Status, string? VerificationUrl = null, string? UserCode = null);
    private sealed record LoginReply(Guid Id, string Status,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? VerificationUrl = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? UserCode = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] Connections.ConnectionInfo? Connection = null);
}
