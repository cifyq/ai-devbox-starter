using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

internal static class Connections
{
    internal const string Fields = "id,name,provider,owner_id,endpoint,auth_mode";
    private static readonly HashSet<string> Providers = ["codex", "claude", "copilot", "openai", "anthropic", "github", "azure-devops",
        "http", "mcp", "jira", "teams", "slack"];

    public static async Task<List<ConnectionInfo>> List(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var user = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, user, ct);
        var connections = await db.Query($"""
            SELECT {Fields} FROM studio_connections WHERE project_id=@p0 AND (owner_id IS NULL OR owner_id=@p1)
            ORDER BY name,owner_id NULLS LAST
            """, Read, ct, projectId, user.Id);
        await tx.CommitAsync(ct);
        return connections;
    }

    public static async Task<IResult> Create(Guid projectId, CreateConnection body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        var user = ctx.User();
        var name = Api.Name(body.Name);
        if (body.Provider is not { } provider || !Providers.Contains(provider))
            throw ApiError.BadRequest("Select a supported connection provider.");
        if (body.Scope is not ("personal" or "project"))
            throw ApiError.BadRequest("Select personal or project scope.");
        if (body.Secret is not { Length: > 0 and <= 65536 } secret || string.IsNullOrWhiteSpace(secret))
            throw ApiError.BadRequest("A connection secret is required.");
        var endpoint = ApproveEndpoint(provider, body.Endpoint, settings);
        var id = Guid.NewGuid();
        Guid? ownerId = body.Scope == "personal" ? user.Id : null;
        var encrypted = settings.Encrypt(secret, ConnectionContext(projectId, id));
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, user, ct, owner: ownerId is null);
        var connection = await db.One($"""
            INSERT INTO studio_connections(id,project_id,owner_id,name,provider,endpoint,secret)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5,@p6) RETURNING {Fields}
            """, Read, ct, id, projectId, ownerId, name, provider, endpoint, encrypted);
        await tx.CommitAsync(ct);
        return Results.Created($"/api/projects/{projectId}/connections/{id}", connection);
    }

    public static async Task<IResult> Delete(Guid projectId, Guid connectionId, HttpContext ctx, Store store, DeviceLogins logins, CancellationToken ct)
    {
        var user = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, user, ct);
        await GitHubAppSetup.Lock(db, projectId, user.Id, ct);
        // Revoke new grants before asking the runner to dispose of any saved provider session.
        var removed = await db.One("""
            DELETE FROM studio_connections WHERE project_id=@p0 AND id=@p1 AND
                (owner_id=@p2 OR (owner_id IS NULL AND @p3))
            RETURNING provider,auth_mode
            """, row => new RemovedConnection(row.GetString(0), row.GetString(1)), ct,
            projectId, connectionId, user.Id, project.Role == "owner") ?? throw ApiError.Missing();
        if (removed.AuthMode == "device")
            await db.Execute("""
                UPDATE studio_device_logins SET status='expired',cleanup_at=now(),cleanup_version=cleanup_version+1
                WHERE id=@p0 AND project_id=@p1 AND owner_id=@p2
                """, ct, connectionId, projectId, user.Id);
        await tx.CommitAsync(ct);
        await db.CloseAsync();
        if (removed.AuthMode == "device")
            await logins.Forget(projectId, connectionId, removed.Provider, ct);
        return Results.NoContent();
    }

    public static async Task<JsonObject> ValidateBindings(NpgsqlConnection db, Guid projectId, Guid actorId, Dictionary<string, Guid> bindings, CancellationToken ct)
    {
        if (bindings.Count > 64)
            throw ApiError.BadRequest("Choose up to 64 named connections.");
        var validated = new JsonObject();
        foreach (var (alias, id) in bindings)
        {
            if (Api.Name(alias) != alias)
                throw ApiError.BadRequest("Connection aliases cannot start or end with spaces.");
            validated[alias] = id.ToString();
        }
        var visible = await VisibleBindings(db, projectId, actorId, validated, ct);
        if (visible.Count != validated.Count)
            throw ApiError.BadRequest("A selected connection is unavailable in this project or belongs to another user.");
        return validated;
    }

    public static async Task<BindingDefaults> SplitDefaults(NpgsqlConnection db, Guid projectId, Guid actorId,
        Dictionary<string, Guid> bindings, CancellationToken ct)
    {
        var validated = await ValidateBindings(db, projectId, actorId, bindings, ct);
        var shared = await VisibleBindings(db, projectId, null, validated, ct);
        var personal = new JsonObject(validated.Where(pair => !shared.ContainsKey(pair.Key))
            .Select(pair => KeyValuePair.Create(pair.Key, pair.Value?.DeepClone())));
        return new BindingDefaults(shared, personal);
    }

    public static async Task<JsonObject> VisibleBindings(NpgsqlConnection db, Guid projectId, Guid? actorId, JsonObject bindings, CancellationToken ct)
    {
        if (bindings.Count == 0)
            return new JsonObject();
        var ids = bindings.Select(pair => Guid.Parse(pair.Value!.GetValue<string>())).Distinct().ToArray();
        var visible = (await db.Query("""
            SELECT id FROM studio_connections WHERE project_id=@p0 AND id=ANY(@p1) AND
                (owner_id IS NULL OR owner_id=@p2::uuid) AND auth_mode IN ('key','device')
            """, row => row.GetGuid(0), ct, projectId, ids, actorId)).ToHashSet();
        return new JsonObject(bindings.Where(pair => visible.Contains(Guid.Parse(pair.Value!.GetValue<string>())))
            .Select(pair => KeyValuePair.Create(pair.Key, pair.Value?.DeepClone())));
    }

    public static string ConnectionContext(Guid project, Guid connection) => $"connection:{project}/{connection}";

    private static string? ApproveEndpoint(string provider, string? value, Settings settings)
    {
        var requiresOrigin = provider is "http" or "mcp";
        if (string.IsNullOrWhiteSpace(value))
        {
            if (requiresOrigin)
                throw ApiError.BadRequest("An HTTP or MCP connection needs an administrator-allowlisted origin.");
            return null;
        }
        if (provider is "github" or "azure-devops")
            throw ApiError.BadRequest("This delivery connection uses its provider's default origin.");
        if (value.Length > 2048 || !Uri.TryCreate(value, UriKind.Absolute, out var uri) || uri.Scheme is not ("http" or "https") ||
            uri.UserInfo.Length != 0 || uri.Query.Length != 0 || uri.Fragment.Length != 0 ||
            requiresOrigin && uri.AbsolutePath != "/" ||
            !(provider == "mcp" ? settings.IsApprovedMcpEndpoint(uri) : settings.IsApprovedEndpoint(uri)))
            throw ApiError.BadRequest("Use an endpoint on the administrator allowlist. HTTP and MCP connections accept an origin without a path.");
        return requiresOrigin ? uri.GetLeftPart(UriPartial.Authority) : uri.AbsoluteUri.TrimEnd('/');
    }

    internal static ConnectionInfo Read(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetString(1), row.GetString(2),
        row.IsDBNull(3) ? "project" : "personal", row.OptionalString(4), row.GetString(5));

    private sealed record RemovedConnection(string Provider, string AuthMode);
    internal sealed record BindingDefaults(JsonObject Project, JsonObject Personal);
    internal sealed record CreateConnection(string? Name, string? Provider, string? Secret, string? Scope, string? Endpoint);
    internal sealed record ConnectionInfo(Guid Id, string Name, string Provider, string Scope, string? Endpoint, string AuthMode);
}
