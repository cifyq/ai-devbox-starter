using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal static class Flows
{
    private const string Fields = "id,name,draft,bindings,revision,published_version,updated_at,git_default_sources";

    // Compare persisted inputs before graphs are decorated or runtime defaults are resolved.
    private const string DraftChangeColumns = """
        v.revision<>f.revision,
        (v.graph IS DISTINCT FROM f.draft OR v.bindings IS DISTINCT FROM f.bindings
            OR coalesce(v.git_default_sources,'{}'::jsonb) IS DISTINCT FROM coalesce(f.git_default_sources,'{}'::jsonb)),
        (coalesce(saved.bindings,'{}'::jsonb) IS DISTINCT FROM coalesce(released.bindings,'{}'::jsonb)
            OR coalesce(saved.git_default_sources,'{}'::jsonb) IS DISTINCT FROM coalesce(released.git_default_sources,'{}'::jsonb))
        """;

    private const string DraftChangeFrom = """
        FROM studio_flows f
        LEFT JOIN studio_versions v ON (v.project_id,v.flow_id,v.version)=(f.project_id,f.id,f.published_version)
        LEFT JOIN studio_flow_personal_defaults saved ON (saved.project_id,saved.flow_id,saved.user_id)=(f.project_id,f.id,@p1)
        LEFT JOIN studio_version_personal_defaults released ON (released.project_id,released.flow_id,released.version,released.user_id)=
            (v.project_id,v.flow_id,v.version,@p1)
        """;

    public static void Map(RouteGroupBuilder api)
    {
        var flows = api.MapGroup("/projects/{projectId:guid}/flows");
        flows.MapGet("", List);
        flows.MapPost("", Create);
        flows.MapPost("/generate", FlowGeneration.Create).RequireRateLimiting("flow-generation");
        flows.MapGet("/{flowId:guid}", Get);
        flows.MapGet("/{flowId:guid}/published", GetPublished);
        flows.MapPut("/{flowId:guid}/draft", Update);
        flows.MapPost("/{flowId:guid}/publish", Publish);
    }

    public static async Task<Published> Current(NpgsqlConnection db, Guid projectId, Guid flowId, CancellationToken ct,
        Guid? actorId = null, bool includeProfiles = false, bool lockFlow = false)
    {
        // A pinned manual launch holds the release steady through run creation. Read the joined snapshot after acquiring the lock.
        if (lockFlow && await db.One("SELECT id FROM studio_flows WHERE project_id=@p0 AND id=@p1 FOR SHARE",
                row => new { Id = row.GetGuid(0) }, ct, projectId, flowId) is null)
            throw ApiError.Missing();

        // A run captures the published version, source, and applicable default bindings in one read.
        return await db.One("""
            SELECT f.published_version,p.source,v.bindings,
                v.graph, CASE WHEN @p3 THEN v.agent_profiles END,d.bindings,v.git_default_sources,d.git_default_sources
            FROM studio_flows f JOIN studio_projects p ON p.id=f.project_id
            LEFT JOIN studio_versions v ON v.project_id=f.project_id AND v.flow_id=f.id AND v.version=f.published_version
            LEFT JOIN studio_version_personal_defaults d ON (d.project_id,d.flow_id,d.version)=(v.project_id,v.flow_id,v.version)
                AND d.user_id=@p2::uuid
            WHERE f.project_id=@p0 AND f.id=@p1
            """, row =>
            {
                var source = row.Object(1);
                if (row.IsDBNull(0))
                    return new Published(0, source, new JsonObject());
                var graph = row.Object(3);
                source = WorkflowSource.Effective(graph, source);
                var bindings = PublishedBindings(graph, source, row.Object(2), OptionalObject(row, 6),
                    OptionalObject(row, 5), OptionalObject(row, 7));
                return new Published(row.GetInt32(0), source, bindings, graph,
                    row.IsDBNull(4) ? null : row.Object(4));
            }, ct, projectId, flowId, actorId, includeProfiles) switch
        {
            null => throw ApiError.Missing(),
            { Version: 0 } => throw ApiError.Conflict("Publish this flow before running it."),
            var version => version
        };
    }

    private static async Task<List<Flow>> List(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        var flows = await db.Query($"""
            SELECT f.id,f.name,f.draft,f.bindings,f.revision,f.published_version,f.updated_at,f.git_default_sources,{DraftChangeColumns}
            {DraftChangeFrom}
            WHERE f.project_id=@p0 ORDER BY f.updated_at DESC,f.id
            """, row =>
        {
            var flow = Read(row);
            return flow with { DraftDiffersFromPublished = DraftChanged(row, 8, flow.Graph) };
        }, ct, projectId, actor.Id);
        var intakes = await Triggers.PublishedIssueIntakes(db, projectId, ct);
        for (var i = 0; i < flows.Count; i++)
        {
            var flow = await Visible(db, project, actor, flows[i], ct);
            var intake = intakes.GetValueOrDefault(flow.Id);
            flows[i] = flow with { GithubIssueIntake = intake?.Version == flow.PublishedVersion ? intake : null };
        }
        await tx.CommitAsync(ct);
        return flows;
    }

    private static async Task<Flow> Get(Guid projectId, Guid flowId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        var flow = await EditorView(db, project, actor, await Find(db, projectId, flowId, ct, stableRead: true), ct);
        await tx.CommitAsync(ct);
        return flow;
    }

    private static async Task<PublishedView> GetPublished(Guid projectId, Guid flowId, string? scope, HttpContext ctx, Store store,
        CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct);
        if (scope is not (null or "project" or "personal"))
            throw ApiError.BadRequest("Choose project or personal scope.");
        Guid? actorId = scope == "project" ? null : actor.Id;
        var published = await Current(db, projectId, flowId, ct, actorId, includeProfiles: true);
        if (Graph.RequiresGitHubIssue(published.Graph))
            actorId = null;
        await ApplyNativeDefaults(db, projectId, actorId, published, ct);
        var bindings = await Connections.VisibleBindings(db, projectId, actorId, published.Bindings, ct);
        var readiness = await DeliveryReadiness.Check(db, projectId, actorId, published.Graph!, published.Source,
            published.Bindings, ct);
        await tx.CommitAsync(ct);
        return new PublishedView(published.Version, AgentProfiles.ForDisplay(published.Graph!, published.AgentProfiles!), bindings,
            published.Source, readiness.Connections, readiness.Writers, readiness.Grants.Length > 0 ? readiness.Grants : null);
    }

    private static async Task<IResult> Create(Guid projectId, DraftRequest body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        var actor = ctx.User();
        var name = Api.Name(body.Name);
        var graph = DraftGraph(body.Graph);
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        await RepositoryGrants.ResolveGraph(db, graph, project, actor.Id, settings, ct);
        WorkflowSource.ApproveChange(graph, null, project, actor, settings);
        var flow = await SaveNew(db, project, actor, name, graph, body.ConnectionIds ?? [], ct,
            useSourceDefault: body.UseSourceDefault ?? true);
        await tx.CommitAsync(ct);
        return Created(projectId, flow);
    }

    internal static async Task<Flow> SaveNew(NpgsqlConnection db, Projects.Project project, User actor, string name,
        JsonObject graph, Dictionary<string, Guid> connectionIds, CancellationToken ct, bool personalOnly = false, bool useSourceDefault = true)
    {
        var id = Guid.NewGuid();
        var bindings = await Connections.SplitDefaults(db, project.Id, actor.Id, connectionIds, ct);
        if (personalOnly)
        {
            foreach (var (alias, value) in bindings.Project)
                bindings.Personal[alias] = value?.DeepClone();
            bindings.Project.Clear();
        }
        var shared = UpdateSharedDefaults(project.Role, new JsonObject(), bindings);
        var origins = await ConnectionDefaults.Apply(db, project, actor, graph, connectionIds,
            new Connections.BindingDefaults(shared, bindings.Personal), ct, useSourceDefault);
        var flow = await db.One($"""
            INSERT INTO studio_flows(id,project_id,name,draft,bindings,git_default_sources) VALUES(@p0,@p1,@p2,@p3::jsonb,@p4::jsonb,@p5::jsonb)
            RETURNING {Fields}
            """, Read, ct, id, project.Id, name, graph.ToJsonString(), shared.ToJsonString(), origins.Project.ToJsonString());
        await SavePersonalDefaults(db, project.Id, id, actor.Id, bindings.Personal, origins.Personal, ct);
        return await Visible(db, project, actor, flow!, ct);
    }

    internal static IResult Created(Guid projectId, Flow flow) => Results.Created($"/api/projects/{projectId}/flows/{flow.Id}", flow);

    private static async Task<Flow> Update(Guid projectId, Guid flowId, DraftRequest body, HttpContext ctx, Store store,
        Settings settings, CancellationToken ct)
    {
        var actor = ctx.User();
        var graph = DraftGraph(body.Graph);
        var name = body.Name is null ? null : Api.Name(body.Name);
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        var current = await Find(db, projectId, flowId, ct, lockRow: true);
        if (current.Revision != body.Revision)
            throw ApiError.Conflict("The draft has changed. Reload the flow before saving.");
        await RepositoryGrants.ResolveGraph(db, graph, project, actor.Id, settings, ct);
        WorkflowSource.ApproveChange(graph, current.Graph, project, actor, settings);
        var shared = current.ConnectionIds;
        var origins = current.GitDefaultSources;
        var confirmations = body.ConfirmedConnectionAliases ?? [];
        if (confirmations.Length > 64 || confirmations.Any(alias => alias is null || body.ConnectionIds?.ContainsKey(alias) != true))
            throw ApiError.BadRequest("Confirm only aliases selected in this draft update.");
        if (body.ConnectionIds is { } ids)
        {
            var bindings = await Connections.SplitDefaults(db, projectId, actor.Id, ids, ct);
            var saved = await PersonalDefaults(db, projectId, flowId, actor.Id, ct);
            PreservePersonalProjectDefaults(bindings, saved?.Bindings);
            shared = UpdateSharedDefaults(project.Role, current.ConnectionIds, bindings);
            var source = WorkflowSource.Effective(graph, project.Source);
            if (!ReferenceEquals(shared, current.ConnectionIds))
                ConnectionDefaults.KeepUnavailable(graph, source, current.ConnectionIds, origins, shared, ids);
            if (saved is not null)
                ConnectionDefaults.KeepUnavailable(graph, source, saved.Bindings, saved.GitDefaultSources, bindings.Personal, ids);
            origins = ConnectionDefaults.PreserveOrigins(current.ConnectionIds, origins, shared);
            var personalOrigins = ConnectionDefaults.PreserveOrigins(saved?.Bindings ?? new JsonObject(),
                saved?.GitDefaultSources, bindings.Personal);
            foreach (var alias in confirmations)
            {
                if (bindings.Personal.ContainsKey(alias))
                    personalOrigins.Remove(alias);
                else if (project.Role == "owner")
                    origins.Remove(alias);
                else
                    throw ApiError.Forbidden("A project owner must confirm shared flow connections.");
            }
            await SavePersonalDefaults(db, projectId, flowId, actor.Id, bindings.Personal, personalOrigins, ct);
        }
        else if (origins is null)
            origins = ConnectionDefaults.PreserveOrigins(shared, null, shared);
        if (WorkflowSource.HasRepositoryOverride(current.Graph) && !WorkflowSource.HasRepositoryOverride(graph))
        {
            var saved = await PersonalDefaults(db, projectId, flowId, actor.Id, ct);
            var personal = saved?.Bindings ?? new JsonObject();
            var personalOrigins = saved?.GitDefaultSources ?? ConnectionDefaults.PreserveOrigins(personal, null, personal);
            var existing = PublishedBindings(graph, project.Source, shared.DeepClone().AsObject(), origins,
                personal.DeepClone().AsObject(), personalOrigins).ToDictionary(pair => pair.Key, pair => Guid.Parse(pair.Value!.GetValue<string>()));
            var inherited = await ConnectionDefaults.Apply(db, project, actor, graph, existing,
                new Connections.BindingDefaults(shared, personal), ct, useSourceDefault: true);
            foreach (var (alias, source) in inherited.Project)
                origins[alias] = source?.DeepClone();
            foreach (var (alias, source) in inherited.Personal)
                personalOrigins[alias] = source?.DeepClone();
            await SavePersonalDefaults(db, projectId, flowId, actor.Id, personal, personalOrigins, ct);
        }
        var flow = (await db.One($"""
            UPDATE studio_flows SET name=coalesce(@p0::text,name),draft=@p1::jsonb,bindings=@p2::jsonb,git_default_sources=@p3::jsonb,
                revision=revision+1,updated_at=now() WHERE project_id=@p4 AND id=@p5 RETURNING {Fields}
            """, Read, ct, name, graph.ToJsonString(), shared.ToJsonString(), origins.ToJsonString(), projectId, flowId))!;
        var visible = await EditorView(db, project, actor, flow, ct);
        await tx.CommitAsync(ct);
        return visible;
    }

    private static async Task<Flow> Publish(Guid projectId, Guid flowId, PublishRequest body, HttpContext ctx, Store store,
        Settings settings, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, owner: true);
        var flow = await db.One($"SELECT {Fields} FROM studio_flows WHERE project_id=@p0 AND id=@p1 FOR UPDATE",
            Read, ct, projectId, flowId) ?? throw ApiError.Missing();
        if (flow.Revision != body.Revision)
            throw ApiError.Conflict("The draft has changed. Reload the flow before publishing.");
        var existing = await db.One("SELECT version FROM studio_versions WHERE project_id=@p0 AND flow_id=@p1 AND revision=@p2",
            row => new { Version = row.GetInt32(0) }, ct, projectId, flowId, flow.Revision);
        if (existing is null)
        {
            var publishedGraph = flow.PublishedVersion is { } versionNumber
                ? await db.One("SELECT graph FROM studio_versions WHERE project_id=@p0 AND flow_id=@p1 AND version=@p2",
                    row => row.Object(0), ct, projectId, flowId, versionNumber)
                : null;
            await RepositoryGrants.ResolveGraph(db, flow.Graph, project, actor.Id, settings, ct);
            WorkflowSource.ApproveChange(flow.Graph, publishedGraph, project, actor, settings);
            try
            {
                Graph.Validate(flow.Graph);
            }
            catch (ArgumentException error)
            {
                throw ApiError.BadRequest(error.Message);
            }
            if (Graph.RequiresGitHubIssue(flow.Graph))
            {
                var source = WorkflowSource.Effective(flow.Graph, project.Source);
                await RequireIssueRepositoryGrants(db, projectId, flow.Graph, source, ct);
            }
            await Subflows.ValidateReferences(db, projectId, flow.Id, flow.Graph, ct);
            var profiles = await AgentProfiles.Snapshot(db, projectId, flow.Graph, settings, ct);
            var version = flow.PublishedVersion.GetValueOrDefault() + 1;
            await db.Execute("""
                INSERT INTO studio_versions(project_id,flow_id,version,revision,graph,bindings,published_by,agent_profiles,git_default_sources)
                VALUES(@p0,@p1,@p2,@p3,@p4::jsonb,@p5::jsonb,@p6,@p7::jsonb,@p8::jsonb)
                """, ct, projectId, flowId, version, flow.Revision, flow.Graph.ToJsonString(), flow.ConnectionIds.ToJsonString(),
                actor.Id, profiles.ToJsonString(), flow.GitDefaultSources?.ToJsonString());
            await db.Execute("""
                INSERT INTO studio_version_personal_defaults(project_id,flow_id,version,user_id,bindings,git_default_sources)
                SELECT project_id,flow_id,@p2,user_id,bindings,git_default_sources FROM studio_flow_personal_defaults
                WHERE project_id=@p0 AND flow_id=@p1
                """, ct, projectId, flowId, version);
            flow = (await db.One($"""
                UPDATE studio_flows SET published_version=@p0,updated_at=now() WHERE project_id=@p1 AND id=@p2 RETURNING {Fields}
                """, Read, ct, version, projectId, flowId))!;
        }
        var visible = await EditorView(db, project, actor, flow, ct);
        await tx.CommitAsync(ct);
        return visible;
    }

    internal static JsonObject DraftGraph(JsonObject? graph)
    {
        if (graph?["nodes"] is not JsonArray nodes || graph["edges"] is not JsonArray)
            throw ApiError.BadRequest("Supply a graph with nodes and edges arrays.");
        // PostgreSQL cannot store a null character in a JSON string, even in an unpublished draft.
        if (nodes.OfType<JsonObject>().Any(node => node["id"] is JsonValue value &&
            value.TryGetValue<string>(out var id) && id.Contains('\0')))
            throw ApiError.BadRequest("Node identifiers cannot contain a null character.");
        AgentProfiles.ValidateDraft(nodes);
        return graph;
    }

    private static async Task<Flow> Find(NpgsqlConnection db, Guid projectId, Guid flowId, CancellationToken ct, bool lockRow = false,
        bool stableRead = false) =>
        await db.One($"SELECT {Fields} FROM studio_flows WHERE project_id=@p0 AND id=@p1{(lockRow ? " FOR UPDATE" : stableRead ? " FOR SHARE" : "")}",
            Read, ct, projectId, flowId) ?? throw ApiError.Missing();

    private static JsonObject UpdateSharedDefaults(string role, JsonObject existing, Connections.BindingDefaults defaults)
    {
        if (role != "owner")
        {
            if (defaults.Project.Any(pair => !JsonNode.DeepEquals(existing[pair.Key], pair.Value)))
                throw ApiError.Forbidden("A project owner must set shared flow defaults. You can set personal defaults or choose a connection when you start a run.");
            return existing;
        }
        // A personal choice can shadow a shared default for this editor without removing it for other members.
        foreach (var alias in defaults.Personal.Select(pair => pair.Key))
        {
            if (existing.TryGetPropertyValue(alias, out var value))
                defaults.Project[alias] = value?.DeepClone();
        }
        return defaults.Project;
    }

    private static Task<SavedBindings?> PersonalDefaults(NpgsqlConnection db, Guid projectId, Guid flowId, Guid userId, CancellationToken ct) =>
        db.One("SELECT bindings,git_default_sources FROM studio_flow_personal_defaults WHERE project_id=@p0 AND flow_id=@p1 AND user_id=@p2",
            row => new SavedBindings(row.Object(0), OptionalObject(row, 1)), ct, projectId, flowId, userId);

    private static void PreservePersonalProjectDefaults(Connections.BindingDefaults bindings, JsonObject? saved)
    {
        if (saved is null)
            return;
        foreach (var (alias, value) in bindings.Project.ToArray())
        {
            if (!JsonNode.DeepEquals(saved[alias], value))
                continue;
            bindings.Project.Remove(alias);
            bindings.Personal[alias] = value;
        }
    }

    private static async Task SavePersonalDefaults(NpgsqlConnection db, Guid projectId, Guid flowId, Guid userId,
        JsonObject bindings, JsonObject origins, CancellationToken ct)
    {
        if (bindings.Count == 0)
        {
            await db.Execute("DELETE FROM studio_flow_personal_defaults WHERE project_id=@p0 AND flow_id=@p1 AND user_id=@p2",
                ct, projectId, flowId, userId);
            return;
        }
        await db.Execute("""
            INSERT INTO studio_flow_personal_defaults(project_id,flow_id,user_id,bindings,git_default_sources) VALUES(@p0,@p1,@p2,@p3::jsonb,@p4::jsonb)
            ON CONFLICT(project_id,flow_id,user_id) DO UPDATE SET bindings=excluded.bindings,git_default_sources=excluded.git_default_sources
            """, ct, projectId, flowId, userId, bindings.ToJsonString(), origins.ToJsonString());
    }

    private static async Task<Flow> EditorView(NpgsqlConnection db, Projects.Project project, User user, Flow flow, CancellationToken ct)
    {
        var visible = await Visible(db, project, user, flow, ct);
        if (flow.PublishedVersion is null)
            return visible;

        var changed = await db.One($"""
            SELECT {DraftChangeColumns}
            {DraftChangeFrom}
            WHERE f.project_id=@p0 AND f.id=@p2
            """, row => new { Value = DraftChanged(row, 0, flow.Graph) }, ct, project.Id, user.Id, flow.Id);
        var intakes = await Triggers.PublishedIssueIntakes(db, project.Id, ct, flow.Id);
        return visible with { DraftDiffersFromPublished = changed?.Value, GithubIssueIntake = intakes.GetValueOrDefault(flow.Id) };
    }

    private static bool? DraftChanged(NpgsqlDataReader row, int offset, JsonObject graph) =>
        row.IsDBNull(offset) ? null : row.GetBoolean(offset) &&
            (row.GetBoolean(offset + 1) || !Graph.RequiresGitHubIssue(graph) && row.GetBoolean(offset + 2));

    private static async Task<Flow> Visible(NpgsqlConnection db, Projects.Project project, User user, Flow flow, CancellationToken ct)
    {
        var personal = await PersonalDefaults(db, project.Id, flow.Id, user.Id, ct);
        var source = WorkflowSource.Effective(flow.Graph, project.Source);
        var boundAliases = PublishedBindings(flow.Graph, source, flow.ConnectionIds.DeepClone().AsObject(), flow.GitDefaultSources,
            personal?.Bindings, personal?.GitDefaultSources);
        var actor = Graph.RequiresGitHubIssue(flow.Graph) ? (Guid?)null : user.Id;
        var bindings = await Connections.VisibleBindings(db, project.Id, actor, boundAliases, ct);
        var suggestions = await ConnectionDefaults.ResolveNative(db, project.Id, actor, flow.Graph, boundAliases, ct);
        return flow with { ConnectionIds = bindings, SuggestedConnectionIds = suggestions };
    }

    internal static JsonObject PublishedBindings(JsonObject graph, JsonObject source, JsonObject shared, JsonObject? sharedOrigins,
        JsonObject? personal, JsonObject? personalOrigins)
    {
        var bindings = ConnectionDefaults.ForRepository(graph, source, shared, sharedOrigins);
        if (personal is not null && !Graph.RequiresGitHubIssue(graph))
            foreach (var (alias, id) in ConnectionDefaults.ForRepository(graph, source, personal, personalOrigins))
                bindings[alias] = id?.DeepClone();
        return bindings;
    }

    internal static JsonObject? OptionalObject(NpgsqlDataReader row, int index) => row.IsDBNull(index) ? null : row.Object(index);

    internal static async Task ApplyNativeDefaults(NpgsqlConnection db, Guid projectId, Guid? actorId, Published published,
        CancellationToken ct)
    {
        if (published.Graph is not { } graph)
            return;
        var inferred = await ConnectionDefaults.ResolveNative(db, projectId, actorId, graph, published.Bindings, ct);
        foreach (var (alias, id) in inferred)
            published.Bindings[alias] = id?.DeepClone();
    }

    internal static async Task RequireIssueRepositoryGrants(NpgsqlConnection db, Guid projectId, JsonObject graph, JsonObject source,
        CancellationToken ct)
    {
        var checkout = source.Deserialize<SourceSpec>(Api.JsonOptions)!;
        if (RepositoryGrants.CheckoutId(graph, checkout) is { } read &&
            !(await RepositoryGrants.LocalCoverage(db, projectId, null, read, checkout, ct)).CanCheckout)
            throw ApiError.Conflict("GitHub issue workflows need a project repository checkout grant. " + DeliveryReadiness.GrantMessage(RepositoryGrants.Checkout));
        var writers = graph["nodes"]!.AsArray().OfType<JsonObject>()
            .Where(node => node["type"]?.GetValue<string>() == "deliver")
            .Select(node => RepositoryGrants.ExplicitDeliveryId(node["config"]!.AsObject())).OfType<Guid>().Distinct();
        foreach (var writer in writers)
            if (!(await RepositoryGrants.LocalCoverage(db, projectId, null, writer, checkout, ct)).CanWrite)
                throw ApiError.Conflict("GitHub issue workflows need a project pull-request grant. " + DeliveryReadiness.GrantMessage(RepositoryGrants.PullRequest));
    }

    private static Flow Read(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetString(1), row.Object(2), row.Object(3),
        row.GetInt32(4), row.OptionalInt(5), row.GetDateTime(6), GitDefaultSources: OptionalObject(row, 7));

    internal sealed record DraftRequest(string? Name, JsonObject? Graph, int Revision, Dictionary<string, Guid>? ConnectionIds,
        bool? UseSourceDefault, string[]? ConfirmedConnectionAliases);
    internal sealed record PublishRequest(int Revision);
    internal sealed record Flow(Guid Id, string Name, JsonObject Graph, JsonObject ConnectionIds, int Revision, int? PublishedVersion,
        DateTime UpdatedAt, JsonObject? SuggestedConnectionIds = null,
        [property: System.Text.Json.Serialization.JsonIgnore] JsonObject? GitDefaultSources = null,
        [property: System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
        bool? DraftDiffersFromPublished = null,
        [property: System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
        Triggers.GitHubIssueIntake? GithubIssueIntake = null);
    private sealed record SavedBindings(JsonObject Bindings, JsonObject? GitDefaultSources);
    internal sealed record Published(int Version, JsonObject Source, JsonObject Bindings, JsonObject? Graph = null, JsonObject? AgentProfiles = null);
    internal sealed record PublishedView(int Version, JsonObject Graph, JsonObject ConnectionIds, JsonObject Source,
        IReadOnlyList<DeliveryReadiness.RequiredConnection> DeliveryConnectionRequired,
        IReadOnlyList<DeliveryReadiness.RequiredConnection> DeliveryConnections,
        [property: System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
        IReadOnlyList<DeliveryReadiness.RequiredGrant>? RepositoryGrantRequired);
}
