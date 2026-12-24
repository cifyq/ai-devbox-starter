using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

internal static class Projects
{
    public static void Map(RouteGroupBuilder api)
    {
        api.MapGet("/projects", List);
        api.MapPost("/projects", Create);
        var project = api.MapGroup("/projects/{projectId:guid}");
        project.MapGet("", Get);
        project.MapPut("/source", UpdateSource);
        project.MapGet("/members", Members);
        project.MapPost("/members", AddMember);
        project.MapDelete("/members/{memberId:guid}", RemoveMember);
        project.MapGet("/connections", Connections.List);
        project.MapPost("/connections", Connections.Create);
        project.MapDelete("/connections/{connectionId:guid}", Connections.Delete);
        project.MapGet("/github-repositories", GitHubRepositories.List).RequireRateLimiting(GitHubSource.ClientName);
        ConnectionDefaults.Map(project);
        GitHubSource.Map(project);
        GitHubAppSetup.Map(project);
    }

    public static async Task<Project> Require(NpgsqlConnection db, Guid projectId, User user, CancellationToken ct, bool owner = false, bool lockSource = false)
    {
        var project = await db.One($"""
            SELECT p.id,p.name,p.source,m.role,p.created_at
            FROM studio_members m JOIN studio_projects p ON p.id=m.project_id
            WHERE m.project_id=@p0 AND m.user_id=@p1 FOR SHARE OF m{(lockSource ? ",p" : "")}
            """, Read, ct, projectId, user.Id) ?? throw ApiError.Missing();
        if (owner && project.Role != "owner")
            throw ApiError.Forbidden();
        return project;
    }

    private static async Task<List<Project>> List(HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await db.Query("""
            SELECT p.id,p.name,p.source,m.role,p.created_at
            FROM studio_members m JOIN studio_projects p ON p.id=m.project_id
            WHERE m.user_id=@p0 ORDER BY p.created_at DESC,p.id
            """, Read, ct, ctx.User().Id);
    }

    private static async Task<IResult> Create(CreateProject body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        var actor = ctx.User();
        if (!actor.IsAdmin)
            throw ApiError.Forbidden("A Studio administrator must approve project sources.");
        var name = Api.Name(body.Name);
        if (body.Source?.RepositoryGrantId is not null)
            throw ApiError.BadRequest("Create the project before selecting one of its repository grants.");
        var source = settings.Approve(body.Source);
        var id = Guid.NewGuid();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await db.Execute("INSERT INTO studio_projects(id,name,source) VALUES(@p0,@p1,@p2::jsonb)", ct, id, name, Api.Json(source));
        await db.Execute("INSERT INTO studio_members(project_id,user_id,role) VALUES(@p0,@p1,'owner')", ct, id, actor.Id);
        await db.Execute("INSERT INTO studio_project_context(project_id) VALUES(@p0)", ct, id);
        var project = await Require(db, id, actor, ct);
        await tx.CommitAsync(ct);
        return Results.Created($"/api/projects/{id}", project);
    }

    private static async Task<Project> UpdateSource(Guid projectId, SourceSpec body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        var actor = ctx.User();
        if (!actor.IsAdmin)
            throw ApiError.Forbidden("A Studio administrator must approve project sources.");
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Require(db, projectId, actor, ct, owner: true);
        var source = await RepositoryGrants.ProjectSource(db, projectId, actor.Id, body, settings, ct);
        var changed = await db.Execute("UPDATE studio_projects SET source=@p0::jsonb WHERE id=@p1 AND source<>@p0::jsonb",
            ct, Api.Json(source), projectId);
        if (changed != 0)
            await db.Execute("DELETE FROM studio_github_app_setups WHERE project_id=@p0", ct, projectId);
        var project = await Require(db, projectId, actor, ct);
        await tx.CommitAsync(ct);
        return project;
    }

    private static async Task<Project> Get(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await Require(db, projectId, ctx.User(), ct);
    }

    private static async Task<List<Member>> Members(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Require(db, projectId, ctx.User(), ct);
        var members = await db.Query("""
            SELECT u.id,u.username,m.role FROM studio_members m JOIN studio_users u ON u.id=m.user_id
            WHERE m.project_id=@p0 ORDER BY u.username
            """, row => new Member(row.GetGuid(0), row.GetString(1), row.GetString(2)), ct, projectId);
        await tx.CommitAsync(ct);
        return members;
    }

    private static async Task<Member> AddMember(Guid projectId, ChangeMember body, HttpContext ctx, Store store, CancellationToken ct)
    {
        var role = body.Role;
        if (role is not ("owner" or "member"))
            throw ApiError.BadRequest("Select owner or member.");
        var actor = ctx.User();
        var username = Api.Username(body.Username);
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await LockMembership(db, projectId, actor, ct);
        if (username == actor.Username)
            throw ApiError.Conflict(body.CreateOnly
                ? "Bu projede zaten sahipsiniz. Üye eklemek için başka bir kullanıcı adı girin."
                : "Invite a different user to change project access.");
        var member = await db.One("SELECT id,username FROM studio_users WHERE username=@p0",
            row => new Member(row.GetGuid(0), row.GetString(1), role), ct, username)
            ?? throw ApiError.Missing("The invited user must accept their Studio invitation first.");
        var conflictAction = body.CreateOnly ? "DO NOTHING" : "DO UPDATE SET role=excluded.role";
        var changed = await db.Execute($"""
            INSERT INTO studio_members(project_id,user_id,role) VALUES(@p0,@p1,@p2)
            ON CONFLICT(project_id,user_id) {conflictAction}
            """, ct, projectId, member.Id, role);
        if (body.CreateOnly && changed == 0)
            throw ApiError.Conflict("Bu kullanıcı zaten proje üyesi. Rolünü değiştirmek için üye listesindeki Rolü değiştir seçeneğini kullanın.");
        await tx.CommitAsync(ct);
        return member;
    }

    private static async Task<IResult> RemoveMember(Guid projectId, Guid memberId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await LockMembership(db, projectId, actor, ct);
        if (memberId == actor.Id)
            throw ApiError.Conflict("A project owner cannot revoke their own access.");
        var removed = await db.Execute("DELETE FROM studio_members WHERE project_id=@p0 AND user_id=@p1", ct, projectId, memberId);
        if (removed != 0)
        {
            // The removed membership row excluded concurrent link finalization before retiring its accounts.
            await db.Execute("""
                DELETE FROM studio_connections WHERE project_id=@p0 AND owner_id=@p1 AND auth_mode IN ('device','github_app','oauth');
                UPDATE studio_device_logins SET status='expired',cleanup_at=now(),cleanup_version=cleanup_version+1
                WHERE project_id=@p0 AND owner_id=@p1 AND status IN ('connected','pending')
                """, ct, projectId, memberId);
        }
        await tx.CommitAsync(ct);
        return Results.NoContent();
    }

    private static async Task LockMembership(NpgsqlConnection db, Guid projectId, User actor, CancellationToken ct)
    {
        // Serialize owner changes before locking any membership row, including concurrent changes between owners.
        await db.Execute("SELECT pg_advisory_xact_lock(hashtextextended(@p0::text,812115244229011012))", ct, projectId);
        await Require(db, projectId, actor, ct, owner: true);
    }

    private static Project Read(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetString(1), row.Object(2), row.GetString(3), row.GetDateTime(4));

    internal sealed record Project(Guid Id, string Name, JsonObject Source, string Role, DateTime CreatedAt);
    internal sealed record CreateProject(string? Name, SourceSpec? Source);
    internal sealed record ChangeMember(string? Username, string? Role, bool CreateOnly = false);
    internal sealed record Member(Guid Id, string Username, string Role);
}
