using System.Buffers.Text;
using System.Globalization;
using System.Net;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace Studio.Server;

internal static partial class GitHubAppTokens
{
    private const string Unavailable = "GitHub yanıt vermedi. Ağ bağlantısını kontrol edip tekrar deneyin.";
    private const string InstallationMissing = "GitHub Uygulaması bu depoda kurulu değil veya erişimi kaldırılmış. GitHub'da doğru depoyu seçip kurulumu tamamlayın.";
    private const string BadCredentials = "GitHub Uygulamasının doğrulama anahtarı kullanılamıyor. Studio'daki GitHub bağlantısını yeniden kurun.";
    private const string InvalidScope = "GitHub bu depo için beklenen salt okunur erişimi doğrulamadı. Uygulamanın depo ve Contents okuma izinlerini kontrol edin.";
    private const string InvalidToken = "GitHub depo erişimi için geçerli bir kurulum jetonu döndürmedi. Tekrar deneyin veya uygulamayı yeniden bağlayın.";

    public static string KeyContext(Guid projectId, Guid registrationId) => $"github-app:{projectId:D}:{registrationId:D}";

    public static async Task<long> FindInstallation(HttpClient client, long appId, string privateKey, string repository, CancellationToken ct)
    {
        using var request = Request(HttpMethod.Get, $"repos/{repository}/installation", appId, privateKey);
        var installation = await Read<Installation>(client, request, HttpStatusCode.OK, ct);
        if (installation is not { Id: > 0 } || installation.AppId != appId || installation.SuspendedAt is not null ||
            !string.Equals(installation.Account?.Login, repository[..repository.IndexOf('/')], StringComparison.OrdinalIgnoreCase))
            throw ApiError.BadRequest(InstallationMissing);
        if (!IsReadOnly(installation.Permissions))
            throw ApiError.BadRequest(InvalidScope);
        return installation.Id;
    }

    public static async Task<string> Mint(HttpClient client, long appId, string privateKey, long installationId,
        string repository, CancellationToken ct)
    {
        using var request = Request(HttpMethod.Post, $"app/installations/{installationId.ToString(CultureInfo.InvariantCulture)}/access_tokens",
            appId, privateKey);
        request.Content = JsonContent.Create(new
        {
            repositories = new[] { repository[(repository.IndexOf('/') + 1)..] },
            permissions = new { contents = "read" }
        });
        var result = await Read<InstallationToken>(client, request, HttpStatusCode.Created, ct);
        if (result?.Token is not { } token || !TokenPattern().IsMatch(token) || result.ExpiresAt <= DateTimeOffset.UtcNow)
            throw new ApiError(502, InvalidToken);
        if (!IsReadOnly(result.Permissions) || result.Repositories is not [var allowed] ||
            !string.Equals(allowed?.FullName, repository, StringComparison.OrdinalIgnoreCase))
            throw new ApiError(502, InvalidScope);
        return token;
    }

    private static HttpRequestMessage Request(HttpMethod method, string path, long appId, string privateKey)
    {
        string jwt;
        try
        {
            using var signer = RSA.Create();
            signer.ImportFromPem(privateKey);
            var now = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
            var header = Base64Url.EncodeToString("{\"alg\":\"RS256\",\"typ\":\"JWT\"}"u8);
            var claims = Base64Url.EncodeToString(JsonSerializer.SerializeToUtf8Bytes(new
            {
                iat = now - 60,
                exp = now + 300,
                iss = appId.ToString(CultureInfo.InvariantCulture)
            }));
            var unsigned = $"{header}.{claims}";
            var signature = signer.SignData(Encoding.ASCII.GetBytes(unsigned), HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
            jwt = $"{unsigned}.{Base64Url.EncodeToString(signature)}";
        }
        catch (Exception error) when (error is ArgumentException or CryptographicException)
        {
            throw ApiError.BadRequest(BadCredentials);
        }

        var request = new HttpRequestMessage(method, path);
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/vnd.github+json"));
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", jwt);
        return request;
    }

    private static async Task<T?> Read<T>(HttpClient client, HttpRequestMessage request, HttpStatusCode expected, CancellationToken ct)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(12));
        try
        {
            using var response = await client.SendAsync(request, deadline.Token);
            if (GitHubSource.IsRateLimited(response))
                throw GitHubSource.RateLimitError();
            if (response.StatusCode != expected)
                throw response.StatusCode switch
                {
                    HttpStatusCode.BadRequest or HttpStatusCode.Forbidden or HttpStatusCode.NotFound or HttpStatusCode.UnprocessableEntity =>
                        ApiError.BadRequest(InstallationMissing),
                    HttpStatusCode.Unauthorized => ApiError.BadRequest(BadCredentials),
                    _ => new ApiError(502, Unavailable)
                };
            return await response.Content.ReadFromJsonAsync<T>(cancellationToken: deadline.Token);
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
            throw new ApiError(502, "GitHub beklenen uygulama kurulum bilgilerini döndürmedi. Tekrar deneyin.");
        }
    }

    private static bool IsReadOnly(Dictionary<string, string>? permissions) =>
        permissions is not null && permissions.GetValueOrDefault("contents") == "read" &&
        permissions.All(entry => entry.Key is "contents" or "metadata" && entry.Value == "read");

    [GeneratedRegex(@"\A[A-Za-z0-9._-]{1,16384}\z", RegexOptions.CultureInvariant)]
    private static partial Regex TokenPattern();

    private sealed record Account(string Login);
    private sealed record Installation(long Id, [property: JsonPropertyName("app_id")] long AppId, Account? Account,
        [property: JsonPropertyName("suspended_at")] DateTimeOffset? SuspendedAt, Dictionary<string, string>? Permissions);
    private sealed record InstallationToken(string? Token, [property: JsonPropertyName("expires_at")] DateTimeOffset ExpiresAt,
        Dictionary<string, string>? Permissions, Repository?[]? Repositories);
    private sealed record Repository([property: JsonPropertyName("full_name")] string FullName);
}
