using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Npgsql;

namespace Studio.Server;

internal static partial class ExternalResources
{
    private const string Fields = "id,name,kind,provider,connection_id,config,owner_id";
    internal const string Route = "/projects/{projectId:guid}/integrations";

    public static void Map(RouteGroupBuilder api)
    {
        var routes = api.MapGroup(Route + "/resources");
        routes.MapGet("", List);
        routes.MapPost("", Create);
        routes.MapDelete("/{resourceId:guid}", Delete);
    }

    private static async Task<List<Resource>> List(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct);
        var resources = await db.Query($"""
            SELECT {Fields} FROM studio_external_resources WHERE project_id=@p0
                AND (owner_id IS NULL OR owner_id=@p1) ORDER BY kind,name,id
            """, Read, ct, projectId, actor.Id);
        await tx.CommitAsync(ct);
        return resources;
    }

    private static async Task<IResult> Create(Guid projectId, CreateResource body, HttpContext ctx, Store store, Settings settings,
        IExternalTokenSource tokens, IHttpClientFactory clients, CancellationToken ct)
    {
        var actor = ctx.User();
        var name = Api.Name(body.Name);
        var kind = body.Kind ?? "";
        var provider = body.Provider ?? "";
        var config = Validate(kind, provider, body.Config, settings);
        var githubDeployment = provider == "github" && kind is ("deployment" or "pipeline");
        if (githubDeployment && body.ConnectionId is { } githubConnection)
            await CheckGitHubDeployment(store, projectId, actor, githubConnection, kind, Text(config, "repository", 200), tokens, clients, ct);

        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        Guid? owner = null;
        if (kind != "staging")
        {
            var connection = body.ConnectionId is { } id ? await FindConnection(db, projectId, id, actor.Id, ct) : null;
            if (connection is null || connection.Provider != provider || connection.Endpoint is not null)
                throw ApiError.BadRequest("Select an eligible connection for the resource's provider and project.");
            if (kind == "repository" && (connection.AuthMode != "oauth" ||
                !await IntegrationOAuth.IsCurrent(db, body.ConnectionId!.Value, provider, ct)))
                throw ApiError.BadRequest("Choose an active browser-linked account for this repository grant.");
            if (githubDeployment && connection.AuthMode == "oauth" &&
                !await IntegrationOAuth.IsCurrent(db, body.ConnectionId!.Value, provider, ct))
                throw ApiError.Conflict("Reconnect the GitHub account before registering this destination.");
            owner = connection.OwnerId;
        }
        else if (body.ConnectionId is not null)
            throw ApiError.BadRequest("Staging probes do not send provider credentials.");
        if (owner is null && project.Role != "owner")
            throw ApiError.Forbidden("A project owner must register shared destinations.");
        var resource = (await db.One($"""
            INSERT INTO studio_external_resources(id,project_id,owner_id,connection_id,name,kind,provider,config)
            VALUES(@p0,@p1,@p2::uuid,@p3::uuid,@p4,@p5,@p6,@p7::jsonb)
            RETURNING {Fields}
            """, Read, ct, Guid.NewGuid(), projectId, owner, body.ConnectionId, name, kind, provider, config.ToJsonString()))!;
        await tx.CommitAsync(ct);
        return Results.Created($"/api/projects/{projectId}/integrations/resources/{resource.Id}", resource);
    }

    private static async Task CheckGitHubDeployment(Store store, Guid projectId, User actor, Guid id, string kind,
        string repository, IExternalTokenSource tokens, IHttpClientFactory clients, CancellationToken ct)
    {
        // OAuth refresh can acquire a database connection and rotate the grant before the provider query.
        await using (var db = await store.Open(ct))
        {
            var project = await Projects.Require(db, projectId, actor, ct);
            var connection = await FindConnection(db, projectId, id, actor.Id, ct);
            if (connection is not { Provider: "github", Endpoint: null, AuthMode: "oauth" })
                return;
            if (connection.OwnerId is null && project.Role != "owner")
                throw ApiError.Forbidden("A project owner must register shared destinations.");
        }
        var token = await tokens.AccessToken(projectId, id, actor.Id, ct);
        await GitHubDeploymentPermissions.Require(kind, repository, token, clients, ct);
    }

    private static async Task<IResult> Delete(Guid projectId, Guid resourceId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        var count = await db.Execute("""
            DELETE FROM studio_external_resources WHERE id=@p0 AND project_id=@p1
                AND (owner_id=@p2 OR (owner_id IS NULL AND @p3))
            """, ct, resourceId, projectId, actor.Id, project.Role == "owner");
        if (count == 0)
            throw ApiError.Missing("The integration resource is unavailable.");
        await tx.CommitAsync(ct);
        return Results.NoContent();
    }

    internal static Task<Resource?> Find(NpgsqlConnection db, Guid projectId, Guid resourceId, Guid? actorId, CancellationToken ct) =>
        db.One($"""
            SELECT {Fields} FROM studio_external_resources WHERE project_id=@p0 AND id=@p1
                AND (owner_id IS NULL OR owner_id=@p2::uuid)
            """, Read, ct, projectId, resourceId, actorId);

    internal static Task<Credential?> FindConnection(NpgsqlConnection db, Guid projectId, Guid connectionId, Guid? actorId,
        CancellationToken ct) => db.One("""
            SELECT secret,provider,owner_id,endpoint,auth_mode FROM studio_connections
                WHERE project_id=@p0 AND id=@p1 AND (owner_id IS NULL OR owner_id=@p2::uuid)
                    AND auth_mode IN ('key','oauth')
            """, row => new Credential(row.GetFieldValue<byte[]>(0), row.GetString(1), row.OptionalId(2), row.OptionalString(3), row.GetString(4)),
            ct, projectId, connectionId, actorId);

    private static Resource Read(NpgsqlDataReader row) =>
        new(row.GetGuid(0), row.GetString(1), row.GetString(2), row.GetString(3), row.OptionalId(4), row.Object(5), row.OptionalId(6));

    internal static JsonObject Validate(string kind, string provider, JsonObject? config, Settings settings)
    {
        if (config is null || config.ToJsonString().Length > 16_384)
            throw ApiError.BadRequest("Provide a bounded integration resource configuration.");
        string[] keys = (kind, provider) switch
        {
            ("task", "github") => ["repository", "statusMap"],
            ("task", "azure-devops") => ["organization", "project", "statusMap"],
            ("task", "jira") => ["cloudId", "projectKey", "siteUrl", "statusMap"],
            ("repository", "github") => ["repository", "purposes"],
            ("repository", "azure-devops") => ["organization", "project", "repository", "purposes"],
            ("pipeline", "github") => ["repository", "workflow", "ref"],
            ("pipeline", "azure-devops") => ["organization", "project", "pipelineId", "ref"],
            ("notification", "slack") => ["channelId"],
            ("notification", "teams") => ["teamId", "channelId", "chatId"],
            ("staging", "http") => ["url", "expectedStatus", "titleContains", "bodyContains", "browser", "checks", "browserChecks"],
            ("deployment", "github") => ["repository", "ref", "mode", "path", "runner", "kubeContext", "namespace", "composeProject",
                "composeService", "sshHost", "sshPort", "sshUser", "sshHostKey", "sshSecret"],
            ("deployment", "azure-devops") => ["organization", "project", "repository", "ref", "mode", "path", "runner", "kubeContext",
                "namespace", "composeProject", "composeService", "sshHost", "sshPort", "sshUser", "sshHostKey", "sshSecret"],
            _ => throw ApiError.BadRequest("Choose a supported integration resource and provider.")
        };
        if (config.Any(pair => !keys.Contains(pair.Key, StringComparer.Ordinal)))
            throw ApiError.BadRequest("The resource configuration contains unsupported settings.");
        if (provider == "azure-devops")
        {
            CheckPattern(Text(config, "organization", 100), Segment(), "Azure organization");
            CheckPattern(Text(config, "project", 100), AzureName(), "Azure project");
            if (kind is "deployment" or "repository")
                CheckPattern(Text(config, "repository", 100), AzureName(), "Azure repository");
        }
        if (provider == "github" && kind != "repository")
            CheckPattern(Text(config, "repository", 200), Repository(), "GitHub repository");
        if (kind == "repository")
        {
            var repository = Text(config, "repository", provider == "github" ? 140 : 100);
            if (config["purposes"] is not JsonArray { Count: > 0 and <= 2 } purposes ||
                purposes.Any(item => CleanText(item, 20) is not (RepositoryGrants.Checkout or RepositoryGrants.PullRequest)) ||
                purposes.Select(item => CleanText(item, 20)).Distinct(StringComparer.Ordinal).Count() != purposes.Count ||
                provider == "github" && (repository.Any(character => !char.IsAscii(character)) || !GitHubSource.IsRepositoryName(repository)) ||
                provider == "azure-devops" && new[] { "organization", "project", "repository" }.Any(field =>
                    Text(config, field, 100) is "." or ".."))
                throw ApiError.BadRequest("Select a canonical repository and distinct checkout or pull-request purposes.");
            settings.Approve(new SourceSpec("git", RepositoryGrants.Location(provider, config), null));
        }
        if (kind is "pipeline" or "deployment")
            ReadRef(Text(config, "ref", 250));
        if (kind == "deployment")
        {
            var mode = Text(config, "mode", 20);
            if (mode is not ("kubernetes" or "compose" or "ssh"))
                throw ApiError.BadRequest("Choose Kubernetes, Compose or a registered SSH script.");
            var path = Text(config, "path", 250);
            if ((mode == "ssh") != path.StartsWith('/') || path.TrimStart('/').Split('/').Any(part =>
                part is "" or "." or ".." || part.Equals(".git", StringComparison.OrdinalIgnoreCase) || !Segment().IsMatch(part)) ||
                path.StartsWith('-') || path.StartsWith("//", StringComparison.Ordinal))
                throw ApiError.BadRequest("Choose a literal deployment path. SSH requires an absolute remote script path.");
            CheckPattern(Text(config, "runner", 100), AzureName(), "deployment runner");
            if (mode == "kubernetes")
            {
                CheckPattern(Text(config, "kubeContext", 100), TargetName(), "Kubernetes context");
                CheckPattern(Text(config, "namespace", 63), ContainerName(), "Kubernetes namespace");
            }
            else if (mode == "compose")
            {
                CheckPattern(Text(config, "composeProject", 63), ContainerName(), "Compose project");
                if (config["composeService"] is not null)
                    CheckPattern(Text(config, "composeService", 63), TargetName(), "Compose service");
            }
            else
            {
                CheckPattern(Text(config, "sshHost", 253), TargetName(), "SSH hostname");
                CheckPattern(Text(config, "sshUser", 64), TargetName(), "SSH user");
                CheckPattern(Text(config, "sshHostKey", 1500), HostKey(), "SSH public host key");
                CheckPattern(Text(config, "sshSecret", 100), SecretName(), "CI secret name");
                if (config["sshPort"] is not null && PositiveId(config["sshPort"]) is not (>= 1 and <= 65_535))
                    throw ApiError.BadRequest("Select a valid SSH port.");
            }
        }
        if (kind == "task")
        {
            if (config["statusMap"] is not JsonObject { Count: > 0 and <= 12 } map ||
                map.Any(pair => !Segment().IsMatch(pair.Key) || pair.Key.Length > 40 || CleanText(pair.Value, 100) is null) ||
                map.Select(pair => pair.Value!.GetValue<string>()).Distinct(StringComparer.OrdinalIgnoreCase).Count() != map.Count)
                throw ApiError.BadRequest("Map each logical status to a distinct provider status or GitHub label.");
            if (provider == "jira")
            {
                if (!Guid.TryParse(Text(config, "cloudId", 40), out var cloud) || cloud == Guid.Empty)
                    throw ApiError.BadRequest("Choose a Jira Cloud site ID.");
                CheckPattern(Text(config, "projectKey", 40), Segment(), "Jira project key");
                if (config["siteUrl"] is not null &&
                    (!Uri.TryCreate(Text(config, "siteUrl", 300), UriKind.Absolute, out var uri) ||
                     uri.Scheme != "https" || !uri.IsDefaultPort || uri.UserInfo.Length != 0 || uri.PathAndQuery != "/" ||
                     !uri.IdnHost.EndsWith(".atlassian.net", StringComparison.OrdinalIgnoreCase) || uri.Fragment.Length != 0))
                    throw ApiError.BadRequest("Use the Jira Cloud site origin returned by discovery.");
            }
        }
        if (kind == "pipeline")
        {
            if (provider == "github")
                CheckPattern(Text(config, "workflow", 120), Segment(), "GitHub workflow file or ID");
            else if (PositiveId(config["pipelineId"]) is null)
                throw ApiError.BadRequest("Select a positive Azure pipeline identifier.");
        }
        if (kind == "notification")
        {
            if (provider == "slack")
                CheckPattern(Text(config, "channelId", 80), Segment(), "Slack channel ID");
            else if (config["chatId"] is not null)
            {
                Text(config, "chatId", 200);
                if (config["channelId"] is not null || config["teamId"] is not null)
                    throw ApiError.BadRequest("Select either a Teams chat or a channel.");
            }
            else
            {
                if (!Guid.TryParse(Text(config, "teamId", 40), out var team) || team == Guid.Empty)
                    throw ApiError.BadRequest("Select a Teams team ID.");
                Text(config, "channelId", 200);
            }
        }
        if (kind == "staging")
        {
            ApprovedStaging(config, settings);
            foreach (var field in new[] { "titleContains", "bodyContains" })
                if (config[field] is not null)
                    Text(config, field, 500);
            if (config["browser"] is not null && (config["browser"] is not JsonValue browser || !browser.TryGetValue<bool>(out _)) ||
                config["expectedStatus"] is not null && PositiveId(config["expectedStatus"]) is not (>= 100 and <= 599))
                throw ApiError.BadRequest("Choose a browser setting and expected HTTP status.");
            if (config["titleContains"] is not null && config["browser"]?.GetValue<bool>() != true)
                throw ApiError.BadRequest("Browser verification is required to check the page title.");
            ValidateStagingChecks(config);
        }
        return config;
    }

    private static void ValidateStagingChecks(JsonObject config)
    {
        var ids = new HashSet<string>(StringComparer.Ordinal) { "staging-origin", "staging-page", "browser" };
        foreach (var browser in new[] { false, true })
        {
            var field = browser ? "browserChecks" : "checks";
            if (config[field] is null)
                continue;
            if (config[field] is not JsonArray checks || checks.Count > (browser ? 3 : 6))
                throw ApiError.BadRequest("Register up to six HTTP checks and three browser checks.");
            foreach (var item in checks)
            {
                if (item is not JsonObject check)
                    throw ApiError.BadRequest("Each staging check must be an object.");
                string[] fields = browser ? ["id", "path", "status", "steps"] : ["id", "path", "method", "status", "bodyContains", "json"];
                if (check.Any(pair => !fields.Contains(pair.Key, StringComparer.Ordinal)) ||
                    !ids.Add(Text(check, "id", 80)) ||
                    check["status"] is not null && PositiveId(check["status"]) is not (>= 100 and <= 599))
                    throw ApiError.BadRequest("Each staging check needs a distinct ID, a valid status and supported fields.");
                var path = Text(check, "path", 1000);
                if (path[0] != '/' || path.StartsWith("//", StringComparison.Ordinal) || path.Contains('\\') ||
                    path.Contains('#'))
                    throw ApiError.BadRequest("Staging checks must use paths on the registered origin.");
                if (!browser)
                {
                    if (check["method"] is not null && Text(check, "method", 10) is not ("GET" or "HEAD" or "OPTIONS"))
                        throw ApiError.BadRequest("Choose GET, HEAD or OPTIONS for a staging check.");
                    if (check["bodyContains"] is not null)
                        Text(check, "bodyContains", 500);
                    continue;
                }
                if (check["steps"] is not JsonArray { Count: > 0 and <= 5 } steps)
                    throw ApiError.BadRequest("A browser check needs one to five interactions.");
                foreach (var entry in steps)
                {
                    if (entry is not JsonObject step || step.Any(pair => pair.Key is not ("kind" or "selector" or "text")) ||
                        Text(step, "kind", 20) is not ("click" or "fill" or "expectText"))
                        throw ApiError.BadRequest("Browser interactions support click, fill and expectText.");
                    Text(step, "selector", 180);
                    if (ReadStepKind(step) != "click")
                        Text(step, "text", 800);
                }
            }
        }
    }

    private static string? ReadStepKind(JsonObject step) => CleanText(step["kind"], 20);

    internal static Uri ApprovedStaging(JsonObject config, Settings settings)
    {
        if (!Uri.TryCreate(Text(config, "url", 1500), UriKind.Absolute, out var url) ||
            (url.Scheme != "https" && !(url.Scheme == "http" && settings.AllowHttp)) || url.UserInfo.Length != 0 ||
            url.Query.Length != 0 || url.Fragment.Length != 0 || !settings.IsApprovedEndpoint(url))
            throw ApiError.BadRequest("Select a staging endpoint on the administrator HTTP allowlist.");
        return url;
    }

    internal static string ReadRef(string reference)
    {
        if (!(reference.StartsWith("refs/heads/", StringComparison.Ordinal) || reference.StartsWith("refs/tags/", StringComparison.Ordinal)) ||
            reference.Split('/').Any(part => part.Length == 0 || part.StartsWith('.') || part.EndsWith('.') || part.EndsWith(".lock") ||
                                            !Segment().IsMatch(part)) || reference.Contains(".."))
            throw ApiError.BadRequest("Use an explicit Git branch or tag reference.");
        return reference;
    }

    internal static string Text(JsonObject config, string field, int max) =>
        CleanText(config[field], max) ?? throw ApiError.BadRequest($"Provide a valid {field}.");

    internal static string? CleanText(JsonNode? node, int max) =>
        node is JsonValue scalar && scalar.TryGetValue<string>(out var value) && value.Length <= max &&
        !string.IsNullOrWhiteSpace(value) && !value.Any(char.IsControl) && value == value.Trim() ? value : null;

    internal static int? PositiveId(JsonNode? node) =>
        node is JsonValue scalar && scalar.TryGetValue<int>(out var value) && value > 0 ? value : null;

    private static void CheckPattern(string value, Regex pattern, string name)
    {
        if (!pattern.IsMatch(value))
            throw ApiError.BadRequest($"Select a valid {name}.");
    }

    [GeneratedRegex(@"\A[A-Za-z0-9_.-]+\z", RegexOptions.CultureInvariant)]
    private static partial Regex Segment();
    [GeneratedRegex(@"\A[A-Za-z0-9_ .-]+\z", RegexOptions.CultureInvariant)]
    private static partial Regex AzureName();
    [GeneratedRegex(@"\A[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\z", RegexOptions.CultureInvariant)]
    private static partial Regex Repository();
    [GeneratedRegex(@"\A[A-Za-z0-9_][A-Za-z0-9_.-]*\z", RegexOptions.CultureInvariant)]
    private static partial Regex TargetName();
    [GeneratedRegex(@"\A[a-z0-9][a-z0-9-]*\z", RegexOptions.CultureInvariant)]
    private static partial Regex ContainerName();
    [GeneratedRegex(@"\A(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]{20,}={0,2}\z", RegexOptions.CultureInvariant)]
    private static partial Regex HostKey();
    [GeneratedRegex(@"\A[A-Z_][A-Z0-9_]*\z", RegexOptions.CultureInvariant)]
    private static partial Regex SecretName();

    internal sealed record CreateResource(string? Name, string? Kind, string? Provider, Guid? ConnectionId, JsonObject? Config);
    internal sealed record Resource(Guid Id, string Name, string Kind, string Provider, Guid? ConnectionId, JsonObject Config, Guid? OwnerId)
    {
        [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
        public SourceSpec? Source => Kind == "repository"
            ? new SourceSpec("git", RepositoryGrants.Location(Provider, Config), null)
            : null;
    }
    internal sealed record Credential(byte[] EncryptedSecret, string Provider, Guid? OwnerId, string? Endpoint, string AuthMode);
}
