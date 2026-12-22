using System.Net;
using System.Net.Sockets;

namespace Studio.Server;

internal static class GitHubWebhookAddress
{
    public static Uri? PublicHttpsOrigin(string? value)
    {
        value = value?.Trim();
        if (value is null || !value.StartsWith("https://", StringComparison.OrdinalIgnoreCase) ||
            value.AsSpan("https://".Length).IndexOfAny("\\?#@%") >= 0 ||
            value.AsSpan("https://".Length).TrimEnd('/').Contains('/') ||
            !Uri.TryCreate(value, UriKind.Absolute, out var origin) || !origin.IsWellFormedOriginalString() ||
            origin.UserInfo.Length != 0 || origin.IsLoopback || origin.AbsolutePath != "/")
            return null;

        string host;
        try
        {
            host = origin.IdnHost.TrimEnd('.');
        }
        catch (UriFormatException)
        {
            return null;
        }
        if (IPAddress.TryParse(host.Trim('[', ']'), out var address))
            return IsPublic(address) ? origin : null;
        if (origin.HostNameType != UriHostNameType.Dns || !host.Contains('.') ||
            host.Split('.').Any(label => label.Length is < 1 or > 63 || label[0] == '-' || label[^1] == '-' ||
                label.Any(character => !char.IsAsciiLetterOrDigit(character) && character != '-')))
            return null;
        return host[(host.LastIndexOf('.') + 1)..].ToLowerInvariant() is
            "localhost" or "local" or "localdomain" or "internal" or "lan" or "home" or "arpa" or "test" or "invalid" or "example" or "onion"
            ? null : origin;
    }

    public static Uri? ForRequest(HttpRequest request, Settings settings) =>
        settings.PublicWebhookOrigin ?? PublicHttpsOrigin($"{request.Scheme}://{request.Host.ToUriComponent()}");

    private static bool IsPublic(IPAddress address)
    {
        if (address.IsIPv4MappedToIPv6)
            address = address.MapToIPv4();
        var bytes = address.GetAddressBytes();
        return address.AddressFamily == AddressFamily.InterNetworkV6
            ? (bytes[0] & 0xe0) == 0x20 && bytes is not [0x20, 0x01, 0x0d, 0xb8, ..]
            : bytes is not [0 or 10 or 127 or >= 224, ..] and not [100, >= 64 and <= 127, ..] and
                not [169, 254, ..] and not [172, >= 16 and <= 31, ..] and not [192, 168, ..] and
                not [192, 0, 0 or 2, ..] and not [198, 18 or 19, ..] and not [198, 51, 100, ..] and not [203, 0, 113, ..];
    }
}
