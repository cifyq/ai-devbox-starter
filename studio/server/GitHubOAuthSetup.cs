using System.Net;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Npgsql;

namespace Studio.Server;

internal static partial class GitHubOAuthSetup
{
    private const string InvalidSetup = "GitHub App setup has expired or was already used. Start setup again from Studio.";
    private const string AlreadyConfigured = "A GitHub browser app is already registered for this Studio instance.";
    private const string ConversionFailed = "GitHub did not confirm the app registration. Check its permissions and start setup again.";
    private static readonly Dictionary<string, string> Permissions = new(StringComparer.Ordinal)
    {
        ["contents"] = "write", ["pull_requests"] = "write", ["metadata"] = "read", ["repository_hooks"] = "write"
    };

    internal static void Map(RouteGroupBuilder authenticated)
    {
        var route = authenticated.MapGroup(ExternalResources.Route + "/github/setup").RequireRateLimiting(IntegrationOAuth.ClientName);
        route.MapPost("/start", Start);
        route.MapPost("/complete", Complete);
    }

    private static async Task<IResult> Start(Guid projectId, StartRequest body, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = RequireAdmin(ctx);
        if (body.OwnerType is not ("personal" or "organization") ||
            (body.OwnerType == "organization" ? body.Organization is not { } org || !AccountName().IsMatch(org) : body.Organization is not null))
            throw ApiError.BadRequest("Choose a personal GitHub account or enter a GitHub organization name.");
        var origin = GitHubAppSetup.CallbackOrigin(ctx.Request);
        var session = Accounts.SessionDigest(ctx) ?? throw ApiError.Unauthorized();
        var state = IntegrationOAuth.RandomToken();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct);
        await RequireUnconfigured(db, ct);
        await db.Execute("DELETE FROM studio_github_oauth_setups WHERE expires_at<=now()", ct);
        await db.Execute("""
            INSERT INTO studio_github_oauth_setups(state_hash,project_id,user_id,session_hash,origin,organization,expires_at)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5,now()+interval '15 minutes')
            ON CONFLICT(session_hash,project_id) DO UPDATE SET state_hash=excluded.state_hash,origin=excluded.origin,
                organization=excluded.organization,expires_at=excluded.expires_at
            """, ct, IntegrationOAuth.Digest(state), projectId, actor.Id, session, origin, body.Organization);
        await tx.CommitAsync(ct);

        var path = body.Organization is null ? "settings/apps/new" : $"organizations/{body.Organization}/settings/apps/new";
        return Results.Ok(new
        {
            action = $"https://github.com/{path}?state={state}",
            manifest = new
            {
                name = $"Devbox Studio {Guid.NewGuid():N}"[..30],
                url = origin,
                redirect_url = $"{origin}github-connect/return/{projectId:D}",
                callback_urls = new[] { IntegrationOAuth.DefaultRedirect(ctx.Request, "github") },
                setup_url = $"{origin}github-connect/installed",
                setup_on_update = true,
                request_oauth_on_install = false,
                @public = false,
                hook_attributes = new { url = origin, active = false },
                default_events = Array.Empty<string>(),
                default_permissions = Permissions,
            }
        });
    }

    private static async Task<InstallLink> Complete(Guid projectId, CompleteRequest body, HttpContext ctx, Store store, Settings settings,
        IHttpClientFactory clients, IHostApplicationLifetime host, CancellationToken ct)
    {
        var actor = RequireAdmin(ctx);
        if (body.State is not { Length: 43 } state || !GitHubAppSetup.CallbackParameter().IsMatch(state) ||
            body.Code is not { Length: > 0 and <= 256 } code || !GitHubAppSetup.CallbackParameter().IsMatch(code))
            throw ApiError.BadRequest(InvalidSetup);
        var origin = GitHubAppSetup.CallbackOrigin(ctx.Request);
        var session = Accounts.SessionDigest(ctx) ?? throw ApiError.Unauthorized();
        Setup claimed;
        await using (var db = await store.Open(ct))
        await using (var tx = await db.BeginTransactionAsync(ct))
        {
            await RequireActiveAdmin(db, projectId, actor.Id, session, ct);
            await RequireUnconfigured(db, ct);
            claimed = await db.One("""
                DELETE FROM studio_github_oauth_setups WHERE state_hash=@p0 AND project_id=@p1 AND user_id=@p2 AND session_hash=@p3
                    AND origin=@p4 AND expires_at>now() RETURNING organization
                """, row => new Setup(row.OptionalString(0)), ct, IntegrationOAuth.Digest(state), projectId, actor.Id, session, origin)
                ?? throw ApiError.Conflict(InvalidSetup);
            await tx.CommitAsync(ct);
        }

        // A disconnect after GitHub consumes the one-time code must not interrupt saving its registration.
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(host.ApplicationStopping);
        deadline.CancelAfter(TimeSpan.FromSeconds(25));
        var work = deadline.Token;
        using var client = clients.CreateClient(IntegrationOAuth.ClientName);
        var app = await ConvertManifest(client, code, claimed.Organization, origin, work);
        var encrypted = settings.Encrypt(app.ClientSecret!, IntegrationOAuth.SecretContext("github"));
        await using var writer = await store.Open(work);
        await using var final = await writer.BeginTransactionAsync(work);
        await RequireActiveAdmin(writer, projectId, actor.Id, session, work);
        var created = await writer.Execute("""
            INSERT INTO studio_oauth_apps(provider,revision,client_id,client_secret,redirect_uri,github_slug)
            VALUES('github',@p0,@p1,@p2,@p3,@p4) ON CONFLICT(provider) DO NOTHING
            """, work, Guid.NewGuid(), app.ClientId, encrypted, IntegrationOAuth.DefaultRedirect(ctx.Request, "github"), app.Slug);
        if (created != 1)
            throw ApiError.Conflict(AlreadyConfigured);
        await final.CommitAsync(work);
        return new InstallLink(GitHubAppSetup.Installer(app.Slug!));
    }

    private static async Task<ConvertedApp> ConvertManifest(HttpClient client, string code, string? organization, string origin,
        CancellationToken ct)
    {
        ConvertedApp? app;
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, $"https://api.github.com/app-manifests/{code}/conversions");
            request.Headers.Accept.ParseAdd("application/vnd.github+json");
            using var response = await client.SendAsync(request, ct);
            if (response.StatusCode is HttpStatusCode.NotFound or HttpStatusCode.UnprocessableEntity)
                throw ApiError.BadRequest(ConversionFailed);
            if (GitHubSource.IsRateLimited(response))
                throw new ApiError(429, ConversionFailed);
            if (response.StatusCode != HttpStatusCode.Created)
                throw new ApiError(502, ConversionFailed);
            app = await response.Content.ReadFromJsonAsync<ConvertedApp>(cancellationToken: ct);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, ConversionFailed);
        }
        catch (Exception error) when (error is HttpRequestException or IOException or JsonException)
        {
            throw new ApiError(502, ConversionFailed);
        }

        if (app?.Owner?.Login is not { } login || !AccountName().IsMatch(login) ||
            app.Owner.Type != (organization is null ? "User" : "Organization") ||
            organization is not null && !string.Equals(login, organization, StringComparison.OrdinalIgnoreCase))
            throw ApiError.BadRequest("GitHub returned an app owned by a different account. Choose the intended account when creating the app.");
        if (app.Id <= 0 || app.Slug is not { } slug || !GitHubAppSetup.Slug().IsMatch(slug) ||
            !Uri.TryCreate(app.ExternalUrl, UriKind.Absolute, out var homepage) || homepage.AbsoluteUri != origin ||
            app.Public == true || app.Events is { Length: > 0 } || app.Permissions is null ||
            app.Permissions.Count != Permissions.Count || Permissions.Any(pair => app.Permissions.GetValueOrDefault(pair.Key) != pair.Value) ||
            app.ClientId is not { Length: > 0 and <= 200 } clientId || !AppCredential().IsMatch(clientId) ||
            app.ClientSecret is not { Length: > 0 and <= 4096 } secret || !AppCredential().IsMatch(secret))
            throw new ApiError(502, ConversionFailed);
        return app;
    }

    private static User RequireAdmin(HttpContext ctx) => ctx.User() is { IsAdmin: true } actor ? actor :
        throw ApiError.Forbidden("A Studio administrator registers browser apps.");

    private static async Task RequireActiveAdmin(NpgsqlConnection db, Guid project, Guid actor, byte[] session, CancellationToken ct)
    {
        if (await db.One("""
            SELECT u.username FROM studio_users u JOIN studio_sessions s ON s.user_id=u.id
            JOIN studio_members m ON m.user_id=u.id WHERE m.project_id=@p0 AND u.id=@p1 AND u.is_admin
                AND s.token_hash=@p2 AND s.expires_at>now() FOR SHARE OF u,s,m
            """, row => row.GetString(0), ct, project, actor, session) is null)
            throw ApiError.Forbidden("The administrator's Studio session or project access is no longer active.");
    }

    private static async Task RequireUnconfigured(NpgsqlConnection db, CancellationToken ct)
    {
        if (await db.One("SELECT provider FROM studio_oauth_apps WHERE provider='github'", row => row.GetString(0), ct) is not null)
            throw ApiError.Conflict(AlreadyConfigured);
    }

    [GeneratedRegex(@"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\z", RegexOptions.CultureInvariant)]
    private static partial Regex AccountName();

    [GeneratedRegex(@"\A[A-Za-z0-9._-]+\z", RegexOptions.CultureInvariant)]
    private static partial Regex AppCredential();

    private sealed record StartRequest(string? OwnerType, string? Organization);
    private sealed record CompleteRequest(string? State, string? Code);
    private sealed record Setup(string? Organization);
    private sealed record InstallLink(string InstallUrl);
    private sealed record Owner(string? Login, string? Type);
    private sealed record ConvertedApp(long Id, string? Slug, Owner? Owner, bool? Public, string[]? Events,
        Dictionary<string, string>? Permissions, [property: JsonPropertyName("external_url")] string? ExternalUrl,
        [property: JsonPropertyName("client_id")] string? ClientId, [property: JsonPropertyName("client_secret")] string? ClientSecret);
}
