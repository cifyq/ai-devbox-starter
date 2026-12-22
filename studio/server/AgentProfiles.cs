using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Npgsql;

namespace Studio.Server;

internal static partial class AgentProfiles
{
    private const string Fields = "id,name,spec,revision";
    private const string ModelAlias = "profile-model";
    private const string GrantsField = "profileBindings";

    public static void Map(RouteGroupBuilder api)
    {
        var profiles = api.MapGroup("/projects/{projectId:guid}/agent-profiles");
        profiles.MapGet("", List);
        profiles.MapPost("", Create);
        profiles.MapGet("/{profileId:guid}", Get);
        profiles.MapPut("/{profileId:guid}", Update);
        profiles.MapDelete("/{profileId:guid}", Delete);
        profiles.MapPost("/discover", Discover).RequireRateLimiting("profile-probe");
        profiles.MapPost("/{profileId:guid}/test", Test).RequireRateLimiting("profile-probe");
    }

    private static async Task<List<Profile>> List(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct);
        var profiles = await db.Query($"SELECT {Fields} FROM studio_agent_profiles WHERE project_id=@p0 ORDER BY name,id", Read, ct, projectId);
        await tx.CommitAsync(ct);
        return profiles;
    }

    private static async Task<Profile> Get(Guid projectId, Guid profileId, HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct);
        var profile = await Find(db, projectId, profileId, ct);
        await tx.CommitAsync(ct);
        return profile;
    }

    private static async Task<IResult> Create(Guid projectId, WriteProfile body, HttpContext ctx, Store store, Settings settings, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct, owner: true);
        var name = Api.Name(body.Name);
        var spec = Validate(body, settings);
        await CheckConnections(db, projectId, spec, settings, ct);
        var profile = (await db.One($"""
            INSERT INTO studio_agent_profiles(id,project_id,name,spec) VALUES(@p0,@p1,@p2,@p3::jsonb)
            RETURNING {Fields}
            """, Read, ct, Guid.NewGuid(), projectId, name, Api.Json(spec)))!;
        await tx.CommitAsync(ct);
        return Results.Created($"/api/projects/{projectId}/agent-profiles/{profile.Id}", profile);
    }

    private static async Task<Profile> Update(Guid projectId, Guid profileId, WriteProfile body, HttpContext ctx, Store store,
        Settings settings, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct, owner: true);
        var profile = await Find(db, projectId, profileId, ct, lockRow: true);
        RequireRevision(profile, body.Revision);
        var name = Api.Name(body.Name);
        var spec = Validate(body, settings);
        await CheckConnections(db, projectId, spec, settings, ct);
        var updated = (await db.One($"""
            UPDATE studio_agent_profiles SET name=@p0,spec=@p1::jsonb,revision=revision+1
            WHERE project_id=@p2 AND id=@p3 RETURNING {Fields}
            """, Read, ct, name, Api.Json(spec), projectId, profileId))!;
        await tx.CommitAsync(ct);
        return updated;
    }

    private static async Task<IResult> Delete(Guid projectId, Guid profileId, HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, ctx.User(), ct, owner: true);
        if (await db.Execute("DELETE FROM studio_agent_profiles WHERE project_id=@p0 AND id=@p1", ct, projectId, profileId) == 0)
            throw ApiError.Missing();
        await tx.CommitAsync(ct);
        return Results.NoContent();
    }

    private static async Task<DiscoveryResult> Discover(Guid projectId, DiscoverRequest body, HttpContext ctx, Store store, Settings settings,
        IHttpClientFactory clients, CancellationToken ct)
    {
        JsonObject config;
        List<RunQueue.RunnerConnection> connections = [];
        await using (var db = await store.Open(ct))
        {
            await using var tx = await db.BeginTransactionAsync(ct);
            await Projects.Require(db, projectId, ctx.User(), ct, owner: true);
            var url = ApproveUrl(body.Url, settings);
            config = new JsonObject { ["url"] = url };
            if (body.ConnectionId is Guid id)
            {
                const string alias = "profile-mcp-0";
                await CheckConnection(db, projectId, id, "mcp", url, settings, ct);
                connections = await RunQueue.LoadCredentials(db, projectId, null, new Dictionary<string, Guid> { [alias] = id }, settings, ct);
                RequireTestGrants(connections, 1);
                config["connection"] = alias;
            }
            await tx.CommitAsync(ct);
        }
        var output = await Probe(projectId, "mcp-discover", config, connections, clients, settings, ct);
        return new DiscoveryResult(ReadTools(output["tools"], 512));
    }

    private static async Task<TestResult> Test(Guid projectId, Guid profileId, TestRequest body, HttpContext ctx, Store store, Settings settings,
        IHttpClientFactory clients, CancellationToken ct)
    {
        JsonObject config;
        Profile profile;
        List<RunQueue.RunnerConnection> connections;
        await using (var db = await store.Open(ct))
        {
            await using var tx = await db.BeginTransactionAsync(ct);
            await Projects.Require(db, projectId, ctx.User(), ct, owner: true);
            profile = await Find(db, projectId, profileId, ct);
            RequireRevision(profile, body.Revision);
            await CheckConnections(db, projectId, profile.Spec, settings, ct);
            config = Expand(profile);
            var pinned = TakeGrants(config);
            connections = await RunQueue.LoadCredentials(db, projectId, null, pinned, settings, ct);
            RequireTestGrants(connections, pinned.Count);
            await tx.CommitAsync(ct);
        }
        var output = await Probe(projectId, "profile-test", config, connections, clients, settings, ct);
        if (output["tools"] is not JsonObject tools || tools.Count != profile.McpServers.Length)
            throw InvalidProbe();
        var confirmed = new Dictionary<string, string[]>(StringComparer.Ordinal);
        foreach (var server in profile.McpServers)
        {
            var names = ReadTools(tools[server.Name], 32);
            if (!server.Tools.ToHashSet(StringComparer.Ordinal).SetEquals(names))
                throw InvalidProbe();
            confirmed.Add(server.Name, names);
        }
        return new TestResult(true, confirmed);
    }

    private static async Task<JsonObject> Probe(Guid projectId, string type, JsonObject config, List<RunQueue.RunnerConnection> connections,
        IHttpClientFactory clients, Settings settings, CancellationToken ct)
    {
        var payload = JsonSerializer.SerializeToUtf8Bytes(
            new { projectId, runId = Guid.NewGuid(), node = new { id = type, type, config }, connections, previous = new { } }, Api.JsonOptions);
        using var request = new HttpRequestMessage(HttpMethod.Post, settings.RunnerUrl) { Content = new ByteArrayContent(payload) };
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.RunnerToken);
        request.Content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
        using var client = clients.CreateClient("runner");
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(90));
        try
        {
            using var response = await client.SendAsync(request, deadline.Token);
            if (!response.IsSuccessStatusCode)
                throw new ApiError(502, "The Studio runner could not complete the connection test.");
            var result = await response.Content.ReadFromJsonAsync<JsonObject>(Api.JsonOptions, deadline.Token);
            var status = ReadText(result?["status"]);
            var secrets = connections.Select(connection => connection.Secret).Append(settings.RunnerToken).ToArray();
            if (result?["output"] is not JsonObject output)
                throw InvalidProbe();
            if (status == "succeeded")
            {
                // Tool names can originate from a server, so they must never echo a bearer or model credential.
                if (secrets.Any(secret => ContainsText(output, secret)))
                    throw InvalidProbe();
                return output;
            }
            var message = ReadText(output["summary"]);
            if (string.IsNullOrWhiteSpace(message) || message.Length > 500 || secrets.Any(secret => message.Contains(secret, StringComparison.Ordinal)))
                message = "Check the provider key, endpoint and allowed MCP tools.";
            throw new ApiError(status == "waiting_connection" ? 422 : 502, message);
        }
        catch (HttpRequestException)
        {
            throw new ApiError(502, "Could not reach the Studio runner for this connection test.");
        }
        catch (JsonException)
        {
            throw InvalidProbe();
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, "The connection test timed out.");
        }
    }

    private static bool ContainsText(JsonNode? node, string text) => node switch
    {
        JsonObject obj => obj.Any(pair => pair.Key.Contains(text, StringComparison.Ordinal) || ContainsText(pair.Value, text)),
        JsonArray array => array.Any(item => ContainsText(item, text)),
        _ => ReadText(node)?.Contains(text, StringComparison.Ordinal) == true
    };

    private static string[] ReadTools(JsonNode? node, int maximum)
    {
        if (node is not JsonArray tools || tools.Count > maximum)
            throw InvalidProbe();
        var names = tools.Select(ReadText).ToArray();
        if (names.Any(name => name is null || !ToolName().IsMatch(name)) || names.Distinct(StringComparer.Ordinal).Count() != names.Length)
            throw InvalidProbe();
        return names.Select(name => name!).ToArray();
    }

    private static ApiError InvalidProbe() => new(502, "The Studio runner returned an invalid connection test result.");

    private static void RequireTestGrants(List<RunQueue.RunnerConnection> connections, int expected)
    {
        if (connections.Count != expected)
            throw ApiError.Conflict("A selected project connection is no longer available.");
    }

    private static void RequireRevision(Profile profile, int? revision)
    {
        if (revision is null or <= 0)
            throw ApiError.BadRequest("Provide a positive agent profile revision.");
        if (profile.Revision != revision)
            throw ApiError.Conflict("The agent profile has changed. Reload it before continuing.");
    }

    private static async Task<Profile> Find(NpgsqlConnection db, Guid projectId, Guid profileId, CancellationToken ct, bool lockRow = false) =>
        await db.One($"SELECT {Fields} FROM studio_agent_profiles WHERE project_id=@p0 AND id=@p1{(lockRow ? " FOR UPDATE" : "")}",
            Read, ct, projectId, profileId) ?? throw ApiError.Missing("The agent profile does not exist in this project.");

    private static Profile Read(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetString(1),
        row.Object(2).Deserialize<ProfileSpec>(Api.JsonOptions)!, row.GetInt32(3));

    private static ProfileSpec Validate(WriteProfile body, Settings settings)
    {
        if (body.Role is not ("coder" or "reviewer" or "staff") || body.Agent is not ("codex" or "claude" or "copilot"))
            throw ApiError.BadRequest("Choose a coder, reviewer, or staff profile and select Codex, Claude Code, or GitHub Copilot.");
        var roleTitle = body.Role == "staff" ? Api.Name(body.RoleTitle) : null;
        if (body.ConnectionId == Guid.Empty)
            throw ApiError.BadRequest("Choose a shared model connection.");
        var model = body.Model?.Trim() ?? "";
        var instructions = body.Instructions?.Trim() ?? "";
        if (model.Length > 160 || model.Any(char.IsControl) || Encoding.UTF8.GetByteCount(instructions) > 16_384 || instructions.Contains('\0'))
            throw ApiError.BadRequest("Use a model ID of up to 160 characters and instructions of up to 16 KiB.");
        if (body.Skills is { Length: > 8 } || body.McpServers is { Length: > 4 })
            throw ApiError.BadRequest("Choose up to eight skills and four MCP servers per profile.");

        var skills = new List<Skill>();
        var skillNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var skillBytes = 0;
        foreach (var skill in body.Skills ?? [])
        {
            var name = Api.Name(skill?.Name);
            if (!skillNames.Add(name) || skill?.Content is not { } content || string.IsNullOrWhiteSpace(content) || content.Contains('\0'))
                throw ApiError.BadRequest("Each skill needs a distinct name and Markdown content.");
            var length = Encoding.UTF8.GetByteCount(content);
            skillBytes += length;
            if (length > 8192 || skillBytes > 32768)
                throw ApiError.BadRequest("Skills can contain up to 8 KiB each and 32 KiB in total.");
            skills.Add(new Skill(name, content));
        }

        var servers = new List<McpServer>();
        var serverNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var server in body.McpServers ?? [])
        {
            var name = Api.Name(server?.Name);
            if (!serverNames.Add(name) || server?.Tools is not { Length: > 0 and <= 32 } tools ||
                tools.Any(tool => tool is null || !ToolName().IsMatch(tool)) || tools.Distinct(StringComparer.Ordinal).Count() != tools.Length)
                throw ApiError.BadRequest("Each MCP server needs a distinct name and one to 32 distinct tools.");
            servers.Add(new McpServer(name, ApproveUrl(server.Url, settings), server.ConnectionId, tools.Select(tool => tool!).ToArray()));
        }
        return new ProfileSpec(body.Role, body.Agent, model, instructions, body.ConnectionId, skills.ToArray(), servers.ToArray(), roleTitle);
    }

    private static string ApproveUrl(string? value, Settings settings)
    {
        if (value is not { Length: > 0 and <= 2048 } || value.Any(char.IsControl) ||
            !Uri.TryCreate(value, UriKind.Absolute, out var uri) || uri.Scheme is not ("http" or "https") || uri.UserInfo.Length != 0 ||
            uri.Query.Length != 0 || uri.Fragment.Length != 0 || !settings.IsApprovedMcpEndpoint(uri))
            throw ApiError.BadRequest("Use an MCP HTTP endpoint on the administrator allowlist, without embedded credentials, a query or a fragment.");
        return uri.AbsoluteUri;
    }

    private static async Task CheckConnections(NpgsqlConnection db, Guid projectId, ProfileSpec spec, Settings settings, CancellationToken ct)
    {
        await CheckConnection(db, projectId, spec.ConnectionId, spec.Agent, null, settings, ct);
        foreach (var server in spec.McpServers)
        {
            var url = ApproveUrl(server.Url, settings);
            if (server.ConnectionId is Guid id)
                await CheckConnection(db, projectId, id, "mcp", url, settings, ct);
        }
    }

    private static async Task CheckConnection(NpgsqlConnection db, Guid projectId, Guid connectionId, string provider, string? url,
        Settings settings, CancellationToken ct)
    {
        var connection = await db.One("""
            SELECT provider,endpoint FROM studio_connections WHERE project_id=@p0 AND id=@p1 AND owner_id IS NULL
            """, row => new { Provider = row.GetString(0), Endpoint = row.OptionalString(1) }, ct, projectId, connectionId);
        if (connection is null || (connection.Provider != provider && !(provider == "mcp" && connection.Provider == "http")))
            throw ApiError.BadRequest("Choose an available project connection for the selected provider.");
        if (connection.Endpoint is { } endpoint &&
            (!Uri.TryCreate(endpoint, UriKind.Absolute, out var permitted) ||
             !(connection.Provider == "mcp" ? settings.IsApprovedMcpEndpoint(permitted) : settings.IsApprovedEndpoint(permitted))))
            throw ApiError.BadRequest("The selected connection endpoint is outside the administrator allowlist.");
        if (url is not null)
        {
            if (connection.Endpoint is null ||
                Uri.Compare(new Uri(connection.Endpoint), new Uri(url), UriComponents.SchemeAndServer, UriFormat.SafeUnescaped, StringComparison.OrdinalIgnoreCase) != 0)
                throw ApiError.BadRequest("The MCP server and its connection must use the same HTTP origin.");
        }
    }

    public static void ValidateDraft(JsonArray nodes)
    {
        foreach (var node in nodes.OfType<JsonObject>())
        {
            if (node["config"] is not JsonObject config)
                continue;
            if (config.ContainsKey("profile") || config.ContainsKey(GrantsField))
                throw ApiError.BadRequest("Select a saved agent profile by ID and revision.");
            if (!config.ContainsKey("profileId") && !config.ContainsKey("profileRevision"))
                continue;
            if (ReadText(node["type"]) is not ("coder" or "reviewer" or "staff") || !Guid.TryParse(ReadText(config["profileId"]), out var id) ||
                id == Guid.Empty ||
                config["profileRevision"] is not JsonValue revision || !revision.TryGetValue<int>(out var version) || version <= 0)
                throw ApiError.BadRequest("An agent profile needs a valid ID and positive revision.");
        }
    }

    public static async Task<JsonObject> Snapshot(NpgsqlConnection db, Guid projectId, JsonObject draft, Settings settings, CancellationToken ct)
    {
        var nodes = draft["nodes"]!.AsArray();
        ValidateDraft(nodes);
        var references = nodes.OfType<JsonObject>().Where(node => ((JsonObject)node["config"]!).ContainsKey("profileId")).ToArray();
        var snapshot = new JsonObject();
        if (references.Length == 0)
            return snapshot;

        var ids = references.Select(node => Guid.Parse(ReadText(node["config"]!["profileId"])!)).Distinct().ToArray();
        var profiles = (await db.Query($"SELECT {Fields} FROM studio_agent_profiles WHERE project_id=@p0 AND id=ANY(@p1)",
            Read, ct, projectId, ids)).ToDictionary(profile => profile.Id);
        foreach (var node in references)
        {
            var config = node["config"]!.AsObject();
            var id = Guid.Parse(ReadText(config["profileId"])!);
            if (!profiles.TryGetValue(id, out var profile))
                throw ApiError.Conflict("A selected agent profile was removed or belongs to a different project.");
            RequireRevision(profile, config["profileRevision"]!.GetValue<int>());
            if (profile.Spec.Role != ReadText(node["type"]))
                throw ApiError.BadRequest("The selected agent profile must match the node's role.");
            var expansion = Expand(profile);
            if (ReadText(config["sourceConnection"]) is { } alias && expansion[GrantsField]!.AsObject().ContainsKey(alias))
                throw ApiError.BadRequest("Use a source connection alias distinct from the selected profile's reserved aliases.");
            snapshot[node["id"]!.GetValue<string>()] = expansion;
        }
        if (JsonSerializer.SerializeToUtf8Bytes(snapshot, Api.JsonOptions).Length > 1024 * 1024)
            throw ApiError.BadRequest("The selected agent profile data exceeds 1 MiB for a single published flow.");
        foreach (var profile in profiles.Values)
            await CheckConnections(db, projectId, profile.Spec, settings, ct);
        return snapshot;
    }

    private static JsonObject Expand(Profile profile)
    {
        var spec = profile.Spec;
        var grants = new JsonObject { [ModelAlias] = spec.ConnectionId.ToString() };
        var servers = new JsonArray();
        for (var index = 0; index < spec.McpServers.Length; index++)
        {
            var server = spec.McpServers[index];
            var instance = new JsonObject
            {
                ["name"] = server.Name,
                ["url"] = server.Url,
                ["tools"] = JsonSerializer.SerializeToNode(server.Tools, Api.JsonOptions)
            };
            if (server.ConnectionId is Guid connectionId)
            {
                var alias = $"profile-mcp-{index}";
                grants[alias] = connectionId.ToString();
                instance["connection"] = alias;
            }
            servers.Add(instance);
        }
        var config = new JsonObject
        {
            ["agent"] = spec.Agent,
            ["connection"] = ModelAlias,
            [GrantsField] = grants,
            ["profile"] = new JsonObject
            {
                ["name"] = profile.Name,
                ["instructions"] = spec.Instructions,
                ["skills"] = JsonSerializer.SerializeToNode(spec.Skills, Api.JsonOptions),
                ["mcpServers"] = servers
            }
        };
        if (spec.Model.Length > 0)
            config["model"] = spec.Model;
        if (spec.RoleTitle is { } roleTitle)
            config["profile"]!["roleTitle"] = roleTitle;
        return config;
    }

    private static Dictionary<string, Guid> TakeGrants(JsonObject config)
    {
        var grants = config[GrantsField] as JsonObject;
        config.Remove(GrantsField);
        return grants is null ? [] : grants.ToDictionary(pair => pair.Key, pair => Guid.Parse(ReadText(pair.Value)!), StringComparer.Ordinal);
    }

    public static Dictionary<string, Guid> Prepare(JsonObject config, JsonObject? snapshot)
    {
        // Old graphs may contain arbitrary extra fields. Only the separate server-written snapshot can grant a profile.
        config.Remove(GrantsField);
        config.Remove("profile");
        if (snapshot is null)
            return [];
        config.Remove("model");
        foreach (var (key, value) in snapshot)
            config[key] = value?.DeepClone();
        return TakeGrants(config);
    }

    public static JsonObject ForDisplay(JsonObject graph, JsonObject snapshots)
    {
        foreach (var node in graph["nodes"]!.AsArray().OfType<JsonObject>())
        {
            var config = node["config"]!.AsObject();
            config.Remove("profile");
            config.Remove(GrantsField);
            if (snapshots[node["id"]!.GetValue<string>()] is not JsonObject snapshot)
            {
                config.Remove("profileId");
                config.Remove("profileRevision");
                continue;
            }
            config.Remove("connection");
            config.Remove("model");
            if (snapshot["model"] is { } model)
                config["model"] = model.DeepClone();
            config["agent"] = snapshot["agent"]!.DeepClone();
            config["profile"] = new JsonObject { ["name"] = snapshot["profile"]!["name"]!.DeepClone() };
            if (snapshot["profile"]!["roleTitle"] is { } roleTitle)
                config["profile"]!["roleTitle"] = roleTitle.DeepClone();
        }
        return graph;
    }

    private static string? ReadText(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    [GeneratedRegex(@"\A[A-Za-z0-9_.-]{1,128}\z", RegexOptions.CultureInvariant)]
    private static partial Regex ToolName();

    internal sealed record Skill(string Name, string Content);
    internal sealed record McpServer(string Name, string Url, Guid? ConnectionId, string[] Tools);
    internal sealed record ProfileSpec(string Role, string Agent, string Model, string Instructions, Guid ConnectionId, Skill[] Skills,
        McpServer[] McpServers, string? RoleTitle = null);
    internal sealed record Profile(Guid Id, string Name, [property: System.Text.Json.Serialization.JsonIgnore] ProfileSpec Spec, int Revision)
    {
        public string Role => Spec.Role;
        [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
        public string? RoleTitle => Spec.RoleTitle;
        public string Agent => Spec.Agent;
        public string Model => Spec.Model;
        public string Instructions => Spec.Instructions;
        public Guid ConnectionId => Spec.ConnectionId;
        public Skill[] Skills => Spec.Skills;
        public McpServer[] McpServers => Spec.McpServers;
    }
    internal sealed record WriteProfile(string? Name, string? Role, string? Agent, string? Model, string? Instructions, Guid ConnectionId,
        WriteSkill?[]? Skills, WriteServer?[]? McpServers, int? Revision, string? RoleTitle);
    internal sealed record WriteSkill(string? Name, string? Content);
    internal sealed record WriteServer(string? Name, string? Url, Guid? ConnectionId, string?[]? Tools);
    internal sealed record DiscoverRequest(string? Url, Guid? ConnectionId);
    internal sealed record TestRequest(int? Revision);
    internal sealed record DiscoveryResult(string[] Tools);
    internal sealed record TestResult(bool Ok, Dictionary<string, string[]> Tools);
}
