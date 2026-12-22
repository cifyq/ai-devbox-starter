using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal static class ConnectionDefaults
{
    private static readonly Dictionary<string, string> Providers = new(StringComparer.Ordinal)
    {
        ["codex"] = "codex", ["claude"] = "claude", ["copilot"] = "copilot",
        ["github-read"] = "github", ["github-write"] = "github",
        ["azure-devops-read"] = "azure-devops", ["azure-devops-write"] = "azure-devops"
    };

    public static void Map(RouteGroupBuilder project)
    {
        project.MapGet("/connection-defaults", Get);
        project.MapPut("/connection-defaults", Set);
        project.MapPatch("/connection-defaults", Patch);
    }

    private static async Task<Defaults> Get(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct);
        var result = await Read(db, projectId, actor.Id, RepositoryIdentity(project.Source), ct, includeNative: true);
        await tx.CommitAsync(ct);
        return result;
    }

    private static Task<Defaults> Set(Guid projectId, Update body, HttpContext ctx, Store store, CancellationToken ct) =>
        Save(projectId, body, ctx, store, ct, replace: true);

    private static Task<Defaults> Patch(Guid projectId, Update body, HttpContext ctx, Store store, CancellationToken ct) =>
        Save(projectId, body, ctx, store, ct, replace: false);

    private static async Task<Defaults> Save(Guid projectId, Update body, HttpContext ctx, Store store, CancellationToken ct, bool replace)
    {
        var clears = body.ClearPurposes ?? [];
        var assignments = body.Bindings ?? (!replace && clears.Length > 0 ? [] : null);
        if (body.Scope is not ("project" or "personal") || assignments is null || assignments.Keys.Any(key => !Providers.ContainsKey(key)))
            throw ApiError.BadRequest("Choose a scope and one connection per supported default purpose.");
        if ((replace && clears.Length > 0) || clears.Length > Providers.Count ||
            clears.Any(purpose => purpose is null || !Providers.ContainsKey(purpose) || assignments.ContainsKey(purpose)))
            throw ApiError.BadRequest("Clear only supported purposes that are not assigned in the same partial update.");
        var confirmed = body.ConfirmedPurposes ?? [];
        if (confirmed.Length > Providers.Count || confirmed.Any(purpose => purpose is null || !assignments.ContainsKey(purpose)))
            throw ApiError.BadRequest("Confirm only default purposes selected in this update.");
        var actor = ctx.User();
        Guid? userId = body.Scope == "personal" ? actor.Id : null;
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var project = await Projects.Require(db, projectId, actor, ct, owner: userId is null, lockSource: true);
        var providerForSource = GitProvider(project.Source);
        var repository = RepositoryIdentity(project.Source);
        var changesGit = replace || assignments.Keys.Concat(clears).Any(purpose => !NativeProvider(purpose));
        if (changesGit && body.ExpectedSourceLocation is { } expected && (repository is null ||
            RepositoryIdentity(new JsonObject { ["kind"] = "git", ["location"] = expected }) != repository))
            throw ApiError.Conflict("The project repository changed. Reload the connection defaults before selecting a Git credential.");
        // Clear and assign within the same locked scope.
        await db.Execute("SELECT pg_advisory_xact_lock(hashtextextended(@p0,812115244229011014))", ct, $"{projectId}:{userId}");
        var ids = assignments.Values.Distinct().ToArray();
        var connections = (await db.Query($"""
            SELECT {Connections.Fields} FROM studio_connections WHERE project_id=@p0 AND id=ANY(@p1) AND
                (owner_id IS NULL OR owner_id=@p2::uuid) ORDER BY id FOR SHARE
            """, Connections.Read, ct, projectId, ids, userId)).ToDictionary(connection => connection.Id);
        foreach (var (purpose, id) in assignments)
        {
            var provider = Providers[purpose];
            if (!connections.TryGetValue(id, out var connection) || connection.Provider != provider ||
                (provider is "github" or "azure-devops" ? connection.AuthMode != "key" || connection.Endpoint is not null
                    : connection.AuthMode is not ("key" or "device")))
                throw ApiError.BadRequest($"Choose a visible {provider} connection eligible for {purpose}.");
        }

        await db.Execute("""
            DELETE FROM studio_connection_defaults WHERE project_id=@p0 AND user_id IS NOT DISTINCT FROM @p1::uuid
                AND ((@p2 AND NOT(purpose=ANY(@p3))) OR purpose=ANY(@p5))
                AND (purpose IN ('codex','claude','copilot') OR repository=@p4)
            """, ct, projectId, userId, replace, assignments.Keys.ToArray(), repository, clears);
        foreach (var (purpose, id) in assignments)
            await db.Execute("""
                INSERT INTO studio_connection_defaults(project_id,user_id,purpose,connection_id,repository) VALUES(@p0,@p1,@p2,@p3,@p4)
                ON CONFLICT(project_id,user_id,purpose) DO UPDATE SET connection_id=excluded.connection_id,
                    repository=CASE WHEN @p5 OR studio_connection_defaults.connection_id<>excluded.connection_id
                        THEN excluded.repository ELSE studio_connection_defaults.repository END
                """, ct, projectId, userId, purpose, id, Providers[purpose] == providerForSource ? repository : null,
                !replace || confirmed.Contains(purpose, StringComparer.Ordinal));
        var result = await Read(db, projectId, actor.Id, repository, ct, includeNative: true);
        await tx.CommitAsync(ct);
        return result;
    }

    private static async Task<Defaults> Read(NpgsqlConnection db, Guid projectId, Guid actorId, string? repository, CancellationToken ct,
        bool includeNative = false)
    {
        var result = new Defaults([], []);
        var rows = await db.Query("""
            SELECT purpose,connection_id,user_id IS NOT NULL FROM studio_connection_defaults
            WHERE project_id=@p0 AND (user_id IS NULL OR user_id=@p1)
                AND (repository=@p2 OR @p3 AND purpose IN ('codex','claude','copilot'))
            """, row => (row.GetString(0), row.GetGuid(1), row.GetBoolean(2)), ct, projectId, actorId, repository, includeNative);
        foreach (var (purpose, id, personal) in rows)
            (personal ? result.Personal : result.Shared)[purpose] = id;
        return result;
    }

    internal static async Task<Connections.BindingDefaults> Apply(NpgsqlConnection db, Projects.Project project, User actor, JsonObject graph,
        Dictionary<string, Guid> explicitBindings, Connections.BindingDefaults bindings, CancellationToken ct, bool useSourceDefault)
    {
        var origins = new Connections.BindingDefaults(new(), new());
        var source = WorkflowSource.Effective(graph, project.Source);
        var provider = GitProvider(source);
        if (provider is null || RepositoryIdentity(source) is not { } repository || repository != RepositoryIdentity(project.Source))
            return origins;
        var defaults = await Read(db, project.Id, actor.Id, repository, ct);
        if (Graph.RequiresGitHubIssue(graph))
            defaults.Personal.Clear();
        if (defaults.Personal.Count == 0 && defaults.Shared.Count == 0)
            return origins;
        var read = useSourceDefault ? provider + "-read" : null;
        var write = provider + "-write";
        var nodes = ConfiguredNodes(graph).ToArray();
        var workflowAlias = WorkflowSource.CheckoutAlias(graph);
        if (workflowAlias is null && RepositoryGrants.CheckoutId(graph, source.Deserialize<SourceSpec>(Api.JsonOptions)) is null &&
            read is not null && (defaults.Personal.ContainsKey(read) || defaults.Shared.ContainsKey(read)) &&
            nodes.Any(node => UsesCheckout(Text(node["type"])) && Text(node["config"]!["sourceConnection"]) is null) &&
            nodes.FirstOrDefault(node => Text(node["type"]) == "trigger")?["config"] is JsonObject trigger &&
            !explicitBindings.ContainsKey(read))
        {
            workflowAlias = read;
            trigger["repositoryConnection"] = workflowAlias;
        }

        foreach (var (alias, purpose) in Purposes(nodes, workflowAlias, read, write))
        {
            if (purpose is null || NativeProvider(purpose) || explicitBindings.ContainsKey(alias))
                continue;
            if (defaults.Shared.TryGetValue(purpose, out var shared))
            {
                bindings.Project[alias] = shared.ToString();
                origins.Project[alias] = repository;
            }
            if (defaults.Personal.TryGetValue(purpose, out var personal))
            {
                bindings.Personal[alias] = personal.ToString();
                origins.Personal[alias] = repository;
            }
        }
        return origins;
    }

    internal static JsonObject ForRepository(JsonObject graph, JsonObject source, JsonObject bindings, JsonObject? origins)
    {
        var repository = RepositoryIdentity(source);
        origins ??= LegacyOrigins(bindings);
        var gitAliases = GitAliases(graph);
        foreach (var (alias, origin) in origins)
            if (gitAliases.Contains(alias) && (repository is null || Text(origin) != repository))
                bindings.Remove(alias);
        return bindings;
    }

    internal static JsonObject PreserveOrigins(JsonObject previous, JsonObject? origins, JsonObject updated) =>
        new((origins ?? LegacyOrigins(previous)).Where(pair => updated.ContainsKey(pair.Key) &&
            JsonNode.DeepEquals(previous[pair.Key], updated[pair.Key])).Select(pair => KeyValuePair.Create(pair.Key, pair.Value?.DeepClone())));

    internal static void KeepUnavailable(JsonObject graph, JsonObject source, JsonObject previous, JsonObject? origins,
        JsonObject updated, IReadOnlyDictionary<string, Guid> submitted)
    {
        var applicable = ForRepository(graph, source, previous.DeepClone().AsObject(), origins);
        foreach (var (alias, id) in previous)
            if (!applicable.ContainsKey(alias) && !updated.ContainsKey(alias) && !submitted.ContainsKey(alias))
                updated[alias] = id?.DeepClone();
    }

    // Old records cannot distinguish credentials copied from a Git default from explicit choices.
    // Keep their stored IDs and require an explicit selection before using them as Git credentials.
    private static JsonObject LegacyOrigins(JsonObject bindings) =>
        new(bindings.Select(pair => KeyValuePair.Create<string, JsonNode?>(pair.Key, null)));

    private static HashSet<string> GitAliases(JsonObject graph)
    {
        return GitAliasUses(graph).Select(use => use.Alias).ToHashSet(StringComparer.Ordinal);
    }

    internal static IEnumerable<(string Alias, string NodeId, bool Checkout, bool Named)> GitAliasUses(JsonObject graph)
    {
        var checkout = WorkflowSource.CheckoutAlias(graph);
        foreach (var node in ConfiguredNodes(graph))
        {
            if (Text(node["id"]) is not { } id)
                continue;
            var config = node["config"]!.AsObject();
            var type = Text(node["type"]);
            if ((Text(config["sourceConnection"]) ?? (UsesCheckout(type) ? checkout : null)) is { } read)
                yield return (read, id, true, true);
            if (type == "deliver" && RepositoryGrants.IsDelivery(config) && RepositoryGrants.ExplicitDeliveryId(config) is null)
            {
                var writer = Text(config["connection"]);
                yield return (writer ?? "delivery", id, false, writer is not null);
            }
        }
    }

    internal static async Task<JsonObject> ResolveNative(NpgsqlConnection db, Guid projectId, Guid? actorId,
        JsonObject graph, JsonObject bindings, CancellationToken ct)
    {
        var aliases = Purposes(ConfiguredNodes(graph), WorkflowSource.CheckoutAlias(graph))
            .Where(pair => NativeProvider(pair.Value) && !bindings.ContainsKey(pair.Key)).ToArray();
        if (aliases.Length == 0)
            return new JsonObject();
        var providers = aliases.Select(pair => pair.Value!).Distinct(StringComparer.Ordinal).ToArray();
        var eligible = (await db.Query("""
            SELECT c.id,c.provider,personal.connection_id IS NOT NULL,shared.connection_id IS NOT NULL
            FROM studio_connections c
            LEFT JOIN studio_connection_defaults personal ON personal.project_id=c.project_id
                AND personal.user_id=@p1::uuid AND personal.purpose=c.provider AND personal.connection_id=c.id
            LEFT JOIN studio_connection_defaults shared ON shared.project_id=c.project_id
                AND shared.user_id IS NULL AND shared.purpose=c.provider AND shared.connection_id=c.id
            WHERE c.project_id=@p0 AND (c.owner_id IS NULL OR c.owner_id=@p1::uuid)
                AND c.provider=ANY(@p2) AND c.auth_mode IN ('key','device')
            """, row => new Candidate(row.GetGuid(0), row.GetString(1), row.GetBoolean(2), row.GetBoolean(3)),
            ct, projectId, actorId, providers)).ToLookup(connection => connection.Provider, StringComparer.Ordinal);
        var choices = providers.ToDictionary(provider => provider, provider =>
        {
            var candidates = eligible[provider];
            return candidates.SingleOrDefault(candidate => candidate.PersonalDefault) ??
                candidates.SingleOrDefault(candidate => candidate.ProjectDefault) ??
                (candidates.Count() == 1 ? candidates.Single() : null);
        }, StringComparer.Ordinal);
        var resolved = new JsonObject();
        foreach (var (alias, provider) in aliases)
            if (choices[provider!] is { } candidate)
                resolved[alias] = candidate.Id.ToString();
        return resolved;
    }

    private static Dictionary<string, string?> Purposes(IEnumerable<JsonObject> nodes, string? workflowAlias, string? read = null,
        string? write = null)
    {
        var purposes = new Dictionary<string, string?>(StringComparer.Ordinal);
        void Need(string? alias, string? purpose)
        {
            if (alias is not { Length: > 0 and <= 120 } || alias.Trim() != alias || alias.Any(char.IsControl))
                return;
            purposes[alias] = purposes.TryGetValue(alias, out var previous) && previous != purpose ? null : purpose;
        }

        foreach (var node in nodes)
        {
            var type = Text(node["type"]);
            var config = node["config"]!.AsObject();
            var alias = Text(config["connection"]);
            var model = Text(config["agent"]);
            if (type is "coder" or "reviewer" && !config.ContainsKey("profileId"))
                Need(alias ?? model, NativeProvider(model) ? model : null);
            else if (type == "deliver" && RepositoryGrants.IsDelivery(config))
                Need(alias ?? "delivery", write);
            else if (type != "council" || Text(config["mode"]) != Graph.CodexOnlyCouncilMode)
                Need(alias ?? (type == "agent" ? "openai" : null), null);

            if (type == "council")
            {
                var council = config["connections"] as JsonObject;
                Need(Text(council?["codex"]) ?? "codex", "codex");
                if (Text(config["mode"]) != Graph.CodexOnlyCouncilMode)
                    Need(Text(council?["claude"]) ?? "claude", "claude");
            }
            if (UsesCheckout(type))
                Need(Text(config["sourceConnection"]) ?? workflowAlias, read);
            else
                Need(Text(config["sourceConnection"]), null);
        }
        return purposes;
    }

    internal static string? GitProvider(JsonObject source) => Text(source["kind"]) == "git" &&
        Uri.TryCreate(Text(source["location"]), UriKind.Absolute, out var uri) ? uri.IdnHost switch
        {
            "github.com" => "github", "dev.azure.com" => "azure-devops", _ => null
        } : null;

    internal static string? RepositoryIdentity(JsonObject source)
    {
        var location = Text(source["location"]);
        return GitProvider(source) switch
        {
            "github" when GitHubSource.TryRepository(location) is { } repository => "github:" + repository.ToLowerInvariant(),
            "azure-devops" when location is not null && RepositoryGrants.Matches(location, location) =>
                "azure-devops:" + Uri.UnescapeDataString(new Uri(location).AbsolutePath).TrimEnd('/').ToLowerInvariant(),
            _ => null,
        };
    }

    private static bool UsesCheckout(string? type) => type is "council" or "coder" or "reviewer" or "test" or "deliver";
    private static bool NativeProvider(string? provider) => provider is "codex" or "claude" or "copilot";
    private static IEnumerable<JsonObject> ConfiguredNodes(JsonObject graph) =>
        graph["nodes"]!.AsArray().OfType<JsonObject>().Where(node => node["config"] is JsonObject);

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) &&
        !string.IsNullOrWhiteSpace(text) ? text : null;

    internal sealed record Defaults(Dictionary<string, Guid> Personal, Dictionary<string, Guid> Shared);
    internal sealed record Update(string? Scope, Dictionary<string, Guid>? Bindings, string[]? ConfirmedPurposes, string? ExpectedSourceLocation,
        string[]? ClearPurposes);
    private sealed record Candidate(Guid Id, string Provider, bool PersonalDefault, bool ProjectDefault);
}
