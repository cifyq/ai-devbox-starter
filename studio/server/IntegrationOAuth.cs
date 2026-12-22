using System.Security.Cryptography;
using System.Text;
using Microsoft.AspNetCore.WebUtilities;
using Npgsql;

namespace Studio.Server;

internal sealed class IntegrationOAuth(Store store, Settings settings, IHttpClientFactory clients) : IExternalTokenSource
{
    internal const string ClientName = "integration-oauth";
    private const string Callback = "/api/integrations/oauth/callback/";
    private const string AppFields = "provider,revision,client_id,client_secret,redirect_uri,tenant_id,github_slug";

    public static void Configure(IServiceCollection services)
    {
        services.AddSingleton<IntegrationOAuth>();
        services.AddSingleton<IExternalTokenSource>(container => container.GetRequiredService<IntegrationOAuth>());
        services.AddHttpClient(ClientName, client =>
        {
            client.Timeout = TimeSpan.FromSeconds(14);
            client.MaxResponseContentBufferSize = 512 * 1024;
            client.DefaultRequestHeaders.UserAgent.ParseAdd("Devbox-Studio");
        }).ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler
        {
            ConnectTimeout = TimeSpan.FromSeconds(6), AllowAutoRedirect = false, UseCookies = false
        }).RemoveAllLoggers();
    }

    public static void Map(RouteGroupBuilder anonymous, RouteGroupBuilder authenticated)
    {
        var admin = authenticated.MapGroup("/integrations/oauth/apps").AddEndpointFilter(async (invocation, next) =>
            invocation.HttpContext.User().IsAdmin ? await next(invocation) : throw ApiError.Forbidden("A Studio administrator registers browser apps."));
        admin.MapGet("", ListApps);
        admin.MapPut("/{provider}", SaveApp);
        admin.MapDelete("/{provider}", DisableApp);
        authenticated.MapGet(ExternalResources.Route + "/providers", ListProviders);
        authenticated.MapPost(ExternalResources.Route + "/login/{provider}", Start).RequireRateLimiting(ClientName);
        GitHubOAuthSetup.Map(authenticated);
        anonymous.MapGet("/integrations/oauth/callback/{provider}", Finish).RequireRateLimiting(ClientName);
    }

    private static async Task<AppView[]> ListApps(HttpContext context, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        var apps = await GetApps(db, ct);
        return IntegrationOAuthProviders.Names.Select(provider => View(context.Request, provider, apps.GetValueOrDefault(provider))).ToArray();
    }

    private static async Task<AppView> SaveApp(string provider, AppSetup body, HttpContext context, Store store, Settings settings,
        CancellationToken ct)
    {
        IntegrationOAuthProviders.Name(provider);
        var clientId = Scalar(body.ClientId, 200) ?? throw ApiError.BadRequest("Provide the application's client ID.");
        var secret = Scalar(body.ClientSecret, 4096) ?? throw ApiError.BadRequest("Provide the application's client secret.");
        var tenant = body.TenantId;
        if (IntegrationOAuthProviders.Microsoft(provider) ? tenant is null || tenant == Guid.Empty : tenant is not null)
            throw ApiError.BadRequest("Provide the Entra tenant ID for Azure DevOps or Teams only.");
        var redirect = body.RedirectUri ?? DefaultRedirect(context.Request, provider);
        if (!Uri.TryCreate(redirect, UriKind.Absolute, out var uri) || uri.UserInfo.Length != 0 || uri.Fragment.Length != 0 ||
            uri.PathAndQuery != Callback + provider || uri.Scheme != "https" && !(settings.AllowHttp && uri.Scheme == "http" && uri.IsLoopback))
            throw ApiError.BadRequest("Use Studio's HTTPS callback URL for this provider.");

        var app = new App(provider, Guid.NewGuid(), clientId, settings.Encrypt(secret, SecretContext(provider)), uri.AbsoluteUri, tenant);
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await db.Execute("""
            INSERT INTO studio_oauth_apps(provider,revision,client_id,client_secret,redirect_uri,tenant_id)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5::uuid) ON CONFLICT(provider) DO UPDATE SET
                revision=excluded.revision,client_id=excluded.client_id,client_secret=excluded.client_secret,
                redirect_uri=excluded.redirect_uri,tenant_id=excluded.tenant_id,github_slug=NULL
            """, ct, app.Provider, app.Revision, app.ClientId, app.Secret, app.RedirectUri, app.TenantId);
        await tx.CommitAsync(ct);
        return View(context.Request, provider, app);
    }

    private static async Task<IResult> DisableApp(string provider, Store store, CancellationToken ct)
    {
        IntegrationOAuthProviders.Name(provider);
        await using var db = await store.Open(ct);
        await db.Execute("DELETE FROM studio_oauth_apps WHERE provider=@p0", ct, provider);
        return Results.NoContent();
    }

    private static async Task<ProviderView[]> ListProviders(Guid projectId, HttpContext context, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, context.User(), ct);
        var apps = await GetApps(db, ct);
        await tx.CommitAsync(ct);
        return IntegrationOAuthProviders.Names.Select(provider =>
        {
            var app = apps.GetValueOrDefault(provider);
            var admin = View(context.Request, provider, app);
            return new ProviderView(provider, admin.Configured, admin.Reason,
                provider == "github" && admin.Configured && app?.GitHubSlug is { } slug ? GitHubAppSetup.Installer(slug) : null);
        }).ToArray();
    }

    private static async Task<Login> Start(Guid projectId, string provider, StartLogin body, HttpContext context, Store store,
        Settings settings, CancellationToken ct)
    {
        IntegrationOAuthProviders.Name(provider);
        if (body.Scope is not ("project" or "personal"))
            throw ApiError.BadRequest("Choose personal or project scope.");
        var shared = body.Scope == "project";
        var actor = context.User();
        var session = Accounts.SessionDigest(context) ?? throw ApiError.Unauthorized();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct, owner: shared);
        var app = await GetApp(db, provider, ct, lockRow: true);
        var view = View(context.Request, provider, app);
        if (!view.Configured || app is null)
            throw ApiError.Conflict(view.Reason!);

        var state = RandomToken();
        var proof = RandomToken();
        var verifier = RandomToken();
        var stateHash = Digest(state);
        await db.Execute("DELETE FROM studio_oauth_logins WHERE expires_at<=now()", ct);
        await db.Execute("""
            INSERT INTO studio_oauth_logins(state_hash,proof_hash,verifier,app_revision,provider,project_id,user_id,session_hash,is_shared)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5,@p6,@p7,@p8) ON CONFLICT(provider,session_hash) DO UPDATE SET
                state_hash=excluded.state_hash,proof_hash=excluded.proof_hash,verifier=excluded.verifier,
                app_revision=excluded.app_revision,project_id=excluded.project_id,user_id=excluded.user_id,
                is_shared=excluded.is_shared,expires_at=excluded.expires_at
            """, ct, stateHash, Digest(proof), settings.Encrypt(verifier, VerifierContext(stateHash)), app.Revision, provider,
            projectId, actor.Id, session, shared);
        await tx.CommitAsync(ct);
        var cookie = ProofCookie(context.Request);
        cookie.MaxAge = TimeSpan.FromMinutes(10);
        context.Response.Cookies.Append(CookieName(provider), proof, cookie);
        return new Login(IntegrationOAuthProviders.Authorize(app, state, WebEncoders.Base64UrlEncode(Digest(verifier))));
    }

    private static async Task<IResult> Finish(string provider, HttpContext context, Store store, Settings settings,
        IHttpClientFactory clients, CancellationToken ct)
    {
        IntegrationOAuthProviders.Name(provider);
        var request = context.Request;
        context.Response.Headers["Referrer-Policy"] = "no-referrer";
        if (SingleQuery(request, "state", 43) is not { Length: 43 } state ||
            !request.Cookies.TryGetValue(CookieName(provider), out var proof) || proof.Length != 43)
            throw ApiError.BadRequest("Open a new provider sign-in from this browser.");
        var digest = Digest(state);
        var currentSession = Accounts.SessionDigest(context);
        Attempt attempt;
        App app;
        await using (var db = await store.Open(ct))
        await using (var tx = await db.BeginTransactionAsync(ct))
        {
            app = await GetApp(db, provider, ct, lockRow: true) ?? throw ApiError.BadRequest("This sign-in provider is unavailable.");
            if (!View(request, provider, app).Configured)
                throw ApiError.BadRequest("Resume provider sign-in at Studio's registered origin.");
            attempt = await db.One("""
                DELETE FROM studio_oauth_logins l USING studio_sessions s,studio_members m
                WHERE l.state_hash=@p0 AND l.proof_hash=@p1 AND l.provider=@p2 AND l.app_revision=@p3 AND l.expires_at>now()
                    AND s.token_hash=l.session_hash AND s.user_id=l.user_id AND s.expires_at>now()
                    AND (@p4::bytea IS NULL OR l.session_hash=@p4)
                    AND (m.project_id,m.user_id)=(l.project_id,l.user_id) AND (NOT l.is_shared OR m.role='owner')
                RETURNING l.project_id,l.user_id,l.session_hash,l.is_shared,l.verifier
                """, row => new Attempt(row.GetGuid(0), row.GetGuid(1), row.GetFieldValue<byte[]>(2), row.GetBoolean(3), row.GetFieldValue<byte[]>(4)),
                ct, digest, Digest(proof), provider, app.Revision, currentSession) ?? throw ApiError.BadRequest("This sign-in expired or was already used. Start again from Studio.");
            await tx.CommitAsync(ct);
        }
        context.Response.Cookies.Delete(CookieName(provider), ProofCookie(request));
        if (request.Query.ContainsKey("error") || SingleQuery(request, "code", 8192) is not { } code)
            return Return(attempt.Project, false);
        IntegrationOAuthProviders.Tokens tokens;
        try
        {
            using var client = clients.CreateClient(ClientName);
            tokens = await IntegrationOAuthProviders.Exchange(client, app, settings.Decrypt(app.Secret, SecretContext(provider)),
                code, settings.Decrypt(attempt.Verifier, VerifierContext(digest)), null, ct);
        }
        catch (IntegrationOAuthProviders.TokenRejected)
        {
            return Return(attempt.Project, false);
        }
        await using var writer = await store.Open(ct);
        await using var final = await writer.BeginTransactionAsync(ct);
        var authorized = await writer.One("""
            SELECT a.provider FROM studio_oauth_apps a,studio_members m,studio_sessions s
            WHERE a.provider=@p0 AND a.revision=@p1 AND m.project_id=@p2 AND m.user_id=@p3 AND (NOT @p4 OR m.role='owner')
                AND s.user_id=m.user_id AND s.token_hash=@p5 AND s.expires_at>now() FOR SHARE OF a,m,s
            """, row => row.GetString(0), ct, provider, app.Revision, attempt.Project, attempt.Actor, attempt.Shared, attempt.Session);
        if (authorized is null)
            return Return(attempt.Project, false);
        var connection = Guid.NewGuid();
        await writer.Execute("""
            INSERT INTO studio_connections(id,project_id,owner_id,name,provider,secret,auth_mode)
            VALUES(@p0,@p1,@p2::uuid,@p3,@p4,''::bytea,'oauth');
            INSERT INTO studio_oauth_grants(connection_id,app_revision,access_token,refresh_token,expires_at)
            VALUES(@p0,@p5,@p6,@p7,@p8)
            """, ct, connection, attempt.Project, attempt.Shared ? null : attempt.Actor,
            $"{IntegrationOAuthProviders.Name(provider)} OAuth · {connection.ToString("N")[..8]}", provider, app.Revision,
            settings.Encrypt(tokens.Access, AccessContext(attempt.Project, connection)),
            settings.Encrypt(tokens.Refresh, RefreshContext(attempt.Project, connection)), tokens.Expires);
        await final.CommitAsync(ct);
        return Return(attempt.Project, true);
    }

    public async Task<string?> AccessToken(Guid projectId, Guid connectionId, Guid? actorId, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var app = await db.One("""
            SELECT a.provider,a.revision,a.client_id,a.client_secret,a.redirect_uri,a.tenant_id,a.github_slug
            FROM studio_connections c JOIN studio_oauth_apps a ON a.provider=c.provider
            WHERE c.id=@p0 AND c.project_id=@p1 AND c.auth_mode='oauth' AND (c.owner_id IS NULL OR c.owner_id=@p2::uuid)
                AND (@p2 IS NULL OR EXISTS (SELECT 1 FROM studio_members m WHERE m.project_id=c.project_id AND m.user_id=@p2))
            FOR SHARE OF c,a
            """, ReadApp, ct, connectionId, projectId, actorId);
        if (app is null)
            return null;
        var grant = await db.One("""
            SELECT access_token,refresh_token,expires_at,reauthorize FROM studio_oauth_grants
            WHERE connection_id=@p0 AND app_revision=@p1 FOR UPDATE
            """, row => new Grant(row.GetFieldValue<byte[]>(0), row.GetFieldValue<byte[]>(1), row.GetDateTime(2), row.GetBoolean(3)),
            ct, connectionId, app.Revision);
        if (grant is null || grant.Reauthorize)
            return null;
        if (grant.Expires > DateTime.UtcNow.AddMinutes(1))
        {
            var access = settings.Decrypt(grant.Access, AccessContext(projectId, connectionId));
            await tx.CommitAsync(ct);
            return access;
        }
        try
        {
            using var client = clients.CreateClient(ClientName);
            // Rotation consumes the previous refresh credential. Hold the grant row until the replacement is durable.
            var tokens = await IntegrationOAuthProviders.Exchange(client, app, settings.Decrypt(app.Secret, SecretContext(app.Provider)),
                null, null, settings.Decrypt(grant.Refresh, RefreshContext(projectId, connectionId)), CancellationToken.None);
            await db.Execute("UPDATE studio_oauth_grants SET access_token=@p1,refresh_token=@p2,expires_at=@p3 WHERE connection_id=@p0",
                CancellationToken.None, connectionId, settings.Encrypt(tokens.Access, AccessContext(projectId, connectionId)),
                settings.Encrypt(tokens.Refresh, RefreshContext(projectId, connectionId)), tokens.Expires);
            await tx.CommitAsync(CancellationToken.None);
            return tokens.Access;
        }
        catch (IntegrationOAuthProviders.TokenRejected error)
        {
            if (error.CredentialRejected)
                await db.Execute("UPDATE studio_oauth_grants SET reauthorize=true WHERE connection_id=@p0", CancellationToken.None, connectionId);
            await tx.CommitAsync(CancellationToken.None);
            return null;
        }
    }

    internal static async Task<bool> IsCurrent(NpgsqlConnection db, Guid connectionId, string provider, CancellationToken ct) =>
        await db.One("""
            SELECT a.provider FROM studio_oauth_apps a JOIN studio_oauth_grants g ON g.app_revision=a.revision
            WHERE g.connection_id=@p0 AND a.provider=@p1 AND NOT g.reauthorize FOR SHARE OF a,g
            """, row => row.GetString(0), ct, connectionId, provider) is not null;

    private static async Task<Dictionary<string, App>> GetApps(NpgsqlConnection db, CancellationToken ct) =>
        (await db.Query($"SELECT {AppFields} FROM studio_oauth_apps", ReadApp, ct)).ToDictionary(app => app.Provider);

    private static Task<App?> GetApp(NpgsqlConnection db, string provider, CancellationToken ct, bool lockRow = false) =>
        db.One($"SELECT {AppFields} FROM studio_oauth_apps WHERE provider=@p0{(lockRow ? " FOR SHARE" : "")}", ReadApp, ct, provider);

    private static App ReadApp(NpgsqlDataReader row) => new(row.GetString(0), row.GetGuid(1), row.GetString(2),
        row.GetFieldValue<byte[]>(3), row.GetString(4), row.OptionalId(5), row.OptionalString(6));

    private static AppView View(HttpRequest request, string provider, App? app)
    {
        var redirect = DefaultRedirect(request, provider);
        var reason = app is null ? "A Studio administrator needs to register this browser app." :
            app.RedirectUri != redirect ? "Open Studio at the origin registered for this provider." : null;
        return new AppView(provider, reason is null, app?.ClientId, app?.TenantId, app?.RedirectUri ?? redirect, reason);
    }

    internal static string DefaultRedirect(HttpRequest request, string provider) =>
        new Uri($"{request.Scheme}://{request.Host.ToUriComponent()}{Callback}{provider}").AbsoluteUri;
    private static IResult Return(Guid project, bool ok) => Results.Redirect($"/?project={project:D}&view=connections&oauth={(ok ? "linked" : "failed")}");
    private static string CookieName(string provider) => "studio.oauth." + provider;
    private static CookieOptions ProofCookie(HttpRequest request) => new()
    {
        HttpOnly = true, Secure = request.IsHttps, SameSite = SameSiteMode.Lax, Path = Callback
    };
    private static string? SingleQuery(HttpRequest request, string key, int max) =>
        request.Query.TryGetValue(key, out var values) && values.Count == 1 ? Scalar(values[0], max) : null;
    private static string? Scalar(string? value, int max) => value is { Length: > 0 } && value.Length <= max &&
        !value.Any(ch => char.IsWhiteSpace(ch) || char.IsControl(ch)) ? value : null;
    internal static string RandomToken() => WebEncoders.Base64UrlEncode(RandomNumberGenerator.GetBytes(32));
    internal static byte[] Digest(string token) => SHA256.HashData(Encoding.UTF8.GetBytes(token));
    internal static string SecretContext(string provider) => "oauth-app:" + provider;
    private static string VerifierContext(byte[] state) => "oauth-state:" + Convert.ToHexString(state);
    private static string AccessContext(Guid project, Guid connection) => $"oauth-access:{project}/{connection}";
    private static string RefreshContext(Guid project, Guid connection) => $"oauth-refresh:{project}/{connection}";

    internal sealed record App(string Provider, Guid Revision, string ClientId, byte[] Secret, string RedirectUri, Guid? TenantId,
        string? GitHubSlug = null);
    internal sealed record AppSetup(string? ClientId, string? ClientSecret, string? RedirectUri, Guid? TenantId);
    internal sealed record AppView(string Provider, bool Configured, string? ClientId, Guid? TenantId, string RedirectUri, string? Reason);
    internal sealed record ProviderView(string Provider, bool Configured, string? Reason,
        [property: System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
        string? InstallUrl = null);
    internal sealed record StartLogin(string? Scope);
    internal sealed record Login(string AuthorizationUrl);
    private sealed record Attempt(Guid Project, Guid Actor, byte[] Session, bool Shared, byte[] Verifier);
    private sealed record Grant(byte[] Access, byte[] Refresh, DateTime Expires, bool Reauthorize);
}
