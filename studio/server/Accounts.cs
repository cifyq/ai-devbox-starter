using System.Security.Cryptography;
using System.Text;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.WebUtilities;
using Npgsql;

namespace Studio.Server;

internal sealed class Accounts
{
    private readonly Store store;
    private readonly Settings settings;

    public Accounts(Store store, Settings settings)
    {
        this.store = store;
        this.settings = settings;
    }

    private const string CookieName = "studio.session";
    private static readonly PasswordHasher<User> Hasher = new();
    private static readonly User DummyUser = new(Guid.Empty, "unknown", false);
    private static readonly string DummyHash = Hasher.HashPassword(DummyUser, NewToken());

    public static void Map(RouteGroupBuilder anonymous, RouteGroupBuilder authenticated)
    {
        anonymous.MapPost("/auth/login", Login).RequireRateLimiting("auth");
        anonymous.MapPost("/auth/accept", Accept).RequireRateLimiting("auth");
        authenticated.MapGet("/auth/me", (HttpContext ctx) => ctx.User());
        authenticated.MapPost("/auth/logout", Logout);
        authenticated.MapPost("/users/invite", Invite);
    }

    public async Task<string> Bootstrap(string username, CancellationToken ct)
    {
        username = Api.Username(username);
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await db.Execute("SELECT pg_advisory_xact_lock(812115244229011011)", ct);
        if (await db.One("SELECT id FROM studio_users LIMIT 1", row => new { Id = row.GetGuid(0) }, ct) is not null)
            throw ApiError.Conflict("Studio has already been bootstrapped.");
        if (await db.One("SELECT username FROM studio_invites WHERE is_admin AND expires_at > now()", row => row.GetString(0), ct) is not null)
            throw ApiError.Conflict("A bootstrap invitation is already active.");
        await db.Execute("DELETE FROM studio_invites WHERE is_admin AND expires_at <= now()", ct);
        var token = await CreateInvite(db, username, isAdmin: true, ct);
        await tx.CommitAsync(ct);
        return token;
    }

    public async Task<User?> Authenticate(HttpContext ctx)
    {
        if (!ctx.Request.Cookies.TryGetValue(CookieName, out var token) || token.Length != 43)
            return null;
        await using var db = await store.Open(ctx.RequestAborted);
        return await db.One("""
            SELECT u.id,u.username,u.is_admin FROM studio_sessions s JOIN studio_users u ON u.id=s.user_id
            WHERE s.token_hash=@p0 AND s.expires_at>now()
            """, ReadUser, ctx.RequestAborted, Digest(token));
    }

    internal static byte[]? SessionDigest(HttpContext ctx) =>
        ctx.Request.Cookies.TryGetValue(CookieName, out var token) && token.Length == 43 ? Digest(token) : null;

    private static async Task<User> Login(Credentials body, HttpContext ctx, Accounts accounts, CancellationToken ct)
    {
        var username = Api.Username(body.Username);
        var password = body.Password;
        if (password is not { Length: > 0 and <= 1024 })
            throw ApiError.Unauthorized("Invalid username or password.");
        await using var db = await accounts.store.Open(ct);
        var credential = await db.One("SELECT id,username,is_admin,password_hash FROM studio_users WHERE username=@p0",
            row => new { User = ReadUser(row), Hash = row.GetString(3) }, ct, username);
        var verified = Hasher.VerifyHashedPassword(credential?.User ?? DummyUser, credential?.Hash ?? DummyHash, password);
        if (credential is null || verified == PasswordVerificationResult.Failed)
            throw ApiError.Unauthorized("Invalid username or password.");
        if (verified == PasswordVerificationResult.SuccessRehashNeeded)
            await db.Execute("UPDATE studio_users SET password_hash=@p0 WHERE id=@p1 AND password_hash=@p2", ct,
                Hasher.HashPassword(credential.User, password), credential.User.Id, credential.Hash);
        await accounts.StartSession(db, ctx, credential.User, ct);
        return credential.User;
    }

    private static async Task<User> Accept(AcceptInvite body, HttpContext ctx, Accounts accounts, CancellationToken ct)
    {
        if (body.Token is not { Length: 43 } token)
            throw ApiError.BadRequest("This invitation is invalid or expired.");
        if (body.Password is not { Length: >= 12 and <= 1024 } password)
            throw ApiError.BadRequest("Use a password of 12–1024 characters.");
        await using var db = await accounts.store.Open(ct);
        await using (var tx = await db.BeginTransactionAsync(ct))
        {
            // Serialize bootstrap and invitation redemption before creating the first administrator.
            await db.Execute("SELECT pg_advisory_xact_lock(812115244229011011)", ct);
            var user = await db.One("""
                DELETE FROM studio_invites WHERE token_hash=@p0 AND expires_at>now() RETURNING username,is_admin
                """, row => new User(Guid.NewGuid(), row.GetString(0), row.GetBoolean(1)), ct, Digest(token))
                ?? throw ApiError.BadRequest("This invitation is invalid or expired.");
            await db.Execute("INSERT INTO studio_users(id,username,password_hash,is_admin) VALUES(@p0,@p1,@p2,@p3)", ct,
                user.Id, user.Username, Hasher.HashPassword(user, password), user.IsAdmin);
            await tx.CommitAsync(ct);
            await accounts.StartSession(db, ctx, user, ct);
            return user;
        }
    }

    private static async Task<IResult> Invite(InviteRequest body, HttpContext ctx, Accounts accounts, CancellationToken ct)
    {
        if (!ctx.User().IsAdmin)
            throw ApiError.Forbidden();
        var username = Api.Username(body.Username);
        await using var db = await accounts.store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await db.Execute("SELECT pg_advisory_xact_lock(812115244229011011)", ct);
        if (await db.One("SELECT username FROM studio_users WHERE username=@p0", row => row.GetString(0), ct, username) is not null)
            throw ApiError.Conflict("This username is already registered.");
        var token = await CreateInvite(db, username, isAdmin: false, ct);
        await tx.CommitAsync(ct);
        return Results.Json(new { username, token }, statusCode: 201);
    }

    private static async Task<IResult> Logout(HttpContext ctx, Accounts accounts, CancellationToken ct)
    {
        if (ctx.Request.Cookies.TryGetValue(CookieName, out var token))
        {
            await using var db = await accounts.store.Open(ct);
            await db.Execute("DELETE FROM studio_sessions WHERE token_hash=@p0", ct, Digest(token));
        }
        ctx.Response.Cookies.Delete(CookieName, accounts.Cookie(ctx));
        return Results.NoContent();
    }

    private async Task StartSession(NpgsqlConnection db, HttpContext ctx, User user, CancellationToken ct)
    {
        if (ctx.Request.Cookies.TryGetValue(CookieName, out var oldToken) && oldToken.Length == 43)
            await db.Execute("DELETE FROM studio_sessions WHERE token_hash=@p0", ct, Digest(oldToken));
        var token = NewToken();
        await db.Execute("INSERT INTO studio_sessions(token_hash,user_id,expires_at) VALUES(@p0,@p1,now()+interval '7 days')",
            ct, Digest(token), user.Id);
        var cookie = Cookie(ctx);
        cookie.MaxAge = TimeSpan.FromDays(7);
        ctx.Response.Cookies.Append(CookieName, token, cookie);
    }

    private CookieOptions Cookie(HttpContext ctx) => new()
    {
        HttpOnly = true,
        Secure = ctx.Request.IsHttps || !settings.AllowHttp,
        SameSite = SameSiteMode.Strict,
        Path = "/"
    };

    private static async Task<string> CreateInvite(NpgsqlConnection db, string username, bool isAdmin, CancellationToken ct)
    {
        var token = NewToken();
        await db.Execute("""
            INSERT INTO studio_invites(token_hash,username,is_admin,expires_at) VALUES(@p0,@p1,@p2,now()+interval '24 hours')
            ON CONFLICT(username) DO UPDATE SET token_hash=excluded.token_hash,expires_at=excluded.expires_at
            """, ct, Digest(token), username, isAdmin);
        return token;
    }

    private static User ReadUser(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetString(1), row.GetBoolean(2));
    private static string NewToken() => WebEncoders.Base64UrlEncode(RandomNumberGenerator.GetBytes(32));
    private static byte[] Digest(string token) => SHA256.HashData(Encoding.UTF8.GetBytes(token));

    internal sealed record Credentials(string? Username, string? Password);
    internal sealed record AcceptInvite(string? Token, string? Password);
    internal sealed record InviteRequest(string? Username);
}
