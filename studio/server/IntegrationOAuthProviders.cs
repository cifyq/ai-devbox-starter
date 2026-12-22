using System.Net.Http.Headers;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.WebUtilities;

namespace Studio.Server;

internal static class IntegrationOAuthProviders
{
    internal static readonly string[] Names = ["github", "azure-devops", "jira", "teams", "slack"];
    internal static bool Microsoft(string provider) => provider is "azure-devops" or "teams";
    internal static bool Pkce(string provider) => provider is "github" or "azure-devops" or "teams";

    internal static string Name(string provider) => provider switch
    {
        "github" => "GitHub", "azure-devops" => "Azure DevOps", "jira" => "Jira Cloud", "teams" => "Microsoft Teams", "slack" => "Slack",
        _ => throw ApiError.BadRequest("Choose a supported sign-in provider.")
    };

    internal static string Authorize(IntegrationOAuth.App app, string state, string challenge)
    {
        var query = new Dictionary<string, string?>
        {
            ["client_id"] = app.ClientId, ["redirect_uri"] = app.RedirectUri, ["state"] = state
        };
        if (app.Provider != "slack")
            query["response_type"] = "code";
        if (Pkce(app.Provider))
        {
            query["code_challenge"] = challenge;
            query["code_challenge_method"] = "S256";
        }
        if (app.Provider == "jira")
        {
            query["audience"] = "api.atlassian.com";
            query["prompt"] = "consent";
        }
        query["scope"] = Scopes(app.Provider);
        var authorize = app.Provider switch
        {
            "github" => "https://github.com/login/oauth/authorize",
            "jira" => "https://auth.atlassian.com/authorize",
            "slack" => "https://slack.com/oauth/v2/authorize",
            _ => MicrosoftUrl(app, "authorize")
        };
        return QueryHelpers.AddQueryString(authorize, query);
    }

    internal static async Task<Tokens> Exchange(HttpClient client, IntegrationOAuth.App app, string secret, string? code,
        string? verifier, string? refresh, CancellationToken ct)
    {
        var form = new Dictionary<string, string> { ["client_id"] = app.ClientId, ["client_secret"] = secret };
        if (refresh is not null)
        {
            form["grant_type"] = "refresh_token";
            form["refresh_token"] = refresh;
        }
        else
        {
            form["grant_type"] = "authorization_code";
            form["code"] = code!;
            form["redirect_uri"] = app.RedirectUri;
            if (Pkce(app.Provider))
                form["code_verifier"] = verifier!;
        }
        if (Microsoft(app.Provider))
            form["scope"] = Scopes(app.Provider);

        var endpoint = app.Provider switch
        {
            "github" => "https://github.com/login/oauth/access_token",
            "jira" => "https://auth.atlassian.com/oauth/token",
            "slack" => "https://slack.com/api/oauth.v2.access",
            _ => MicrosoftUrl(app, "token")
        };
        using var request = new HttpRequestMessage(HttpMethod.Post, endpoint);
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
        request.Content = app.Provider == "jira" ? JsonContent.Create(form) : new FormUrlEncodedContent(form);
        try
        {
            using var response = await client.SendAsync(request, ct);
            if ((int)response.StatusCode is 408 or 429 or >= 500)
                throw new TokenRejected("The provider could not refresh this sign-in. Try again shortly.");
            var result = await response.Content.ReadFromJsonAsync<JsonObject>(cancellationToken: ct);
            var lifetime = ExternalResources.PositiveId(result?["expires_in"]);
            if (Read(result?["error"]) is "invalid_grant" or "invalid_refresh_token" or "bad_refresh_token" or "token_revoked")
                throw new TokenRejected("The provider revoked or expired this sign-in. Connect the account again.", credentialRejected: true);
            if (!response.IsSuccessStatusCode || result is null || result["error"] is not null ||
                Read(result["access_token"]) is not { } access || !Bearer(app.Provider, result, access) ||
                lifetime is not (>= 1 and <= 2_678_400) ||
                (Read(result["refresh_token"]) ?? (Microsoft(app.Provider) ? refresh : null)) is not { } latestRefresh)
                throw new TokenRejected("The provider did not confirm a renewable sign-in. Check the browser app's settings and permissions.");
            return new Tokens(access, latestRefresh, DateTime.UtcNow.AddSeconds(lifetime.Value));
        }
        catch (Exception error) when (error is JsonException or HttpRequestException or IOException ||
            error is OperationCanceledException && !ct.IsCancellationRequested)
        {
            throw new TokenRejected("The provider did not confirm the sign-in. Try connecting the account again.");
        }
    }

    private static bool Bearer(string provider, JsonObject result, string access) => provider switch
    {
        "github" => access.StartsWith("ghu_", StringComparison.Ordinal) &&
            string.Equals(Read(result["token_type"]), "bearer", StringComparison.OrdinalIgnoreCase),
        "slack" => result["ok"] is JsonValue scalar && scalar.TryGetValue<bool>(out var ok) && ok &&
            Read(result["token_type"]) == "bot" && access.StartsWith("xoxe.xoxb-", StringComparison.Ordinal),
        _ => string.Equals(Read(result["token_type"]), "bearer", StringComparison.OrdinalIgnoreCase)
    };

    private static string MicrosoftUrl(IntegrationOAuth.App app, string page) =>
        $"https://login.microsoftonline.com/{app.TenantId:D}/oauth2/v2.0/{page}";

    private static string Scopes(string provider) => provider switch
    {
        "github" => "offline_access",
        "azure-devops" => "499b84ac-1321-427f-aa17-267ca6975798/user_impersonation offline_access",
        "teams" => "https://graph.microsoft.com/Team.ReadBasic.All https://graph.microsoft.com/Channel.ReadBasic.All https://graph.microsoft.com/Chat.ReadBasic https://graph.microsoft.com/ChannelMessage.Send https://graph.microsoft.com/ChatMessage.Send offline_access",
        "jira" => "read:jira-work write:jira-work read:jira-user offline_access",
        "slack" => "channels:read,groups:read,chat:write",
        _ => ""
    };

    private static string? Read(JsonNode? value) => ExternalResources.CleanText(value, 16_384) is { } text && !text.Any(char.IsWhiteSpace) ? text : null;

    internal sealed record Tokens(string Access, string Refresh, DateTime Expires);
    internal sealed class TokenRejected(string message, bool credentialRejected = false) : Exception(message)
    {
        internal bool CredentialRejected { get; } = credentialRejected;
    }
}
