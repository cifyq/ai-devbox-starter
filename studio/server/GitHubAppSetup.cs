using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Microsoft.AspNetCore.WebUtilities;
using Npgsql;

namespace Studio.Server;

internal static partial class GitHubAppSetup
{
    private const string SourceChanged = "Proje kaynağı değişti. Sayfayı yenileyip GitHub App bağlantısını tekrar deneyin.";
    private const string InvalidSetup = "GitHub App kurulum isteği kullanılmış, iptal edilmiş veya süresi dolmuş. Kurulumu yeniden başlatın.";
    private const string ConversionFailed = "GitHub App kaydı doğrulanamadı. GitHub ayarlarını kontrol edip kurulumu yeniden başlatın.";

    internal static void Map(RouteGroupBuilder project)
    {
        var app = project.MapGroup("/github-source/app");
        app.MapGet("", Get);
        app.MapPost("/start", Start).RequireRateLimiting(GitHubSource.ClientName);
        app.MapPost("/convert", Convert).RequireRateLimiting(GitHubSource.ClientName);
        app.MapPost("/finish", Finish).RequireRateLimiting(GitHubSource.ClientName);
        app.MapPost("/reset", Reset).RequireRateLimiting(GitHubSource.ClientName);
    }

    // Setup and connection deletion take this lock after locking membership. GitHub I/O runs outside it.
    internal static Task Lock(NpgsqlConnection db, Guid projectId, Guid ownerId, CancellationToken ct) =>
        db.Execute("SELECT pg_advisory_xact_lock(hashtextextended(@p0::text,812115244229011013))",
            ct, $"{projectId:D}/{ownerId:D}");

    private static async Task<InstallLink> Get(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        var source = project.Source.Deserialize<SourceSpec>(Api.JsonOptions);
        string? repository;
        try
        {
            repository = source is { Kind: "git", Location: not null } ? GitHubSource.Repository(source.Location).ToLowerInvariant() : null;
        }
        catch (ApiError error) when (error.Status == 400)
        {
            repository = null;
        }
        var link = repository is null ? null : await GetInstallLink(db, projectId, actor.Id, repository, ct);
        await tx.CommitAsync(ct);
        return link ?? new InstallLink(null);
    }

    private static async Task<IResult> Start(Guid projectId, StartRequest body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        if (body.OwnerType is not ("personal" or "organization"))
            throw ApiError.BadRequest("GitHub deposunun kişisel hesaba mı yoksa kuruluşa mı ait olduğunu seçin.");
        var (source, repository) = Approve(body.Source, settings);
        var origin = CallbackOrigin(ctx.Request);
        var actor = ctx.User();
        var state = WebEncoders.Base64UrlEncode(RandomNumberGenerator.GetBytes(32));

        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        RequireSource(project, source);
        await Lock(db, projectId, actor.Id, ct);
        var existing = await GetInstallLink(db, projectId, actor.Id, repository, ct);
        if (existing is not null)
        {
            await tx.CommitAsync(ct);
            return Results.Ok(existing);
        }

        var reserved = await db.Execute("""
            INSERT INTO studio_github_app_setups(project_id,owner_id,source,owner_type,state_hash,expires_at)
            VALUES(@p0,@p1,@p2::jsonb,@p3,@p4,clock_timestamp() + interval '15 minutes')
            ON CONFLICT(project_id,owner_id) DO UPDATE SET source=excluded.source,owner_type=excluded.owner_type,
                state_hash=excluded.state_hash,expires_at=excluded.expires_at,lease_id=NULL,lease_expires_at=NULL
            WHERE studio_github_app_setups.lease_expires_at IS NULL OR studio_github_app_setups.lease_expires_at <= clock_timestamp()
            """, ct, projectId, actor.Id, project.Source.ToJsonString(), body.OwnerType, HashState(state));
        if (reserved != 1)
            throw ApiError.Conflict("GitHub App kaydı işleniyor. Biraz bekleyip sayfayı yenileyin.");
        await tx.CommitAsync(ct);

        var owner = RepositoryOwner(repository);
        var path = body.OwnerType == "personal" ? "settings/apps/new" : $"organizations/{owner}/settings/apps/new";
        return Results.Ok(new
        {
            action = $"https://github.com/{path}?state={state}",
            manifest = new
            {
                name = $"Devbox Studio {Guid.NewGuid():N}"[..30],
                url = $"https://github.com/{repository}",
                redirect_url = $"{origin}github-app/return/{projectId:D}",
                setup_url = $"{origin}github-app/installed/{projectId:D}",
                setup_on_update = true,
                request_oauth_on_install = false,
                @public = false,
                hook_attributes = new { url = "https://example.com/github/webhook", active = false },
                default_events = Array.Empty<string>(),
                default_permissions = new { contents = "read" },
            },
        });
    }

    private static async Task<InstallLink> Convert(Guid projectId, ConvertRequest body, HttpContext ctx, Store store, Settings settings,
        IHttpClientFactory clients, IHostApplicationLifetime host, CancellationToken ct)
    {
        if (body.State is not { Length: 43 } || !CallbackParameter().IsMatch(body.State) ||
            body.Code is not { Length: > 0 and <= 256 } || !CallbackParameter().IsMatch(body.Code))
            throw ApiError.BadRequest(InvalidSetup);

        var actor = ctx.User();
        var claim = await Claim(store, settings, projectId, actor, body.State, ct);
        try
        {
            // Once a one-time code can be redeemed, let the server finish saving it even if the browser goes away.
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(host.ApplicationStopping);
            deadline.CancelAfter(TimeSpan.FromSeconds(30));
            var work = deadline.Token;
            using var client = clients.CreateClient(GitHubSource.ClientName);
            var app = await ConvertManifest(client, claim, body.Code, work);
            var encrypted = settings.Encrypt(app.Pem!, GitHubAppTokens.KeyContext(projectId, claim.Id));
            await using var db = await store.Open(work);
            await using var tx = await db.BeginTransactionAsync(work);
            var project = await Projects.Require(db, projectId, actor, work, lockSource: true);
            RequireSource(project, claim.Source);
            await Lock(db, projectId, actor.Id, work);
            var claimed = await db.Execute("""
                DELETE FROM studio_github_app_setups WHERE project_id=@p0 AND owner_id=@p1
                    AND lease_id=@p2 AND lease_expires_at>clock_timestamp()
                """, work, projectId, actor.Id, claim.Id);
            if (claimed != 1)
                throw ApiError.Conflict(InvalidSetup);
            await db.Execute("""
                INSERT INTO studio_github_apps(id,project_id,owner_id,repository,app_id,slug,private_key)
                VALUES(@p0,@p1,@p2,@p3,@p4,@p5,@p6)
                """, work, claim.Id, projectId, actor.Id, claim.Repository, app.Id, app.Slug, encrypted);
            await tx.CommitAsync(work);
            return new InstallLink(Installer(app.Slug!), CanReset: true);
        }
        catch (ApiError)
        {
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(host.ApplicationStopping);
            deadline.CancelAfter(TimeSpan.FromSeconds(5));
            await using var db = await store.Open(deadline.Token);
            await db.Execute("DELETE FROM studio_github_app_setups WHERE project_id=@p0 AND owner_id=@p1 AND lease_id=@p2",
                deadline.Token, projectId, actor.Id, claim.Id);
            throw;
        }
    }

    private static async Task<SetupClaim> Claim(Store store, Settings settings, Guid projectId, User actor, string state, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        var (source, repository) = Approve(project.Source.Deserialize<SourceSpec>(Api.JsonOptions), settings);
        await Lock(db, projectId, actor.Id, ct);
        var claimId = Guid.NewGuid();
        var claim = await db.One("""
            UPDATE studio_github_app_setups SET lease_id=@p4,lease_expires_at=clock_timestamp() + interval '1 minute'
            WHERE project_id=@p0 AND owner_id=@p1 AND source=@p2::jsonb AND state_hash=@p3
                AND lease_id IS NULL AND expires_at>clock_timestamp()
            RETURNING owner_type
            """, row => new SetupClaim(claimId, source, repository, row.GetString(0)), ct,
            projectId, actor.Id, project.Source.ToJsonString(), HashState(state), claimId) ?? throw ApiError.Conflict(InvalidSetup);
        await tx.CommitAsync(ct);
        return claim;
    }

    private static async Task<ConvertedApp> ConvertManifest(HttpClient client, SetupClaim claim, string code, CancellationToken ct)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(12));
        var probe = deadline.Token;
        ConvertedApp? app;
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, $"app-manifests/{code}/conversions");
            request.Headers.Accept.ParseAdd("application/vnd.github+json");
            using var response = await client.SendAsync(request, probe);
            if (response.StatusCode is HttpStatusCode.NotFound or HttpStatusCode.UnprocessableEntity)
                throw ApiError.BadRequest(ConversionFailed);
            if (GitHubSource.IsRateLimited(response))
                throw new ApiError(429, "GitHub istek sınırına ulaşıldı. Biraz bekleyip kurulumu yeniden başlatın.");
            if (response.StatusCode != HttpStatusCode.Created)
                throw new ApiError(502, ConversionFailed);
            app = await response.Content.ReadFromJsonAsync<ConvertedApp>(cancellationToken: probe);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, ConversionFailed);
        }
        catch (HttpRequestException)
        {
            throw new ApiError(502, ConversionFailed);
        }
        catch (JsonException)
        {
            throw new ApiError(502, ConversionFailed);
        }

        if (app is null)
            throw new ApiError(502, ConversionFailed);
        var ownerType = claim.OwnerType == "personal" ? "User" : "Organization";
        if (app.Owner?.Type != ownerType || !string.Equals(app.Owner.Login, RepositoryOwner(claim.Repository), StringComparison.OrdinalIgnoreCase))
            throw ApiError.BadRequest("GitHub App, kayıtlı deponun sahibi olan GitHub hesabında oluşturulmalıdır.");
        if (app.Id <= 0 || app.Slug is null || !Slug().IsMatch(app.Slug) || app.Pem is not { Length: > 0 and <= 65536 } ||
            app.Public == true || app.Events is { Length: > 0 } ||
            app.Permissions is null || !app.Permissions.TryGetValue("contents", out var contents) || contents != "read" ||
            app.Permissions.Any(pair => pair.Key is not ("contents" or "metadata") || pair.Value != "read"))
            throw new ApiError(502, ConversionFailed);

        try
        {
            using var rsa = RSA.Create();
            rsa.ImportFromPem(app.Pem);
            // Signing verifies the returned PEM actually contains a usable private key.
            rsa.SignData(ReadOnlySpan<byte>.Empty, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
            return app;
        }
        catch (Exception error) when (error is ArgumentException or CryptographicException)
        {
            throw new ApiError(502, ConversionFailed);
        }
    }

    private static async Task<VerifiedSource> Finish(Guid projectId, FinishRequest body, HttpContext ctx, Store store, Settings settings,
        IHttpClientFactory clients, CancellationToken ct)
    {
        var (source, repository) = Approve(body.Source, settings);
        var actor = ctx.User();
        var app = await Snapshot(store, projectId, actor, source, repository, ct);
        var pem = settings.Decrypt(app.PrivateKey, GitHubAppTokens.KeyContext(projectId, app.Id));
        using var client = clients.CreateClient(GitHubSource.ClientName);
        var installationId = await GitHubAppTokens.FindInstallation(client, app.AppId, pem, repository, ct);
        var token = await GitHubAppTokens.Mint(client, app.AppId, pem, installationId, repository, ct);
        var proof = await GitHubSource.CheckRepository(client, repository, source.Ref, token, ct);

        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        RequireSource(project, source);
        await Lock(db, projectId, actor.Id, ct);
        var current = await ReadRegistration(db, projectId, actor.Id, repository, ct);
        if (current?.Id != app.Id || current.InstallationId != app.InstallationId && current.InstallationId != installationId)
            throw ApiError.Conflict("GitHub App bağlantısı değişti. Depo erişimini tekrar sınayın.");

        var connectionId = current.ConnectionId ?? Guid.NewGuid();
        if (current.ConnectionId is null)
        {
            var name = $"GitHub App {repository[..Math.Min(repository.Length, 65)]} ({app.Id:N})";
            await db.Execute("""
                INSERT INTO studio_connections(id,project_id,owner_id,name,provider,auth_mode,secret)
                VALUES(@p0,@p1,@p2,@p3,'github','github_app',''::bytea)
                """, ct, connectionId, projectId, actor.Id, name);
        }
        if (current.InstallationId != installationId)
        {
            await db.Execute("UPDATE studio_github_apps SET connection_id=@p0,installation_id=@p1 WHERE id=@p2",
                ct, connectionId, installationId, app.Id);
        }
        await db.Execute("""
            INSERT INTO studio_github_source_choices(project_id,user_id,source,connection_id)
            VALUES (@p0,@p1,@p2::jsonb,@p3)
            ON CONFLICT (project_id,user_id) DO UPDATE SET source=excluded.source,connection_id=excluded.connection_id
            """, ct, projectId, actor.Id, project.Source.ToJsonString(), connectionId);
        await tx.CommitAsync(ct);
        return new VerifiedSource(proof.Repository, proof.Revision, connectionId);
    }

    private static async Task<IResult> Reset(Guid projectId, ResetRequest body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        var (source, repository) = Approve(body.Source, settings);
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        RequireSource(project, source);
        await Lock(db, projectId, actor.Id, ct);
        var link = await GetInstallLink(db, projectId, actor.Id, repository, ct);
        if (link?.CanReset != true || link.InstallUrl != body.InstallUrl)
            throw ApiError.Conflict("Yalnızca bu depoda doğrulanmamış güncel GitHub App kurulumu sıfırlanabilir.");
        await db.Execute("""
            DELETE FROM studio_github_apps WHERE project_id=@p0 AND owner_id=@p1 AND repository=@p2 AND connection_id IS NULL
            """, ct, projectId, actor.Id, repository);
        await tx.CommitAsync(ct);
        return Results.NoContent();
    }

    private static async Task<Registration> Snapshot(Store store, Guid projectId, User actor, SourceSpec source, string repository, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        RequireSource(project, source);
        var app = await ReadRegistration(db, projectId, actor.Id, repository, ct)
            ?? throw ApiError.BadRequest("Önce bu depo için GitHub App kurulumunu başlatın.");
        await tx.CommitAsync(ct);
        return app;
    }

    private static Task<Registration?> ReadRegistration(NpgsqlConnection db, Guid projectId, Guid ownerId, string repository, CancellationToken ct) =>
        db.One("""
            SELECT id,app_id,private_key,installation_id,connection_id FROM studio_github_apps
            WHERE project_id=@p0 AND owner_id=@p1 AND repository=@p2
            """, row => new Registration(row.GetGuid(0), row.GetInt64(1), row.GetFieldValue<byte[]>(2),
            row.IsDBNull(3) ? null : row.GetInt64(3), row.OptionalId(4)), ct, projectId, ownerId, repository);

    private static Task<InstallLink?> GetInstallLink(NpgsqlConnection db, Guid projectId, Guid ownerId, string repository, CancellationToken ct) =>
        db.One("""
            SELECT slug,connection_id FROM studio_github_apps WHERE project_id=@p0 AND owner_id=@p1 AND repository=@p2
            """, row => new InstallLink(Installer(row.GetString(0)), CanReset: row.IsDBNull(1)), ct, projectId, ownerId, repository);

    private static (SourceSpec Source, string Repository) Approve(SourceSpec? source, Settings settings)
    {
        if (source?.Kind != "git")
            throw ApiError.BadRequest("GitHub App bağlamak için bir GitHub deposu kaydedin.");
        var approved = settings.Approve(source);
        return (approved, GitHubSource.Repository(approved.Location!).ToLowerInvariant());
    }

    private static void RequireSource(Projects.Project project, SourceSpec source)
    {
        if (project.Source.Deserialize<SourceSpec>(Api.JsonOptions) != source)
            throw ApiError.Conflict(SourceChanged);
    }

    internal static string CallbackOrigin(HttpRequest request)
    {
        if (!Uri.TryCreate($"{request.Scheme}://{request.Host.ToUriComponent()}/", UriKind.Absolute, out var origin) ||
            origin.UserInfo.Length != 0 || origin.PathAndQuery != "/" || origin.Fragment.Length != 0 ||
            !(origin.Scheme == "https" || origin.Scheme == "http" && origin.IsLoopback))
            throw ApiError.BadRequest("GitHub App kurulumunu Studio’nun HTTPS adresinden veya yerel loopback adresinden başlatın.");
        return origin.AbsoluteUri;
    }

    private static byte[] HashState(string state) => SHA256.HashData(Encoding.ASCII.GetBytes(state));
    private static string RepositoryOwner(string repository) => repository[..repository.IndexOf('/')];
    internal static string Installer(string slug) => $"https://github.com/apps/{slug}/installations/new";

    [GeneratedRegex(@"\A[A-Za-z0-9_-]+\z", RegexOptions.CultureInvariant)]
    internal static partial Regex CallbackParameter();

    [GeneratedRegex(@"\A[a-z0-9][a-z0-9-]{0,99}\z", RegexOptions.CultureInvariant)]
    internal static partial Regex Slug();

    private sealed record StartRequest(SourceSpec? Source, string? OwnerType);
    private sealed record ConvertRequest(string? State, string? Code);
    private sealed record FinishRequest(SourceSpec? Source);
    private sealed record ResetRequest(SourceSpec? Source, string? InstallUrl);
    private sealed record InstallLink(string? InstallUrl,
        [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingDefault)] bool CanReset = false);
    private sealed record VerifiedSource(string Repository, string Revision, Guid ConnectionId);
    private sealed record SetupClaim(Guid Id, SourceSpec Source, string Repository, string OwnerType);
    private sealed record Owner(string? Login, string? Type);
    private sealed record ConvertedApp(long Id, string? Slug, string? Pem, Owner? Owner, bool? Public, string[]? Events,
        Dictionary<string, string>? Permissions);
    private sealed record Registration(Guid Id, long AppId, byte[] PrivateKey, long? InstallationId, Guid? ConnectionId);
}
