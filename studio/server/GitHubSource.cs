using System.Net;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Npgsql;

namespace Studio.Server;

internal static partial class GitHubSource
{
    internal const string ClientName = "github-source";
    private const string CanonicalUrl = "GitHub için https://github.com/sahip/depo.git biçiminde depo adresi kullanın.";
    private const string Unavailable = "GitHub yanıt vermedi. Ağ bağlantısını kontrol edip tekrar deneyin.";
    private const string SourceChanged = "Proje kaynağı değişti. Sayfayı yenileyip depo erişimini tekrar sınayın.";
    internal const string InvalidCredential = "GitHub bağlantısı kullanılamıyor. Bu depo için bir okuma bağlantısı seçin veya GitHub Uygulamasını yeniden bağlayın.";
    private const string CredentialChanged = "GitHub bağlantısı değişti veya kaldırıldı. Depo erişimini tekrar sınayın.";

    public static void Configure(IServiceCollection services)
    {
        services.AddHttpClient(ClientName, client =>
        {
            client.BaseAddress = new Uri("https://api.github.com/");
            client.Timeout = Timeout.InfiniteTimeSpan;
            client.MaxResponseContentBufferSize = 256 * 1024;
            client.DefaultRequestHeaders.UserAgent.ParseAdd("Devbox-Studio");
            client.DefaultRequestHeaders.Add("X-GitHub-Api-Version", "2026-03-10");
        })
            .ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler
            {
                ConnectTimeout = TimeSpan.FromSeconds(5),
                AllowAutoRedirect = false,
                UseCookies = false,
            })
            .RemoveAllLoggers();
    }

    public static void Map(RouteGroupBuilder project)
    {
        var source = project.MapGroup("/github-source");
        source.MapGet("", Get);
        source.MapPost("/check", Check).RequireRateLimiting(ClientName);
        source.MapPut("", Save).RequireRateLimiting(ClientName);
    }

    private static async Task<Choice> Get(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        var id = await SavedConnection(db, projectId, actor.Id, project.Source, ct);
        await tx.CommitAsync(ct);
        return new Choice(project.Source, id);
    }

    internal static async Task<Guid?> SavedConnection(NpgsqlConnection db, Guid projectId, Guid userId, JsonObject source, CancellationToken ct)
    {
        var choice = await db.One("""
            SELECT c.id FROM studio_github_source_choices s
            JOIN studio_connections c ON c.id=s.connection_id AND c.project_id=s.project_id
            JOIN studio_members m ON m.project_id=s.project_id AND m.user_id=s.user_id
            WHERE s.project_id=@p0 AND s.user_id=@p1 AND s.source=@p2::jsonb
                AND c.provider='github' AND c.endpoint IS NULL
                AND ((c.auth_mode='key' AND (c.owner_id IS NULL OR c.owner_id=s.user_id))
                    OR (c.auth_mode='github_app' AND c.owner_id=s.user_id))
            """, row => new SavedId(row.GetGuid(0)), ct, projectId, userId, source.ToJsonString());
        return choice?.Id;
    }

    internal static async Task<Guid?> MatchingApp(NpgsqlConnection db, Guid projectId, Guid userId, string repository, CancellationToken ct)
    {
        var ids = await db.Query("""
            SELECT c.id FROM studio_github_apps a
            JOIN studio_connections c ON (c.project_id,c.owner_id,c.id)=(a.project_id,a.owner_id,a.connection_id)
            WHERE a.project_id=@p0 AND a.owner_id=@p1 AND a.repository=@p2 AND a.installation_id IS NOT NULL
                AND c.provider='github' AND c.auth_mode='github_app' AND c.endpoint IS NULL
            LIMIT 2
            """, row => row.GetGuid(0), ct, projectId, userId, repository.ToLowerInvariant());
        return ids.Count == 1 ? ids[0] : null;
    }

    private static Task<Verification> Check(Guid projectId, VerifyRequest body, HttpContext ctx, Store store,
        Settings settings, IHttpClientFactory clients, CancellationToken ct) =>
        Verify(projectId, body, ctx.User(), store, settings, clients, save: false, ct);

    private static Task<Verification> Save(Guid projectId, VerifyRequest body, HttpContext ctx, Store store,
        Settings settings, IHttpClientFactory clients, CancellationToken ct) =>
        Verify(projectId, body, ctx.User(), store, settings, clients, save: true, ct);

    private static async Task<Verification> Verify(Guid projectId, VerifyRequest body, User actor, Store store,
        Settings settings, IHttpClientFactory clients, bool save, CancellationToken ct)
    {
        if (body.Source?.Kind != "git")
            throw ApiError.BadRequest(CanonicalUrl);
        var source = settings.Approve(body.Source);
        var repository = Repository(source.Location!);
        var conn = await Snapshot(store, projectId, actor, source, repository, body.ConnectionId, ct);
        using var client = clients.CreateClient(ClientName);
        var token = conn is null ? null : await CheckoutToken(conn, projectId, body.ConnectionId!.Value, repository, settings, client, ct);
        var result = await CheckRepository(client, repository, source.Ref, token, ct);
        // Open a fresh transaction so membership, source and key are checked again after the GitHub request.
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var current = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        RequireSameSource(current, source);
        if (body.ConnectionId is Guid id)
        {
            RequireSameConnection(conn!, await Connection(db, projectId, actor.Id, id, repository, ct, lockRows: true));
            if (save)
                await db.Execute("""
                    INSERT INTO studio_github_source_choices(project_id,user_id,source,connection_id)
                    VALUES (@p0,@p1,@p2::jsonb,@p3)
                    ON CONFLICT (project_id,user_id) DO UPDATE SET source=excluded.source,connection_id=excluded.connection_id
                    """, ct, projectId, actor.Id, current.Source.ToJsonString(), id);
        }
        else if (save)
            await db.Execute("DELETE FROM studio_github_source_choices WHERE project_id=@p0 AND user_id=@p1", ct, projectId, actor.Id);

        await tx.CommitAsync(ct);
        return result;
    }

    private static async Task<SourceCredential?> Snapshot(Store store, Guid projectId, User actor, SourceSpec source,
        string repository, Guid? id, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var current = await Projects.Require(db, projectId, actor, ct, lockSource: true);
        RequireSameSource(current, source);
        var key = id is { } selected
            ? await Connection(db, projectId, actor.Id, selected, repository, ct, lockRows: true) ?? throw ApiError.BadRequest(InvalidCredential)
            : null;
        await tx.CommitAsync(ct);
        return key;
    }

    private static void RequireSameSource(Projects.Project current, SourceSpec source)
    {
        if (current.Source.Deserialize<SourceSpec>(Api.JsonOptions) != source)
            throw ApiError.Conflict(SourceChanged);
    }

    internal static Task<SourceCredential?> Connection(NpgsqlConnection db, Guid projectId, Guid userId, Guid id,
        string? repository, CancellationToken ct, bool lockRows = false) => db.One($"""
        SELECT c.owner_id,CASE WHEN c.auth_mode='key' THEN c.secret END,a.id,a.app_id,a.installation_id,a.private_key,a.repository
        FROM studio_connections c
        JOIN studio_members m ON m.project_id=c.project_id AND m.user_id=@p2
        LEFT JOIN studio_github_apps a ON c.auth_mode='github_app' AND a.connection_id=c.id AND a.project_id=c.project_id
            AND a.owner_id=m.user_id AND (@p3::text IS NULL OR a.repository=@p3) AND a.installation_id IS NOT NULL
        WHERE c.project_id=@p0 AND c.id=@p1 AND c.provider='github' AND c.endpoint IS NULL
            AND ((c.auth_mode='key' AND (c.owner_id IS NULL OR c.owner_id=@p2))
                OR (c.auth_mode='github_app' AND c.owner_id=@p2 AND a.id IS NOT NULL))
        {(lockRows ? "FOR SHARE OF c" : "")}
        """, row =>
        {
            var app = row.IsDBNull(2) ? null : new AppIdentity(row.GetGuid(2), row.GetInt64(3), row.GetInt64(4), row.GetString(6));
            return new SourceCredential(row.OptionalId(0), app, row.GetFieldValue<byte[]>(app is null ? 1 : 5));
        }, ct, projectId, id, userId, repository?.ToLowerInvariant());

    internal static void RequireSameConnection(SourceCredential initial, SourceCredential? current)
    {
        if (current is null || current.OwnerId != initial.OwnerId || current.App != initial.App ||
            !current.EncryptedSecret.AsSpan().SequenceEqual(initial.EncryptedSecret))
            throw ApiError.Conflict(CredentialChanged);
    }

    internal static async Task<string> CheckoutToken(SourceCredential credential, Guid projectId, Guid connectionId, string repository,
        Settings settings, HttpClient client, CancellationToken ct)
    {
        if (credential.App is not { } app)
        {
            var token = settings.Decrypt(credential.EncryptedSecret, Connections.ConnectionContext(projectId, connectionId));
            if (!Token().IsMatch(token))
                throw ApiError.BadRequest("GitHub erişim anahtarının biçimini kontrol edin ve gerekirse yeni anahtar kaydedin.");
            return token;
        }

        string privateKey;
        try
        {
            privateKey = settings.Decrypt(credential.EncryptedSecret, GitHubAppTokens.KeyContext(projectId, app.RegistrationId));
        }
        catch (CryptographicException)
        {
            throw ApiError.BadRequest(InvalidCredential);
        }
        var installationId = await GitHubAppTokens.FindInstallation(client, app.AppId, privateKey, repository, ct);
        if (installationId != app.InstallationId)
            throw ApiError.BadRequest("GitHub Uygulamasının kurulumu değişti. Studio'da GitHub bağlantısını yeniden doğrulayın.");
        return await GitHubAppTokens.Mint(client, app.AppId, privateKey, installationId, repository, ct);
    }

    internal static string Repository(string location)
    {
        return TryRepository(location) ?? throw ApiError.BadRequest(CanonicalUrl);
    }

    internal static string? TryRepository(string? location)
    {
        if (!Uri.TryCreate(location, UriKind.Absolute, out var uri) || uri.Scheme != "https" || uri.IdnHost != "github.com" ||
            !uri.IsDefaultPort || uri.UserInfo.Length != 0 || uri.Query.Length != 0 || uri.Fragment.Length != 0)
            return null;
        var match = RepositoryPath().Match(uri.AbsolutePath);
        return match.Success && match.Groups[2].Value is not ("." or "..") ? $"{match.Groups[1].Value}/{match.Groups[2].Value}" : null;
    }

    internal static bool IsRepositoryName(string? fullName)
    {
        if (fullName is not { Length: > 0 and <= 140 })
            return false;
        var match = RepositoryPath().Match($"/{fullName}.git");
        return match.Success && match.Groups[2].Value is not ("." or "..") &&
            fullName == $"{match.Groups[1].Value}/{match.Groups[2].Value}";
    }

    internal static async Task<Verification> CheckRepository(HttpClient client, string repository, string? reference, string? token, CancellationToken ct)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(12));
        var probe = deadline.Token;
        try
        {
            var path = "repos/" + repository;
            using var metadata = await GetGitHub(client, path, "application/vnd.github+json", token, probe);
            if (metadata.StatusCode == HttpStatusCode.NotFound)
                throw ApiError.BadRequest(token is null
                    ? "GitHub depoyu herkese açık erişimle bulamadı. Adresi kontrol edin veya özel depo için bir GitHub bağlantısı seçin."
                    : "GitHub depoyu bu bağlantıya göstermedi. Depo adresini ve anahtarın depo erişimini kontrol edin.");
            if (!metadata.IsSuccessStatusCode)
                throw ProviderError(metadata);

            var repositoryInfo = await metadata.Content.ReadFromJsonAsync<RepositoryInfo>(cancellationToken: probe);
            if (repositoryInfo is null || !string.Equals(repositoryInfo.FullName, repository, StringComparison.OrdinalIgnoreCase) ||
                string.IsNullOrEmpty(repositoryInfo.DefaultBranch))
                throw new ApiError(502, "GitHub beklenen depo bilgilerini döndürmedi. Adresi kontrol edip tekrar deneyin.");

            var defaultRef = "heads/" + repositoryInfo.DefaultBranch;
            var revision = reference switch
            {
                null or "HEAD" => await ReadCommit(client, path, defaultRef, token, probe, allowMissing: false),
                _ when ObjectId().IsMatch(reference) => await ReadCommit(client, path, reference, token, probe),
                _ => await ReadNamedReference(client, path, reference, token, probe),
            };
            if (revision is null)
            {
                // A readable default branch distinguishes a missing ref from unavailable content.
                await ReadCommit(client, path, defaultRef, token, probe, allowMissing: false);
                throw ApiError.BadRequest("Belirtilen dal, etiket veya commit GitHub deposunda bulunamadı. Commit için tam SHA girin.");
            }
            if (reference is not null && ObjectId().IsMatch(reference) &&
                !string.Equals(reference, revision, StringComparison.OrdinalIgnoreCase))
                throw new ApiError(502, "GitHub geçerli bir commit kimliği döndürmedi. Depo erişimini tekrar sınayın.");
            return new Verification(repository, revision);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, Unavailable);
        }
        catch (HttpRequestException)
        {
            throw new ApiError(502, Unavailable);
        }
        catch (JsonException)
        {
            throw new ApiError(502, "GitHub beklenen depo bilgilerini döndürmedi. Tekrar deneyin.");
        }
    }

    private static async Task<string?> ReadNamedReference(HttpClient client, string path, string reference, string? token, CancellationToken ct)
    {
        // Git fetch expands literal refs in this order. Looking up each exact ref avoids
        // GitHub's commit endpoint silently resolving a shortened SHA that Git cannot fetch.
        foreach (var name in ReferenceNames(reference))
        {
            var refPath = path + "/git/ref/" + Uri.EscapeDataString(name["refs/".Length..]);
            using var reply = await GetGitHub(client, refPath, "application/vnd.github+json", token, ct);
            if (reply.StatusCode is HttpStatusCode.NotFound or HttpStatusCode.UnprocessableEntity)
                continue;
            if (!reply.IsSuccessStatusCode)
                throw await CommitError(reply, ct);

            var resolved = await reply.Content.ReadFromJsonAsync<ReferenceInfo>(cancellationToken: ct);
            if (resolved?.Name != name || resolved.Object?.Sha is not { } sha || !ObjectId().IsMatch(sha))
                throw new ApiError(502, "GitHub beklenen referans bilgisini döndürmedi. Depo erişimini tekrar sınayın.");
            return resolved.Object.Type switch
            {
                "commit" => sha,
                "tag" => await ReadCommit(client, path, name, token, ct),
                _ => throw ApiError.BadRequest("GitHub referansı bir commit göstermiyor. Bir dal, commit etiketi veya tam commit SHA girin."),
            };
        }
        return null;
    }

    private static IEnumerable<string> ReferenceNames(string reference)
    {
        if (reference.StartsWith("refs/", StringComparison.Ordinal))
            yield return reference;
        yield return "refs/" + reference;
        yield return "refs/tags/" + reference;
        yield return "refs/heads/" + reference;
        yield return "refs/remotes/" + reference;
        yield return "refs/remotes/" + reference + "/HEAD";
    }

    private static async Task<string?> ReadCommit(HttpClient client, string path, string reference, string? token, CancellationToken ct,
        bool allowMissing = true)
    {
        using var reply = await GetGitHub(client, path + "/commits/" + Uri.EscapeDataString(reference),
            "application/vnd.github.sha", token, ct);
        if (allowMissing && reply.StatusCode is HttpStatusCode.NotFound or HttpStatusCode.UnprocessableEntity)
            return null;
        if (!reply.IsSuccessStatusCode)
            throw await CommitError(reply, ct);

        var revision = (await reply.Content.ReadAsStringAsync(ct)).Trim();
        if (!ObjectId().IsMatch(revision))
            throw new ApiError(502, "GitHub geçerli bir commit kimliği döndürmedi. Depo erişimini tekrar sınayın.");
        return revision;
    }

    internal static async Task<HttpResponseMessage> GetGitHub(HttpClient client, string path, string accept, string? token, CancellationToken ct)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, path);
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue(accept));
        if (token is not null)
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        return await client.SendAsync(request, ct);
    }

    private static async Task<ApiError> CommitError(HttpResponseMessage response, CancellationToken ct)
    {
        if (response.StatusCode == HttpStatusCode.Conflict)
        {
            var body = await response.Content.ReadFromJsonAsync<ProviderMessage>(cancellationToken: ct);
            if (body?.Message == "Git Repository is empty.")
                return ApiError.BadRequest("GitHub deposu boş. Bir README veya ilk commit ekleyip tekrar sınayın.");
        }
        if (response.StatusCode is HttpStatusCode.NotFound or HttpStatusCode.UnprocessableEntity)
            return ApiError.BadRequest("GitHub depo içeriğini okuyamadı. Anahtarın Contents: Read-only iznini ve seçilen referansı kontrol edin.");
        return ProviderError(response);
    }

    internal static ApiError ProviderError(HttpResponseMessage response)
    {
        if (IsRateLimited(response))
            return RateLimitError();
        return response.StatusCode switch
        {
            HttpStatusCode.Unauthorized => ApiError.BadRequest("GitHub erişim anahtarı geçersiz veya süresi dolmuş. Yeni anahtar kaydedin."),
            HttpStatusCode.Forbidden => ApiError.BadRequest("GitHub erişimi reddetti. Anahtarın depo ve Contents okuma izinlerini kontrol edin."),
            HttpStatusCode.MovedPermanently or HttpStatusCode.Found or HttpStatusCode.TemporaryRedirect or HttpStatusCode.PermanentRedirect
                => ApiError.BadRequest("GitHub depo adresini yönlendirdi. Deponun güncel HTTPS adresini Proje ayarları bölümüne kaydedin."),
            _ => new ApiError(502, Unavailable),
        };
    }

    internal static bool IsRateLimited(HttpResponseMessage response) => response.StatusCode == HttpStatusCode.TooManyRequests ||
        response.StatusCode == HttpStatusCode.Forbidden && (response.Headers.RetryAfter is not null ||
            (response.Headers.TryGetValues("X-RateLimit-Remaining", out var remaining) && remaining.Contains("0")));

    internal static ApiError RateLimitError() => new(429, "GitHub istek sınırına ulaşıldı. Bir süre bekleyip tekrar deneyin.");

    [GeneratedRegex(@"\A/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?\z", RegexOptions.CultureInvariant | RegexOptions.IgnoreCase)]
    private static partial Regex RepositoryPath();

    [GeneratedRegex(@"\A[A-Za-z0-9._-]{1,512}\z", RegexOptions.CultureInvariant)]
    private static partial Regex Token();

    [GeneratedRegex(@"\A[0-9a-fA-F]{40}\z", RegexOptions.CultureInvariant)]
    private static partial Regex ObjectId();

    private sealed record SavedId(Guid Id);
    internal sealed record AppIdentity(Guid RegistrationId, long AppId, long InstallationId, string Repository);
    internal sealed record SourceCredential(Guid? OwnerId, AppIdentity? App, byte[] EncryptedSecret);
    private sealed record Choice(JsonObject Source, Guid? ConnectionId);
    private sealed record VerifyRequest(SourceSpec? Source, Guid? ConnectionId);
    internal sealed record Verification(string Repository, string Revision);
    internal sealed record RepositoryInfo([property: System.Text.Json.Serialization.JsonPropertyName("full_name")] string FullName,
        [property: System.Text.Json.Serialization.JsonPropertyName("default_branch")] string DefaultBranch);
    private sealed record ReferenceInfo([property: System.Text.Json.Serialization.JsonPropertyName("ref")] string Name, ReferenceObject? Object);
    private sealed record ReferenceObject(string Sha, string Type);
    private sealed record ProviderMessage(string Message);
}
