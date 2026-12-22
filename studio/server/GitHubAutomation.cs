using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal static class GitHubAutomation
{
    public static void Map(RouteGroupBuilder api)
    {
        var automation = api.MapGroup("/projects/{projectId:guid}/flows/{flowId:guid}/github-automation");
        automation.MapGet("", Get);
        automation.MapPost("", Enable).RequireRateLimiting(GitHubSource.ClientName);
    }

    public static Task<int> Lock(NpgsqlConnection db, Guid projectId, Guid flowId, CancellationToken ct) =>
        db.Execute("SELECT pg_advisory_xact_lock(hashtextextended(@p0,338442463852302717))", ct, $"{projectId}:{flowId}");

    public static Uri? Callback(Settings settings, Guid triggerId) =>
        settings.PublicWebhookOrigin is { } origin ? new Uri(origin, $"/api/hooks/{triggerId}") : null;

    public static async Task<bool> HasRegisteredTrigger(NpgsqlConnection db, Guid projectId, Guid flowId, string repository,
        CancellationToken ct) =>
        await db.One($$"""
            SELECT t.id FROM studio_triggers t WHERE t.project_id=@p0 AND t.flow_id=@p1
                AND t.github_automation_callback IS NOT NULL AND lower(t.filter->>'repository')=lower(@p2)
                AND (t.github_automation_registered OR EXISTS (SELECT 1 {{Triggers.AcceptedGitHubDelivery}}))
            """, row => new { Id = row.GetGuid(0) }, ct, projectId, flowId, repository) is not null;

    public static async Task<bool> HasOverlappingManualTrigger(NpgsqlConnection db, Guid projectId, Guid flowId, string repository,
        CancellationToken ct) =>
        (await Registrations(db, projectId, flowId, repository, includeSecret: false, ct)).Any(candidate => candidate.Callback is null);

    private static async Task<Status> Get(Guid projectId, Guid flowId, HttpContext ctx, Store store, Settings settings,
        CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        var inspection = await Inspect(db, projectId, flowId, project.Role == "owner" ? actor.Id : null, settings, ct);
        await tx.CommitAsync(ct);
        return inspection.Status;
    }

    private static async Task<Status> Enable(Guid projectId, Guid flowId, EnableRequest body, HttpContext ctx, Store store,
        Settings settings, IExternalTokenSource tokens, IHttpClientFactory clients, CancellationToken ct)
    {
        var actor = ctx.User();

        // Commit the callback and secret before GitHub can call it or leave an ambiguous create response.
        Inspection preflight;
        await using (var preflightDb = await store.Open(ct))
        await using (var tx = await preflightDb.BeginTransactionAsync(ct))
        {
            await Projects.Require(preflightDb, projectId, actor, ct, owner: true, lockSource: true);
            if (body.PublishedVersion <= 0 || body.Repository is not { } expected || !GitHubSource.IsRepositoryName(expected))
                throw ApiError.BadRequest("Yayımlanan sürümü ve o sürümün GitHub deposunu belirtin.");
            await Lock(preflightDb, projectId, flowId, ct);
            preflight = await Inspect(preflightDb, projectId, flowId, actor.Id, settings, ct, body);
            if (preflight.Status.State != "ready")
                return preflight.Status;
            if (preflight.Trigger is null)
                await Reserve(preflightDb, projectId, flowId, preflight.Status.Repository!, settings, ct);
            await tx.CommitAsync(ct);
        }

        // Token rotation needs an exclusive OAuth grant lock on its own connection.
        var repository = preflight.Status.Repository!;
        string token;
        try
        {
            token = await GitHubWebhookProvider.AcquireToken(preflight.Eligibility!, tokens, ct);
        }
        catch (ApiError error)
        {
            return ProviderFailure(repository, error);
        }

        // Recheck the requested release and keep its source steady during the bounded provider call.
        await using var db = await store.Open(ct);
        await using var registration = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct, owner: true, lockSource: true);
        await Lock(db, projectId, flowId, ct);
        var current = await Inspect(db, projectId, flowId, actor.Id, settings, ct, body, includeSecret: true);
        if (current.Status.State != "ready")
            return current.Status;
        if (!JsonNode.DeepEquals(preflight.Source, current.Source))
            return ReleaseChanged(repository);
        var managed = current.Trigger!;
        var eligibility = current.Eligibility!;
        if (!GitHubWebhookProvider.SameConnection(preflight.Eligibility!, eligibility))
            return ConnectionChanged(repository);
        try
        {
            await GitHubWebhookProvider.Ensure(eligibility, new Uri(managed.Callback!),
                settings.Decrypt(managed.Secret!, Triggers.TriggerContext(managed.Id)), current.HasProjectCheckout, token, clients, ct);
        }
        catch (ApiError error)
        {
            if (!body.Repair && await Receipt(db, [managed.Id], repository, ct) is { } accepted)
                return Received(repository, accepted, canRepair: true);
            return ProviderFailure(repository, error);
        }

        var connection = await GitHubWebhookProvider.Check(db, projectId, actor.Id, repository, current.CheckoutGrantId, ct);
        if (!GitHubWebhookProvider.SameConnection(eligibility, connection))
            return ConnectionChanged(repository);
        await db.Execute("""
            UPDATE studio_triggers SET github_automation_registered=true WHERE id=@p0
            """, ct, managed.Id);
        var receipt = await Receipt(db, [managed.Id], repository, ct);
        await registration.CommitAsync(ct);
        return receipt is null ? new Status("registered", repository, CanRepair: true) : Received(repository, receipt, canRepair: true);
    }

    private static async Task<Inspection> Inspect(NpgsqlConnection db, Guid projectId, Guid flowId, Guid? actorId, Settings settings,
        CancellationToken ct, EnableRequest? expected = null, bool includeSecret = false)
    {
        Flows.Published published;
        try
        {
            published = await Flows.Current(db, projectId, flowId, ct, includeProfiles: true, lockFlow: expected is not null);
        }
        catch (ApiError error) when (error.Status == 409)
        {
            return new(Blocked(null, "GitHub sorun bildirimi otomasyonunu kurmak için iş akışını yayımlayın.", "workflow"));
        }
        if (!Graph.RequiresGitHubIssue(published.Graph))
            return new(Blocked(null, "GitHub sorun bildirimiyle başlayan bir iş akışı yayımlayın.", "workflow"));
        var repository = GitHubIssueTask.CheckoutRepository(published.Source);
        if (repository is null)
            return new(Blocked(null, "Yayımlanacak iş akışı için bir GitHub deposu seçin.", "workflow"));
        if (expected is not null && (expected.PublishedVersion != published.Version ||
            !string.Equals(expected.Repository, repository, StringComparison.OrdinalIgnoreCase)))
            return new(ReleaseChanged(repository));

        var candidates = await Registrations(db, projectId, flowId, repository, includeSecret, ct);
        var managed = candidates.SingleOrDefault(candidate => candidate.Callback is not null);
        if (managed is not null && settings.PublicWebhookOrigin is not null &&
            Callback(settings, managed.Id)?.AbsoluteUri != managed.Callback)
            return new(Blocked(repository, "Studio’nun herkese açık adresi değişti. Tekrar denemek için webhook’un kayıtlı olduğu adresi geri yükleyin.", "publicUrl"));

        var manual = candidates.Where(candidate => candidate.Callback is null).Select(candidate => candidate.Id).ToArray();
        var repair = expected?.Repair == true;
        if (manual.Length > 0)
        {
            if (!repair && await Receipt(db, manual, repository, ct) is { } manualReceipt)
                return new(Received(repository, manualReceipt, "Sorun bildirimi mevcut bir GitHub tetikleyicisi üzerinden alındı."));
            return new(Blocked(repository, "Bu depo için bir GitHub tetikleyicisi var. Tetikleyiciler bölümünde webhook’u ve filtrelerini kontrol edin.", "triggers"));
        }
        if (settings.PublicWebhookOrigin is null)
            return new(Blocked(repository, "GitHub webhook’u kurmak için Studio’nun herkese açık HTTPS adresini STUDIO_PUBLIC_URL ile yapılandırın.", "publicUrl"));

        var receipt = managed is not null ? await Receipt(db, [managed.Id], repository, ct) : null;
        var registered = managed?.Registered == true;
        if (repair && !registered && receipt is null)
            return new(Blocked(repository, "Bu iş akışı için Studio’nun onarabileceği bir webhook kaydı bulunamadı.", "triggers"));
        if (!repair && receipt is not null)
            return new(Received(repository, receipt, canRepair: actorId is not null));
        if (!repair && registered)
            return new(new Status("registered", repository, CanRepair: actorId is not null));

        var runtime = await GitHubAutomationReadiness.Check(db, projectId, published, settings, ct);
        if (runtime.Reason is { } reason)
            return new(Blocked(repository, reason, "workflow"));
        var eligibility = await GitHubWebhookProvider.Check(db, projectId, actorId, repository, runtime.CheckoutGrantId, ct);
        if (eligibility.BlockedReason is { } connectionReason)
            return new(Blocked(repository, connectionReason, "connections"));
        return new(new Status("ready", repository), managed, eligibility, runtime.HasProjectCheckout, runtime.CheckoutGrantId,
            published.Source);
    }

    private static Task<List<Registration>> Registrations(NpgsqlConnection db, Guid projectId, Guid flowId, string repository,
        bool includeSecret, CancellationToken ct) =>
        db.Query("""
            SELECT t.id,t.github_automation_callback,t.github_automation_registered,
                CASE WHEN @p3 AND t.github_automation_callback IS NOT NULL THEN t.secret END
            FROM studio_triggers t
            LEFT JOIN studio_external_resources resource ON resource.project_id=t.project_id AND resource.id=t.task_resource_id
                AND resource.kind='task' AND resource.provider='github' AND resource.owner_id IS NULL
            WHERE t.project_id=@p0 AND t.flow_id=@p1 AND t.provider='github'
                AND coalesce(t.filter->>'event','opened')='opened'
                AND (t.filter->>'repository' IS NULL OR lower(t.filter->>'repository')=lower(@p2))
                AND (t.task_resource_id IS NULL OR lower(resource.config->>'repository')=lower(@p2))
            """, row => new Registration(row.GetGuid(0), row.OptionalString(1), row.GetBoolean(2),
                row.IsDBNull(3) ? null : row.GetFieldValue<byte[]>(3)), ct, projectId, flowId, repository, includeSecret);

    private static Task<IssueReceipt?> Receipt(NpgsqlConnection db, Guid[] triggerIds, string repository, CancellationToken ct) =>
        db.One($$"""
            SELECT max(r.created_at) OVER (), (r.origin #>> '{githubIssue,issueNumber}')::integer, r.id
            FROM studio_triggers t, LATERAL (
                SELECT r.id,r.created_at,r.origin {{Triggers.AcceptedGitHubDelivery}}
                AND lower(r.origin #>> '{githubIssue,repository}')=lower(@p1)
                AND jsonb_typeof(r.origin #> '{githubIssue,issueNumber}')='number'
            ) r
            WHERE t.id=ANY(@p0)
            ORDER BY r.created_at,r.id LIMIT 1
            """, row => new IssueReceipt(row.GetDateTime(0), row.GetInt32(1), row.GetGuid(2)), ct, triggerIds, repository);

    private static Task<int> Reserve(NpgsqlConnection db, Guid projectId, Guid flowId, string repository, Settings settings,
        CancellationToken ct)
    {
        var id = Guid.NewGuid();
        var secret = settings.Encrypt(Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32)), Triggers.TriggerContext(id));
        return db.Execute("""
            INSERT INTO studio_triggers(id,project_id,flow_id,name,provider,secret,filter,github_automation_callback)
            VALUES(@p0,@p1,@p2,'GitHub issue automation','github',@p3,jsonb_build_object('event','opened','repository',@p4::text),@p5)
            """, ct, id, projectId, flowId, secret, repository, Callback(settings, id)!.AbsoluteUri);
    }

    private static Status Blocked(string? repository, string reason, string action) => new("blocked", repository, reason, action);

    private static Status ReleaseChanged(string repository) =>
        Blocked(repository, "Yayımlanan iş akışı değişti. GitHub otomasyonunu yönetmeden önce iş akışını yenileyin.", "workflow");

    private static Status ConnectionChanged(string repository) =>
        Blocked(repository, "İşlem sırasında GitHub bağlantısı değişti. Hesabı yeniden bağlayıp tekrar deneyin.", "connections");

    private static Status ProviderFailure(string repository, ApiError error) => error.Status switch
    {
        401 or 403 => Blocked(repository, error.Message, "connections"),
        409 => Blocked(repository, error.Message, "triggers"),
        412 => Blocked(repository, error.Message, "workflow"),
        _ => new Status("ready", repository, error.Message)
    };

    private static Status Received(string repository, IssueReceipt receipt, string? reason = null, bool canRepair = false) =>
        new("received", repository, reason, LastAcceptedAt: receipt.LastAcceptedAt,
            FirstIssueNumber: receipt.FirstIssueNumber, RunId: receipt.RunId, CanRepair: canRepair);

    internal sealed record EnableRequest(int PublishedVersion, string? Repository, bool Repair = false);

    internal sealed record Status(string State,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Repository = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Reason = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Action = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] DateTime? LastAcceptedAt = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? FirstIssueNumber = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] Guid? RunId = null,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingDefault)] bool CanRepair = false);

    private sealed record Registration(Guid Id, string? Callback, bool Registered, byte[]? Secret);
    private sealed record IssueReceipt(DateTime LastAcceptedAt, int FirstIssueNumber, Guid RunId);
    private sealed record Inspection(Status Status, Registration? Trigger = null, GitHubWebhookProvider.Eligibility? Eligibility = null,
        bool HasProjectCheckout = false, Guid? CheckoutGrantId = null, JsonObject? Source = null);
}
