using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal static class Triggers
{
    private static readonly HashSet<string> Providers = ["github", "jira", "azure", "task", "generic"];
    private const string Fields = "id,project_id,flow_id,name,provider,filter,task_resource_id";
    internal const string AcceptedGitHubDelivery = """
        FROM studio_deliveries d JOIN studio_runs r ON r.id=d.run_id
        WHERE t.provider='github' AND d.trigger_id=t.id AND d.event_digest IS NOT NULL
            AND r.project_id=t.project_id AND r.flow_id=t.flow_id AND r.parent_run_id IS NULL
            AND r.origin->>'provider'='github' AND r.origin->>'triggerId'=t.id::text AND r.origin->>'eventId'=d.event_key
        """;

    public static void Map(RouteGroupBuilder anonymous, RouteGroupBuilder api)
    {
        anonymous.MapPost("/hooks/{triggerId:guid}", Hook);
        var hooks = api.MapGroup("/projects/{projectId:guid}/triggers");
        hooks.MapGet("", List);
        hooks.MapPost("", Create);
        hooks.MapDelete("/{triggerId:guid}", Delete);
        hooks.MapPost("/{triggerId:guid}/fire", Fire);
        GitHubAutomation.Map(api);
    }

    private static async Task<List<Trigger>> List(Guid projectId, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct);
        var origin = GitHubWebhookAddress.ForRequest(ctx.Request, settings);
        var triggers = await db.Query($"""
            SELECT {Fields},latest.accepted_at,t.github_automation_callback FROM studio_triggers t
            LEFT JOIN LATERAL (SELECT max(r.created_at) AS accepted_at {AcceptedGitHubDelivery}) latest ON true
            WHERE t.project_id=@p0 AND (t.github_automation_callback IS NULL OR t.github_automation_registered
                OR latest.accepted_at IS NOT NULL)
            ORDER BY t.name,t.id
            """, row => GitHubPresentation(Read(row), origin, AcceptedAt(row, 7), row.OptionalString(8)), ct, projectId);
        await tx.CommitAsync(ct);
        return triggers;
    }

    internal static async Task<Dictionary<Guid, GitHubIssueIntake>> PublishedIssueIntakes(NpgsqlConnection db, Guid projectId,
        CancellationToken ct, Guid? flowId = null)
    {
        var intakes = (await db.Query("""
            SELECT f.id,v.version,v.graph,p.source FROM studio_flows f JOIN studio_projects p ON p.id=f.project_id
            JOIN studio_versions v ON (v.project_id,v.flow_id,v.version)=(f.project_id,f.id,f.published_version)
            WHERE f.project_id=@p0 AND (@p1::uuid IS NULL OR f.id=@p1)
            """, row =>
        {
            var graph = row.Object(2);
            return (Id: row.GetGuid(0), Intake: Graph.RequiresGitHubIssue(graph)
                ? new GitHubIssueIntake(row.GetInt32(1), GitHubIssueTask.CheckoutRepository(WorkflowSource.Effective(graph, row.Object(3))))
                : null);
        }, ct, projectId, flowId)).Where(row => row.Intake is not null).ToDictionary(row => row.Id, row => row.Intake!);

        var targets = intakes.Where(pair => pair.Value.Repository is not null).ToArray();
        if (targets.Length == 0)
            return intakes;

        var candidates = await db.Query($$"""
            SELECT t.flow_id,t.filter->>'repository',t.task_resource_id,resource.config->>'repository',latest.accepted_at
            FROM unnest(@p1::uuid[],@p2::text[]) AS target(flow_id,repository)
            JOIN studio_triggers t ON t.project_id=@p0 AND t.flow_id=target.flow_id AND t.provider='github'
                AND coalesce(t.filter->>'event','opened')='opened'
            LEFT JOIN studio_external_resources resource ON resource.project_id=t.project_id AND resource.id=t.task_resource_id
                AND resource.kind='task' AND resource.provider='github' AND resource.owner_id IS NULL
            LEFT JOIN LATERAL (
                SELECT max(r.created_at) AS accepted_at {{AcceptedGitHubDelivery}}
                AND lower(r.origin #>> '{githubIssue,repository}')=lower(target.repository)
            ) latest ON true
            WHERE t.github_automation_callback IS NULL OR t.github_automation_registered OR latest.accepted_at IS NOT NULL
            """, row => new
        {
            Flow = row.GetGuid(0), Repository = row.OptionalString(1), Binding = row.OptionalId(2),
            BoundRepository = row.OptionalString(3), LastAcceptedAt = AcceptedAt(row, 4)
        }, ct, projectId, targets.Select(pair => pair.Key).ToArray(), targets.Select(pair => pair.Value.Repository!).ToArray());

        foreach (var candidate in candidates)
        {
            var intake = intakes[candidate.Flow];
            if (candidate.Repository is not null && !SameRepository(candidate.Repository, intake.Repository) ||
                candidate.Binding is not null && !SameRepository(candidate.BoundRepository, intake.Repository))
            {
                intakes[candidate.Flow] = intake with { RepositoryMismatch = true };
                continue;
            }
            intakes[candidate.Flow] = intake with
            {
                TriggerCount = intake.TriggerCount + 1,
                LastAcceptedAt = intake.LastAcceptedAt is null || candidate.LastAcceptedAt > intake.LastAcceptedAt
                    ? candidate.LastAcceptedAt : intake.LastAcceptedAt
            };
        }
        return intakes;
    }

    private static bool SameRepository(string? first, string? second) => string.Equals(first, second, StringComparison.OrdinalIgnoreCase);
    private static DateTime? AcceptedAt(NpgsqlDataReader row, int index) => row.IsDBNull(index) ? null : row.GetDateTime(index);
    private static Trigger GitHubPresentation(Trigger trigger, Uri? origin, DateTime? lastAcceptedAt = null, string? managedCallback = null) =>
        trigger.Provider != "github" ? trigger : trigger with
        {
            GithubWebhookUrl = managedCallback ?? (origin is null ? null : new Uri(origin, trigger.Url).AbsoluteUri),
            LastAcceptedAt = lastAcceptedAt,
            ManagedByStudio = managedCallback is not null
        };

    private static async Task<IResult> Create(Guid projectId, CreateTrigger body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        if (body.Provider is not { } provider || !Providers.Contains(provider))
            throw ApiError.BadRequest("Select a supported trigger provider.");
        if (body.Secret is not { Length: >= 16 and <= 4096 } secret || secret.Any(char.IsWhiteSpace))
            throw ApiError.BadRequest("Choose a webhook secret of 16–4096 characters without whitespace.");
        var filter = TriggerFilter.Validate(provider, body.Filter);
        var name = Api.Name(body.Name);
        var id = Guid.NewGuid();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct, owner: true, lockSource: provider == "github");
        if (provider == "github")
            await GitHubAutomation.Lock(db, projectId, body.FlowId, ct);
        var published = await Flows.Current(db, projectId, body.FlowId, ct, lockFlow: provider == "github");
        if (Graph.RequiresGitHubIssue(published.Graph))
        {
            if (provider != "github" || Text(filter["event"]) is not (null or "opened"))
                throw ApiError.BadRequest(GitHubIssueTask.RequiresWebhook);
            var repository = GitHubIssueTask.CheckoutRepository(published.Source)
                ?? throw ApiError.BadRequest("Choose a GitHub repository for this workflow's checkout before registering the webhook.");
            if (Text(filter["repository"]) is { } selected && !string.Equals(repository, selected, StringComparison.OrdinalIgnoreCase))
                throw ApiError.BadRequest("The webhook repository must match this workflow's GitHub checkout.");
            await Flows.RequireIssueRepositoryGrants(db, projectId, published.Graph!, published.Source, ct);
            if (await GitHubAutomation.HasRegisteredTrigger(db, projectId, body.FlowId, repository, ct))
                throw ApiError.Conflict("Studio bu depo için bir GitHub webhook’u kaydetti. Otomasyon durumunu yayımlanan iş akışında kontrol edin.");
            filter["repository"] = repository;
        }
        if (body.TaskResourceId is { } resourceId)
            await TaskOrigin.CheckBinding(db, projectId, provider, resourceId, ct);
        var encrypted = settings.Encrypt(secret, TriggerContext(id));
        var trigger = (await db.One($"""
            INSERT INTO studio_triggers(id,project_id,flow_id,name,provider,secret,filter,task_resource_id)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5,@p6::jsonb,@p7::uuid) RETURNING {Fields}
            """, Read, ct, id, projectId, body.FlowId, name, provider, encrypted, filter.ToJsonString(), body.TaskResourceId))!;
        await tx.CommitAsync(ct);
        return Results.Created($"/api/projects/{projectId}/triggers/{id}", GitHubPresentation(trigger, GitHubWebhookAddress.ForRequest(ctx.Request, settings)));
    }

    private static async Task<IResult> Delete(Guid projectId, Guid triggerId, HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct, owner: true);
        var current = await db.One("""
            SELECT github_automation_callback IS NOT NULL FROM studio_triggers WHERE project_id=@p0 AND id=@p1 FOR UPDATE
            """, row => new { Managed = row.GetBoolean(0) }, ct, projectId, triggerId) ?? throw ApiError.Missing();
        if (current.Managed)
            throw ApiError.Conflict("Studio’nun oluşturduğu bu webhook’u GitHub deposunda Settings → Webhooks bölümünden yönetin.");
        await db.Execute("DELETE FROM studio_triggers WHERE project_id=@p0 AND id=@p1", ct, projectId, triggerId);
        await tx.CommitAsync(ct);
        return Results.NoContent();
    }

    private static async Task<IResult> Hook(Guid triggerId, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        var request = ctx.Request;
        if (!request.IsHttps && !settings.AllowHttp)
            throw ApiError.Forbidden("Send Studio webhooks over HTTPS.");
        if (!request.HasJsonContentType())
            throw new ApiError(415, "Send a JSON webhook body.");
        await using var db = await store.Open(ct);
        var configured = await db.One($"""
            SELECT {Fields},secret,github_automation_callback,github_automation_registered FROM studio_triggers WHERE id=@p0
            """, row => new { Trigger = Read(row), Secret = row.GetFieldValue<byte[]>(7), Callback = row.OptionalString(8), Registered = row.GetBoolean(9) },
            ct, triggerId) ?? throw ApiError.Missing();
        var trigger = configured.Trigger;
        using var stream = new MemoryStream();
        await request.Body.CopyToAsync(stream, ct);
        var bytes = stream.ToArray();
        var secret = settings.Decrypt(configured.Secret, TriggerContext(triggerId));
        VerifyWebhook(trigger.Provider, request.Headers, bytes, secret);
        JsonNode? input;
        try
        {
            input = JsonNode.Parse(bytes, documentOptions: new JsonDocumentOptions { AllowDuplicateProperties = false });
        }
        catch (JsonException)
        {
            throw ApiError.BadRequest("Webhook body must contain valid JSON.");
        }
        var githubEvent = request.Headers["X-GitHub-Event"].ToString();
        var managed = configured.Callback is not null;
        if (managed && (githubEvent != "issues" || GitHubAutomation.Callback(settings, triggerId)?.AbsoluteUri != configured.Callback))
            return Results.NoContent();
        await using var tx = await db.BeginTransactionAsync(ct);
        Flows.Published? pinned = null;
        if (managed)
        {
            await db.Execute("SELECT id FROM studio_projects WHERE id=@p0 FOR SHARE", ct, trigger.ProjectId);
            pinned = await Flows.Current(db, trigger.ProjectId, trigger.FlowId, ct, lockFlow: true);
        }
        trigger = await Lock(db, trigger.ProjectId, triggerId, ct);
        var published = pinned ?? await Flows.Current(db, trigger.ProjectId, trigger.FlowId, ct);
        var issueTask = Graph.RequiresGitHubIssue(published.Graph);
        if (managed && (!issueTask || !SameRepository(Text(trigger.Filter["repository"]), GitHubIssueTask.CheckoutRepository(published.Source))) ||
            !TriggerFilter.Matches(trigger.Provider, trigger.Filter, input, githubEvent, issueTask))
            return Results.NoContent();
        var issue = issueTask && trigger.Provider == "github" ? GitHubIssueTask.FromEvent(input, published.Source) : null;
        if (issueTask && issue is null)
            return Results.NoContent();
        if (managed && !configured.Registered && issue is not null &&
            await GitHubAutomation.HasOverlappingManualTrigger(db, trigger.ProjectId, trigger.FlowId, issue.Repository, ct))
            return Results.NoContent();
        var eventId = EventId(trigger.Provider switch
        {
            "github" => request.Headers["X-GitHub-Delivery"].ToString(),
            "jira" => request.Headers["X-Atlassian-Webhook-Identifier"].ToString(),
            "azure" => Text((input as JsonObject)?["id"]),
            _ => request.Headers["X-Studio-Event-Id"].ToString()
        });
        TaskOrigin.Identity? identity = null;
        if (trigger.TaskResourceId is not null && (identity = await TaskOrigin.Verify(db, trigger, input, ct)) is null)
            return Results.NoContent();
        var digest = trigger.Provider is "github" or "jira" ? SHA256.HashData(bytes) : null;
        var delivery = await Deliver(db, trigger, published, eventId, digest, input, null, ct, identity, issue);
        await tx.CommitAsync(ct);
        return delivery switch
        {
            null => Results.NoContent(),
            { Deferred: true } => Results.Accepted(value: new { deferred = true }),
            _ => Results.Json(delivery, statusCode: delivery.Duplicate ? 200 : 202)
        };
    }

    private static async Task<IResult> Fire(Guid projectId, Guid triggerId, TaskEvent body, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct, owner: true);
        var trigger = await Lock(db, projectId, triggerId, ct);
        if (trigger.Provider != "task")
            throw ApiError.BadRequest("Choose a task trigger for a Studio task event.");
        var published = await Flows.Current(db, projectId, trigger.FlowId, ct, actor.Id);
        if (Graph.RequiresGitHubIssue(published.Graph))
            throw ApiError.Conflict(GitHubIssueTask.RequiresWebhook);
        if (!TriggerFilter.Matches(trigger.Provider, trigger.Filter, body.Input))
            return Results.NoContent();
        var delivery = await Deliver(db, trigger, published, EventId(body.EventId), null, body.Input, actor.Id, ct);
        await tx.CommitAsync(ct);
        return Results.Json(delivery, statusCode: delivery!.Duplicate ? 200 : 202);
    }

    private static async Task<Trigger> Lock(NpgsqlConnection db, Guid projectId, Guid triggerId, CancellationToken ct) =>
        await db.One($"SELECT {Fields} FROM studio_triggers WHERE project_id=@p0 AND id=@p1 FOR UPDATE", Read, ct, projectId, triggerId)
            ?? throw ApiError.Missing();

    private static async Task<Delivery?> Deliver(NpgsqlConnection db, Trigger trigger, Flows.Published published, string eventId,
        byte[]? digest, JsonNode? input, Guid? actorId, CancellationToken ct, TaskOrigin.Identity? identity = null,
        GitHubIssueTask? issue = null)
    {
        // Signed providers authenticate the body; a digest catches replay under a rewritten delivery identifier.
        var existing = await db.One("""
            SELECT run_id FROM studio_deliveries WHERE trigger_id=@p0 AND (event_key=@p1 OR event_digest=@p2::bytea) LIMIT 1
            """, row => new Delivery(row.GetGuid(0), true), ct, trigger.Id, eventId, digest);
        if (existing is not null)
            return existing;
        if (issue is not null)
        {
            // Serialize issue admission across registrations. Runs outlive deleted webhook credentials.
            var repository = issue.Repository.ToLowerInvariant();
            await db.Execute("SELECT pg_advisory_xact_lock(hashtextextended(@p0,515187879341926253))", ct,
                FormattableString.Invariant($"{trigger.ProjectId}:{trigger.FlowId}:{repository}:{issue.IssueNumber}"));
            var opened = await db.One("""
                SELECT id FROM studio_runs WHERE project_id=@p0 AND flow_id=@p1 AND parent_run_id IS NULL
                    AND origin->>'provider'='github' AND lower(origin #>> '{githubIssue,repository}')=@p2
                    AND origin #> '{githubIssue,issueNumber}'=to_jsonb(@p3::integer)
                LIMIT 1
                """, row => new Delivery(row.GetGuid(0), true), ct, trigger.ProjectId, trigger.FlowId, repository, issue.IssueNumber);
            if (opened is not null)
                return opened;
        }
        if (identity is not null)
        {
            var route = await TaskOrigin.RouteAzure(db, trigger, published, identity, input, eventId, ct);
            if (route == TaskOrigin.AzureDelivery.Suppress || await TaskOrigin.Suppressed(db, trigger, identity, input, eventId, digest, ct))
                return null;
            if (route == TaskOrigin.AzureDelivery.Defer)
                return new Delivery(Guid.Empty, false, Deferred: true);
        }
        var origin = new JsonObject { ["provider"] = trigger.Provider, ["eventId"] = eventId, ["triggerId"] = trigger.Id };
        if (identity is not null)
            origin["taskIdentity"] = new JsonObject { ["resourceId"] = identity.ResourceId, ["taskId"] = identity.TaskId };
        if (issue is not null)
            origin["githubIssue"] = issue.Identity();
        var run = await Runs.Start(db, trigger.ProjectId, trigger.FlowId, published, actorId, input, published.Bindings, null, ct, origin);
        await db.Execute("INSERT INTO studio_deliveries(trigger_id,event_key,event_digest,run_id) VALUES(@p0,@p1,@p2,@p3)",
            ct, trigger.Id, eventId, digest, run.Id);
        return new Delivery(run.Id, false);
    }

    private static void VerifyWebhook(string provider, IHeaderDictionary headers, byte[] bytes, string secret)
    {
        if (provider is "github" or "jira")
        {
            var header = provider == "github" ? "X-Hub-Signature-256" : "X-Hub-Signature";
            var signature = headers[header].ToString();
            var expected = "sha256=" + Convert.ToHexStringLower(HMACSHA256.HashData(Encoding.UTF8.GetBytes(secret), bytes));
            if (!Equal(expected, signature))
                throw ApiError.Unauthorized("Invalid webhook signature.");
            return;
        }
        var scheme = provider == "azure" ? "Basic" : "Bearer";
        var credential = provider == "azure" ? Convert.ToBase64String(Encoding.UTF8.GetBytes("studio:" + secret)) : secret;
        if (!AuthenticationHeaderValue.TryParse(headers.Authorization.ToString(), out var authorization) ||
            !string.Equals(authorization.Scheme, scheme, StringComparison.OrdinalIgnoreCase) ||
            authorization.Parameter is not { } parameter || !Equal(credential, parameter))
            throw ApiError.Unauthorized("Invalid webhook credential.");
    }

    private static string? Text(JsonNode? value) => value is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;

    private static string EventId(string? value)
    {
        if (value is not { Length: > 0 and <= 200 } || value.Any(ch => char.IsControl(ch) || char.IsWhiteSpace(ch) || ch == ','))
            throw ApiError.BadRequest("A single stable event ID is required.");
        return value;
    }

    private static bool Equal(string expected, string actual) => CryptographicOperations.FixedTimeEquals(
        SHA256.HashData(Encoding.UTF8.GetBytes(expected)), SHA256.HashData(Encoding.UTF8.GetBytes(actual)));

    internal static string TriggerContext(Guid trigger) => $"trigger:{trigger}";
    private static Trigger Read(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetGuid(1), row.GetGuid(2), row.GetString(3),
        row.GetString(4), row.Object(5), row.OptionalId(6));

    internal sealed record CreateTrigger(string? Name, Guid FlowId, string? Provider, string? Secret, JsonObject? Filter, Guid? TaskResourceId);
    internal sealed record TaskEvent(string? EventId, JsonNode? Input);
    internal sealed record Delivery(Guid RunId, bool Duplicate,
        [property: System.Text.Json.Serialization.JsonIgnore] bool Deferred = false);
    internal sealed record Trigger(Guid Id, Guid ProjectId, Guid FlowId, string Name, string Provider, JsonObject Filter, Guid? TaskResourceId)
    {
        public string Url => $"/api/hooks/{Id}";
        [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] public string? GithubWebhookUrl { get; init; }
        [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] public DateTime? LastAcceptedAt { get; init; }
        [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingDefault)] public bool ManagedByStudio { get; init; }
    }

    internal sealed record GitHubIssueIntake(int Version,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Repository,
        int TriggerCount = 0, bool RepositoryMismatch = false,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] DateTime? LastAcceptedAt = null);
}
