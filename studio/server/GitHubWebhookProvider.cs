using System.Globalization;
using System.Net;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;
using Npgsql;

namespace Studio.Server;

internal static class GitHubWebhookProvider
{
    private const int PageSize = 100;
    private const int MaxPages = 100;
    private static readonly TimeSpan ProviderTimeout = TimeSpan.FromSeconds(15);
    private const string MissingConnection = "Bağlantılar bölümünden bu proje için bir GitHub hesabı bağlayın veya yayımlanan iş akışının deposu için bir depo yetkisi seçin.";
    private const string MissingGrant = "Seçilen depo yetkisinin GitHub hesabını yeniden bağlayın veya bu depo için etkin bir yetki seçip iş akışını yayımlayın.";
    private const string AmbiguousConnection = "Birden fazla GitHub hesabı kullanılabilir. Hesabı belirlemek için iş akışında bir depo yetkisi seçip yayımlayın.";
    private const string Reconnect = "Bağlantılar bölümünden bu deponun GitHub hesabını yeniden bağlayıp tekrar deneyin.";
    private const string PermissionRequired = "Bağlı GitHub kullanıcısının depoda yönetici yetkisi olmalı. GitHub’da Studio uygulamasının Permissions & events bölümünde Webhooks iznini Read and write yapın. Bu depoyu kapsayan kurulumda izin değişikliğini onaylayıp tekrar deneyin.";
    private const string InvalidReply = "GitHub sorun bildirimi için istenen webhook’u doğrulamadı. Tekrar deneyin.";
    private const string Unavailable = "Webhook kurulurken GitHub yanıt vermedi. Tekrar deneyin.";

    internal static async Task<Eligibility> Check(NpgsqlConnection db, Guid projectId, Guid? actorId, string repository,
        Guid? repositoryGrantId, CancellationToken ct)
    {
        if (!GitHubSource.IsRepositoryName(repository))
            return new Eligibility("Bir GitHub deposu seçip iş akışını yayımlayın.");
        var target = repository.ToLowerInvariant();
        var candidates = await db.Query("""
            WITH grants AS (
                SELECT r.id,r.connection_id,r.owner_id
                FROM studio_external_resources r
                WHERE r.project_id=@p0 AND r.kind='repository' AND r.provider='github'
                    AND lower(r.config->>'repository')=@p2
                    AND ((@p3::uuid IS NULL AND r.owner_id IS NULL) OR r.id=@p3)
            )
            SELECT c.id,a.revision,CASE WHEN EXISTS (SELECT 1 FROM grants r WHERE r.connection_id=c.id
                    AND r.owner_id IS NOT DISTINCT FROM c.owner_id) THEN 0
                WHEN c.owner_id=@p1 THEN 1 ELSE 2 END AS priority
            FROM studio_connections c
            JOIN studio_oauth_grants g ON g.connection_id=c.id AND NOT g.reauthorize
            JOIN studio_oauth_apps a ON a.provider=c.provider AND a.revision=g.app_revision
            WHERE c.project_id=@p0 AND c.provider='github' AND c.auth_mode='oauth' AND c.endpoint IS NULL
                AND (c.owner_id IS NULL OR c.owner_id=@p1::uuid)
                AND (@p1 IS NULL OR EXISTS (SELECT 1 FROM studio_members m WHERE m.project_id=c.project_id AND m.user_id=@p1))
                AND (@p3 IS NULL OR EXISTS (SELECT 1 FROM grants r WHERE r.connection_id=c.id
                    AND r.owner_id IS NOT DISTINCT FROM c.owner_id))
            ORDER BY priority,c.id LIMIT 2
            """, row => new Candidate(row.GetGuid(0), row.GetGuid(1), row.GetInt32(2)), ct, projectId, actorId, target, repositoryGrantId);

        if (candidates.Count == 0)
            return new Eligibility(repositoryGrantId is null ? MissingConnection : MissingGrant);
        if (candidates.Count == 2 && candidates[0].Priority == candidates[1].Priority)
            return new Eligibility(AmbiguousConnection);
        return new Eligibility(Selection: new Authorization(projectId, actorId, target, repositoryGrantId, candidates[0]));
    }

    internal static bool SameConnection(Eligibility before, Eligibility after) =>
        before.Selection is { } selection && selection == after.Selection;

    internal static async Task<string> AcquireToken(Eligibility eligible, IExternalTokenSource tokens, CancellationToken ct)
    {
        var auth = RequireAuthorization(eligible);
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(ProviderTimeout);
        try
        {
            var token = await tokens.AccessToken(auth.ProjectId, auth.Candidate.ConnectionId, auth.ActorId, deadline.Token);
            deadline.Token.ThrowIfCancellationRequested();
            if (token is not { Length: > 4 and <= 16_384 } || !token.StartsWith("ghu_", StringComparison.Ordinal) ||
                token.Any(ch => !char.IsAsciiLetterOrDigit(ch) && ch != '_'))
                throw ApiError.Forbidden(Reconnect);
            return token;
        }
        catch (CryptographicException)
        {
            throw ApiError.Forbidden(Reconnect);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, Unavailable);
        }
        catch (Exception error) when (error is HttpRequestException or IOException)
        {
            throw new ApiError(502, Unavailable);
        }
        catch (Exception error) when (error is JsonException or NotSupportedException)
        {
            throw new ApiError(502, InvalidReply);
        }
    }

    internal static async Task Ensure(Eligibility eligible, Uri callback, string secret, bool hasProjectCheckout, string token,
        IHttpClientFactory clients, CancellationToken ct)
    {
        var auth = RequireAuthorization(eligible);
        if (!callback.IsAbsoluteUri || GitHubWebhookAddress.PublicHttpsOrigin(callback.GetLeftPart(UriPartial.Authority)) is null ||
            callback.Query.Length != 0 || callback.Fragment.Length != 0 ||
            !callback.AbsolutePath.StartsWith("/api/hooks/", StringComparison.Ordinal) ||
            !Guid.TryParseExact(callback.AbsolutePath["/api/hooks/".Length..], "D", out _))
            throw ApiError.BadRequest("Studio için herkese açık bir HTTPS webhook adresi ayarlayın.");

        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(ProviderTimeout);
        var probe = deadline.Token;
        try
        {
            using var client = clients.CreateClient(GitHubSource.ClientName);
            var repositoryPath = $"https://api.github.com/repos/{auth.Repository}";
            await ConfirmRepository(client, repositoryPath, auth.Repository, token, hasProjectCheckout, probe);
            var path = repositoryPath + "/hooks";
            var url = callback.AbsoluteUri;
            var existing = await Find(client, path, token, url, probe);
            if (existing is null && await Create(client, path, token, url, secret, probe))
                return;
            // A rejected create can race a registration that reached GitHub before an earlier attempt lost its response.
            existing ??= await Find(client, path, token, url, probe);
            if (existing is null)
                throw new ApiError(502, InvalidReply);
            await Update(client, path, token, url, secret, existing.Value, probe);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, Unavailable);
        }
        catch (Exception error) when (error is HttpRequestException or IOException)
        {
            throw new ApiError(502, Unavailable);
        }
        catch (Exception error) when (error is JsonException or NotSupportedException)
        {
            throw new ApiError(502, InvalidReply);
        }
    }

    private static Authorization RequireAuthorization(Eligibility eligible) =>
        eligible.Selection is { ActorId: not null } auth ? auth : throw ApiError.Conflict(eligible.BlockedReason ?? MissingConnection);

    private static async Task ConfirmRepository(HttpClient client, string path, string repository, string token,
        bool hasProjectCheckout, CancellationToken ct)
    {
        using var request = Request(HttpMethod.Get, path, token);
        using var response = await client.SendAsync(request, ct);
        Require(response, HttpStatusCode.OK);
        var metadata = await response.Content.ReadFromJsonAsync<Repository>(cancellationToken: ct);
        if (metadata?.Private is null || !string.Equals(metadata.FullName, repository, StringComparison.OrdinalIgnoreCase))
            throw new ApiError(502, "GitHub, iş akışında seçilen depoyu doğrulamadı.");
        if (metadata.Private.Value && !hasProjectCheckout)
            throw new ApiError(412, "Bu özel depo için proje kapsamlı bir okuma bağlantısı veya depo yetkisi ekleyip tekrar deneyin.");
    }

    private static async Task<long?> Find(HttpClient client, string path, string token, string callback, CancellationToken ct)
    {
        long? match = null;
        for (var page = 1; page <= MaxPages; page++)
        {
            using var request = Request(HttpMethod.Get, FormattableString.Invariant($"{path}?per_page={PageSize}&page={page}"), token);
            using var response = await client.SendAsync(request, ct);
            Require(response, HttpStatusCode.OK);
            var hooks = await response.Content.ReadFromJsonAsync<Hook[]>(cancellationToken: ct);
            if (hooks is null || hooks.Length > PageSize || hooks.Any(hook => hook is not { Id: > 0, Config.Url.Length: > 0 }))
                throw new ApiError(502, InvalidReply);
            foreach (var hook in hooks.Where(hook => hook.Config!.Url == callback))
            {
                if (match is not null || hook.Name != "web")
                    throw ApiError.Conflict("GitHub’da bu Studio adresiyle çakışan webhook’lar var. Deponun webhook ayarlarını inceleyip tekrar deneyin.");
                match = hook.Id;
            }
            if (hooks.Length < PageSize && !HasNext(response.Headers))
                return match;
        }
        throw new ApiError(502, "GitHub webhook listesi doğrulanamayacak kadar uzun. Tekrar deneyin.");
    }

    private static bool HasNext(HttpResponseHeaders headers) => headers.TryGetValues("Link", out var links) &&
        links.SelectMany(value => value.Split(',')).Any(link =>
            link.Split(';', StringSplitOptions.TrimEntries).Skip(1).Contains("rel=\"next\"", StringComparer.Ordinal));

    private static async Task<bool> Create(HttpClient client, string path, string token, string callback, string secret,
        CancellationToken ct)
    {
        using var request = Request(HttpMethod.Post, path, token);
        request.Content = JsonContent.Create(new { name = "web", active = true, events = new[] { "issues" }, config = Config(callback, secret) });
        using var response = await client.SendAsync(request, ct);
        if (response.StatusCode == HttpStatusCode.UnprocessableEntity)
            return false;
        Require(response, HttpStatusCode.Created);
        await Confirm(response, callback, null, ct);
        return true;
    }

    private static async Task Update(HttpClient client, string path, string token, string callback, string secret, long id,
        CancellationToken ct)
    {
        using var request = Request(HttpMethod.Patch, $"{path}/{id.ToString(CultureInfo.InvariantCulture)}", token);
        // GitHub masks stored secrets. Reapply the pending Studio secret before approving the recovered registration.
        request.Content = JsonContent.Create(new { active = true, events = new[] { "issues" }, config = Config(callback, secret) });
        using var response = await client.SendAsync(request, ct);
        Require(response, HttpStatusCode.OK);
        await Confirm(response, callback, id, ct);
    }

    private static async Task Confirm(HttpResponseMessage response, string callback, long? id, CancellationToken ct)
    {
        var hook = await response.Content.ReadFromJsonAsync<Hook>(cancellationToken: ct);
        if (hook is not { Id: > 0, Name: "web", Active: true, Events: ["issues"], Config: { ContentType: "json" } config } ||
            id is not null && hook.Id != id || config.Url != callback || !VerifiesTls(config.InsecureSsl))
            throw new ApiError(502, InvalidReply);
    }

    private static bool VerifiesTls(JsonElement ssl) =>
        ssl.ValueKind == JsonValueKind.String && ssl.GetString() == "0" ||
        ssl.ValueKind == JsonValueKind.Number && ssl.TryGetInt32(out var value) && value == 0;

    private static object Config(string callback, string secret) => new { url = callback, content_type = "json", insecure_ssl = "0", secret };

    private static HttpRequestMessage Request(HttpMethod method, string path, string token)
    {
        var request = new HttpRequestMessage(method, path);
        request.Headers.Accept.ParseAdd("application/vnd.github+json");
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        return request;
    }

    private static void Require(HttpResponseMessage response, HttpStatusCode expected)
    {
        if (response.StatusCode == expected)
            return;
        if (GitHubSource.IsRateLimited(response))
            throw GitHubSource.RateLimitError();
        throw response.StatusCode switch
        {
            HttpStatusCode.Unauthorized => ApiError.Forbidden(Reconnect),
            HttpStatusCode.Forbidden or HttpStatusCode.NotFound => ApiError.Forbidden(PermissionRequired),
            HttpStatusCode.MovedPermanently or HttpStatusCode.Found or HttpStatusCode.TemporaryRedirect or HttpStatusCode.PermanentRedirect
                => new ApiError(412, "GitHub bu depo adresini yönlendirdi. Deponun güncel GitHub adresini seçip iş akışını yayımlayın."),
            _ => new ApiError(502, InvalidReply)
        };
    }

    internal sealed record Eligibility(string? BlockedReason = null, Authorization? Selection = null);
    internal sealed record Authorization(Guid ProjectId, Guid? ActorId, string Repository, Guid? RepositoryGrantId, Candidate Candidate);
    internal sealed record Candidate(Guid ConnectionId, Guid AppRevision, int Priority);
    private sealed record Repository([property: JsonPropertyName("full_name")] string? FullName, bool? Private);
    private sealed record Hook(long Id, string? Name, bool Active, string[]? Events, HookConfig? Config);
    private sealed record HookConfig(string? Url, [property: JsonPropertyName("content_type")] string? ContentType,
        [property: JsonPropertyName("insecure_ssl")] JsonElement InsecureSsl);
}
