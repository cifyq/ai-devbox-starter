using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace Studio.Server;

internal sealed partial class Settings
{
    public string Database { get; } = Required("STUDIO_DATABASE");
    public bool AllowHttp { get; } = bool.TryParse(Environment.GetEnvironmentVariable("STUDIO_ALLOW_HTTP"), out var allowed) && allowed;
    public Uri RunnerUrl { get; } = GetRunnerUrl();
    public IReadOnlyList<IPAddress> TrustedProxies { get; } = ReadTrustedProxies();
    public string RunnerToken { get; } = Read("STUDIO_RUNNER_TOKEN") ?? "";
    public Uri? PublicWebhookOrigin { get; } = GitHubWebhookAddress.PublicHttpsOrigin(Environment.GetEnvironmentVariable("STUDIO_PUBLIC_URL"));
    public string ImportRoot { get; } = Path.GetFullPath(Environment.GetEnvironmentVariable("STUDIO_LOCAL_SOURCE_ROOT") ?? "/imports");
    private readonly HashSet<string> gitHosts = (Environment.GetEnvironmentVariable("STUDIO_GIT_HOSTS") ?? "github.com,dev.azure.com")
        .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(StringComparer.OrdinalIgnoreCase);
    private readonly HashSet<string> httpOrigins = (Environment.GetEnvironmentVariable("STUDIO_HTTP_TARGETS") ?? "")
        .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
        .Select(value => Uri.TryCreate(value, UriKind.Absolute, out var uri) ? Origin(uri) : "")
        .ToHashSet(StringComparer.OrdinalIgnoreCase);
    private readonly HashSet<string> mcpOrigins = (Environment.GetEnvironmentVariable("STUDIO_MCP_TARGETS") ??
        "https://learn.microsoft.com,https://api.githubcopilot.com")
        .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
        .Select(value => Uri.TryCreate(value, UriKind.Absolute, out var uri) ? Origin(uri) : "")
        .ToHashSet(StringComparer.OrdinalIgnoreCase);
    private byte[]? encryptionKey;

    public bool IsApprovedEndpoint(Uri uri) => httpOrigins.Contains(Origin(uri));
    public bool IsApprovedMcpEndpoint(Uri uri) => IsApprovedEndpoint(uri) || mcpOrigins.Contains(Origin(uri));

    private static string Origin(Uri uri) => $"{uri.Scheme}://{uri.IdnHost}:{uri.Port}";

    public void CheckServer()
    {
        if (RunnerToken.Length < 32)
            throw new InvalidOperationException("STUDIO_RUNNER_TOKEN must contain at least 32 characters.");
        encryptionKey = Convert.FromBase64String(Required("STUDIO_ENCRYPTION_KEY"));
        if (encryptionKey.Length != 32)
            throw new InvalidOperationException("STUDIO_ENCRYPTION_KEY must contain a base64-encoded 32-byte key.");
    }

    public SourceSpec Approve(SourceSpec? source, bool checkLocalDirectory = true)
    {
        if (source?.RepositoryGrantId is not null && source.Kind != "git")
            throw ApiError.BadRequest("Repository grants require a Git source.");
        if (source?.Kind == "empty")
        {
            if (source.Location is not (null or "") || source.Ref is not null)
                throw ApiError.BadRequest("An empty project does not accept a repository location or ref.");
            return new SourceSpec("empty", "", null);
        }
        if (source?.Location is not { Length: > 0 and <= 2048 } location)
            throw ApiError.BadRequest("A source location is required.");
        if (source.Kind == "local")
        {
            var parts = location.Split('/');
            if (source.Ref is not null || parts.Any(part => part is "" or "." or ".." || !ImportSegment().IsMatch(part)))
                throw ApiError.BadRequest("Use a relative checkout path below the configured import root.");
            if (!checkLocalDirectory)
                return new SourceSpec("local", location, null);
            var directory = new DirectoryInfo(ImportRoot);
            if (directory.LinkTarget is not null)
                throw ApiError.BadRequest("The configured import root must be a real directory.");
            foreach (var part in parts)
            {
                directory = new DirectoryInfo(Path.Combine(directory.FullName, part));
                if (!directory.Exists || directory.LinkTarget is not null)
                    throw ApiError.BadRequest("The local source must exist below the configured import root.");
            }
            return new SourceSpec("local", location, null);
        }
        if (source.Kind != "git" || !Uri.TryCreate(location, UriKind.Absolute, out var uri) || uri.Scheme != "https" ||
            !uri.IsDefaultPort || !gitHosts.Contains(uri.IdnHost) || uri.UserInfo.Length != 0 ||
            uri.Query.Length != 0 || uri.Fragment.Length != 0 || uri.AbsolutePath == "/")
            throw ApiError.BadRequest("Use an HTTPS Git repository on an administrator-allowlisted host.");
        if (source.Ref is { } reference && (!GitRef().IsMatch(reference) || reference.Contains("..") || reference.EndsWith('.')))
            throw ApiError.BadRequest("Use a valid Git branch, tag, or commit ref.");
        return new SourceSpec("git", uri.AbsoluteUri, source.Ref, source.RepositoryGrantId);
    }

    public byte[] Encrypt(string secret, string context)
    {
        var plaintext = Encoding.UTF8.GetBytes(secret);
        var encrypted = new byte[12 + 16 + plaintext.Length];
        RandomNumberGenerator.Fill(encrypted.AsSpan(0, 12));
        using var cipher = new AesGcm(encryptionKey!, 16);
        try
        {
            cipher.Encrypt(encrypted.AsSpan(0, 12), plaintext, encrypted.AsSpan(28), encrypted.AsSpan(12, 16), Encoding.UTF8.GetBytes(context));
            return encrypted;
        }
        finally
        {
            CryptographicOperations.ZeroMemory(plaintext);
        }
    }

    public string Decrypt(byte[] encrypted, string context)
    {
        var plaintext = new byte[encrypted.Length - 28];
        using var cipher = new AesGcm(encryptionKey!, 16);
        try
        {
            cipher.Decrypt(encrypted.AsSpan(0, 12), encrypted.AsSpan(28), encrypted.AsSpan(12, 16), plaintext, Encoding.UTF8.GetBytes(context));
            return Encoding.UTF8.GetString(plaintext);
        }
        finally
        {
            CryptographicOperations.ZeroMemory(plaintext);
        }
    }

    private static string Required(string name) => Read(name) ?? throw new InvalidOperationException($"Set {name} or {name}_FILE.");

    private static string? Read(string name)
    {
        var file = Environment.GetEnvironmentVariable(name + "_FILE");
        var value = string.IsNullOrWhiteSpace(file) ? Environment.GetEnvironmentVariable(name) : File.ReadAllText(file).TrimEnd('\r', '\n');
        return string.IsNullOrWhiteSpace(value) ? null : value;
    }

    private static IPAddress[] ReadTrustedProxies()
    {
        var values = (Environment.GetEnvironmentVariable("STUDIO_TRUSTED_PROXY") ?? "")
            .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        return values.Select(value => IPAddress.TryParse(value, out var address)
            ? address : throw new InvalidOperationException("STUDIO_TRUSTED_PROXY must list individual IP addresses.")).Distinct().ToArray();
    }

    private static Uri GetRunnerUrl()
    {
        var configured = Environment.GetEnvironmentVariable("STUDIO_RUNNER_URL") ?? "http://runner:8090";
        if (!Uri.TryCreate(configured, UriKind.Absolute, out var uri) || uri.Scheme is not ("http" or "https") || uri.UserInfo.Length != 0)
            throw new InvalidOperationException("STUDIO_RUNNER_URL must be an HTTP or HTTPS origin.");
        return new Uri(uri, "/execute");
    }

    [GeneratedRegex(@"\A[a-zA-Z0-9._ -]+\z", RegexOptions.CultureInvariant)]
    private static partial Regex ImportSegment();

    [GeneratedRegex(@"\A[a-zA-Z0-9][a-zA-Z0-9._/-]{0,199}\z", RegexOptions.CultureInvariant)]
    private static partial Regex GitRef();
}
