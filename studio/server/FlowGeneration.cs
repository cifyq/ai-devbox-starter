using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;
using Studio.Engine;

namespace Studio.Server;

internal static class FlowGeneration
{
    private const int ResponseLimit = 64 * 1024;
    private const int PromptLimit = 2000;
    private const string Alias = "planner-agent";
    private const string SourceAlias = "source";

    public static async Task<IResult> Create(Guid projectId, GenerateRequest body, HttpContext ctx, Store store, Settings settings,
        IHttpClientFactory clients, CancellationToken ct)
    {
        if (body.Brief?.Trim() is not { Length: > 0 and <= 4000 } brief || HasInvalidControls(brief))
            throw ApiError.BadRequest("Describe the flow in up to 4,000 characters.");
        var model = body.Model?.Trim();
        model = string.IsNullOrEmpty(model) ? null : model;
        if (model is { Length: > 160 } || model?.Any(char.IsControl) == true)
            throw ApiError.BadRequest("Use a model name of up to 160 characters.");
        if (body.ConnectionId == Guid.Empty)
            throw ApiError.BadRequest("Choose a Codex, Claude Code, or GitHub Copilot connection to generate a draft.");

        var user = ctx.User();
        var pins = new Dictionary<string, Guid> { [Alias] = body.ConnectionId };
        RunQueue.RunnerConnection connection;
        Connections.ConnectionInfo? sourceConnection = null;
        JsonObject projectSource;
        ExistingDraft? existing = null;
        ResourceChoice[] resources;
        StaffChoice[] staff;
        SubflowChoice[] subflows;
        await using (var db = await store.Open(ct))
        {
            await using var tx = await db.BeginTransactionAsync(ct);
            var project = await Projects.Require(db, projectId, user, ct);
            projectSource = project.Source;
            if (body.ExistingFlowId is { } flowId)
            {
                existing = await LoadDraft(db, projectId, flowId, user.Id, ct) ?? throw ApiError.Missing("The workflow draft is unavailable.");
                try { Graph.Validate(existing.Graph); }
                catch (ArgumentException) { throw ApiError.BadRequest("Choose a valid existing workflow before extending its graph."); }
            }
            resources = (await db.Query("""
                SELECT id,name,kind FROM studio_external_resources WHERE project_id=@p0 AND (owner_id IS NULL OR owner_id=@p1)
                ORDER BY kind,name,id LIMIT 40
                """, row => new ResourceChoice(row.GetGuid(0), row.GetString(1), row.GetString(2)), ct, projectId, user.Id)).ToArray();
            staff = (await db.Query("""
                SELECT id,name,revision,spec->>'roleTitle' FROM studio_agent_profiles WHERE project_id=@p0 AND spec->>'role'='staff'
                ORDER BY name,id LIMIT 20
                """, row => new StaffChoice(row.GetGuid(0), row.GetString(1), row.GetInt32(2), row.OptionalString(3)), ct, projectId)).ToArray();
            subflows = (await db.Query("""
                SELECT id,name,published_version FROM studio_flows WHERE project_id=@p0 AND published_version IS NOT NULL
                    AND (@p1::uuid IS NULL OR id<>@p1) ORDER BY name,id LIMIT 20
                """, row => new SubflowChoice(row.GetGuid(0), row.GetString(1), row.GetInt32(2)), ct, projectId, body.ExistingFlowId)).ToArray();
            connection = await Load(db, projectId, user.Id, pins, settings, ct) ??
                throw ApiError.BadRequest("The selected connection is unavailable. Choose a connection in this project.");
            if (connection.Provider is not ("codex" or "claude" or "copilot"))
                throw ApiError.BadRequest("Choose a Codex, Claude Code, or GitHub Copilot connection to generate a draft.");
            if (body.SourceConnectionId is { } sourceId)
            {
                var provider = GitConnectionProvider(project.Source);
                sourceConnection = await LoadSourceConnection(db, projectId, user.Id, sourceId, ct);
                if (sourceConnection?.Provider != provider || sourceConnection.Endpoint is not null)
                    throw ApiError.BadRequest("Choose a project-visible Git read connection matching the source repository provider.");
            }
            await tx.CommitAsync(ct);
        }

        if (ContainsCredential(brief, [connection.Secret, settings.RunnerToken]))
            throw ApiError.BadRequest("Remove connection credentials from the workflow brief.");
        var description = existing is null && resources.Length == 0 && staff.Length == 0 && subflows.Length == 0 ? null : new
        {
            actions = ActionCatalog.Current.Actions,
            resources,
            staff,
            subflows,
            existingNodes = existing?.Graph["nodes"]?.AsArray().OfType<JsonObject>().Select(node => new
                { id = node["id"], type = node["type"], label = node["label"] }),
            existingEdges = existing?.Graph["edges"],
        };
        var context = description is null ? null : JsonSerializer.SerializeToNode(description, Api.JsonOptions);
        if (context is not null && ContainsCredential(context.ToJsonString(), [connection.Secret, settings.RunnerToken]))
            throw ApiError.BadRequest("Remove credential material from workflow labels and registered names before planning.");
        var plan = await Plan(projectId, brief, model, connection, context, settings, clients, ct);
        var plannerAlias = existing is null ? Alias : $"planner-agent-{Guid.NewGuid():N}";
        var sourceAlias = existing is null ? SourceAlias : $"planner-source-{Guid.NewGuid():N}";
        var (name, graph, aliases) = plan.Graph is null && existing is null
            ? Compile(plan, brief, model, connection, sourceConnection is not null, settings.RunnerToken)
            : CompileGraph(plan, existing, resources, staff, subflows, brief, model, connection, plannerAlias,
                sourceConnection is null ? null : sourceAlias, settings.RunnerToken);

        await using var finalDb = await store.Open(ct);
        await using var finalTx = await finalDb.BeginTransactionAsync(ct);
        var currentProject = await Projects.Require(finalDb, projectId, user, ct, lockSource: true);
        if (!JsonNode.DeepEquals(projectSource, currentProject.Source))
            throw ApiError.Conflict("The project source changed while planning. Check the current source and generate again.");
        if (existing is not null && (await LoadDraft(finalDb, projectId, body.ExistingFlowId!.Value, user.Id, ct))?.Revision != existing.Revision)
            throw ApiError.Conflict("The existing workflow changed while planning. Reload it before generating again.");
        // A disconnected account must not be bound after the long provider request.
        if (await Load(finalDb, projectId, user.Id, pins, settings, ct, lockRows: true) != connection)
            throw ApiError.Conflict("The selected connection was removed or changed while planning. Select a current connection and generate again.");
        if (sourceConnection is not null &&
            await LoadSourceConnection(finalDb, projectId, user.Id, sourceConnection.Id, ct, lockRows: true) != sourceConnection)
            throw ApiError.Conflict("The source connection was removed or changed while planning. Choose a current connection and generate again.");
        var bindings = existing?.Bindings.ToDictionary(pair => pair.Key, pair => Guid.Parse(pair.Value!.GetValue<string>()), StringComparer.Ordinal)
            ?? new Dictionary<string, Guid>(StringComparer.Ordinal);
        foreach (var alias in aliases)
            bindings[alias] = connection.Id;
        if (sourceConnection is not null && ((JsonArray)graph["nodes"]!).Any(node => node?["config"]?["sourceConnection"]?.GetValue<string>() == sourceAlias))
            bindings[sourceAlias] = sourceConnection.Id;
        var flow = await Flows.SaveNew(finalDb, currentProject, user, name, graph, bindings, ct,
            personalOnly: currentProject.Role != "owner", useSourceDefault: body.UseSourceDefault != false);
        await finalTx.CommitAsync(ct);
        return Flows.Created(projectId, flow);
    }

    private static Task<ExistingDraft?> LoadDraft(NpgsqlConnection db, Guid projectId, Guid flowId, Guid actor, CancellationToken ct) =>
        db.One("""
            SELECT f.draft,f.revision,f.bindings || coalesce(d.bindings,'{}') FROM studio_flows f
            LEFT JOIN studio_flow_personal_defaults d ON d.project_id=f.project_id AND d.flow_id=f.id AND d.user_id=@p2
            WHERE f.project_id=@p0 AND f.id=@p1
            """, row => new ExistingDraft(row.Object(0), row.GetInt32(1), row.Object(2)), ct, projectId, flowId, actor);

    private static async Task<RunQueue.RunnerConnection?> Load(NpgsqlConnection db, Guid projectId, Guid actor,
        Dictionary<string, Guid> pins, Settings settings, CancellationToken ct, bool lockRows = false)
        => (await RunQueue.LoadCredentials(db, projectId, actor, pins, settings, ct, lockRows)).SingleOrDefault();

    private static string GitConnectionProvider(JsonObject source)
    {
        if (source["kind"]?.GetValue<string>() == "git" &&
            Uri.TryCreate(source["location"]?.GetValue<string>(), UriKind.Absolute, out var remote))
        {
            if (remote.Scheme == "https" && remote.IsDefaultPort)
            {
                if (remote.IdnHost == "github.com")
                    return "github";
                if (remote.IdnHost == "dev.azure.com")
                    return "azure-devops";
            }
        }
        throw ApiError.BadRequest("A Git read connection requires a GitHub or Azure DevOps project source.");
    }

    private static Task<Connections.ConnectionInfo?> LoadSourceConnection(NpgsqlConnection db, Guid projectId, Guid userId, Guid id,
        CancellationToken ct, bool lockRows = false) => db.One($"""
        SELECT {Connections.Fields} FROM studio_connections
        WHERE project_id=@p0 AND (owner_id IS NULL OR owner_id=@p1) AND id=@p2 AND auth_mode='key'
        {(lockRows ? "FOR SHARE" : "")}
        """, Connections.Read, ct, projectId, userId, id);

    private static async Task<GeneratedPlan> Plan(Guid projectId, string brief, string? model, RunQueue.RunnerConnection connection, JsonNode? context,
        Settings settings, IHttpClientFactory clients, CancellationToken ct)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(100));
        var payload = JsonSerializer.SerializeToNode(new { projectId, brief, model, connection }, Api.JsonOptions)!.AsObject();
        if (context is not null)
            payload["context"] = context;
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(settings.RunnerUrl, "/plans"))
        {
            Content = new StringContent(payload.ToJsonString(Api.JsonOptions), Encoding.UTF8, "application/json"),
        };
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.RunnerToken);
        try
        {
            using var client = clients.CreateClient("runner");
            using var response = await client.SendAsync(request, timeout.Token);
            switch (response.StatusCode)
            {
                case HttpStatusCode.BadRequest:
                    throw ApiError.BadRequest("The runner rejected this planning request. Check the provider, model, and workflow brief.");
                case HttpStatusCode.UnprocessableEntity:
                    throw new ApiError(422, "The provider rejected the selected connection. Check that the key or linked account is active.");
                case HttpStatusCode.Conflict:
                case HttpStatusCode.TooManyRequests:
                    throw new ApiError(429, "The runner is busy generating drafts. Try again shortly.");
                case HttpStatusCode.GatewayTimeout:
                    throw new ApiError(504, "The agent took too long to produce a workflow draft.");
            }
            if (!response.IsSuccessStatusCode || response.Content.Headers.ContentLength > ResponseLimit)
                throw InvalidPlan();
            var data = await response.Content.ReadAsByteArrayAsync(timeout.Token);
            return data.Length <= ResponseLimit
                ? JsonSerializer.Deserialize<GeneratedPlan>(data, Api.JsonOptions) ?? throw InvalidPlan()
                : throw InvalidPlan();
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or NotSupportedException)
        {
            throw InvalidPlan();
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, "The agent took too long to produce a workflow draft.");
        }
    }

    private static (string Name, JsonObject Graph, HashSet<string> Aliases) Compile(GeneratedPlan plan, string brief, string? model,
        RunQueue.RunnerConnection connection, bool hasSourceConnection, string runnerToken)
    {
        if (plan.Name?.Trim() is not { Length: > 0 and <= 120 } name || name.Any(char.IsControl) ||
            plan.Steps is not { Length: >= 1 and <= 10 } steps)
            throw InvalidPlan();
        var secrets = new[] { connection.Secret, runnerToken };
        if (ContainsCredential(name, secrets))
            throw InvalidPlan();
        steps = CompleteImplementationSequence(steps);

        var nodes = new JsonArray(NewNode("trigger", "trigger", "Görev", 0, new JsonObject()));
        var edges = new JsonArray();
        var aliases = new HashSet<string>(StringComparer.Ordinal);
        var previousId = "trigger";
        var previousType = "trigger";
        for (var index = 0; index < steps.Length; index++)
        {
            var step = steps[index];
            if (step?.Label?.Trim() is not { Length: > 0 and <= 100 } label || label.Any(char.IsControl) ||
                ContainsCredential(label, secrets))
                throw InvalidPlan();
            var type = step.Type;
            var prompt = step.Prompt?.Trim();
            if (string.IsNullOrEmpty(prompt) && type is ("coder" or "reviewer" or "council"))
                prompt = label;
            if (prompt is not null && (prompt.EnumerateRunes().Count() > PromptLimit ||
                HasInvalidControls(prompt) || ContainsCredential(prompt, secrets)))
                throw InvalidPlan();
            var config = type switch
            {
                "coder" or "reviewer" => CoderOrReviewerConfig(type, connection.Provider, Alias, prompt, intake: false),
                "approval" => new JsonObject { ["prompt"] = string.IsNullOrEmpty(prompt) ? "Bu akışa devam edilsin mi?" : prompt },
                "council" => new JsonObject
                {
                    ["prompt"] = prompt ?? "",
                    ["connections"] = new JsonObject { ["codex"] = "codex", ["claude"] = "claude" },
                },
                "test" => new JsonObject { ["recipe"] = Graph.ProjectVerificationRecipe },
                "deliver" => new JsonObject { ["mode"] = "diff" },
                _ => throw InvalidPlan(),
            };
            if (type is "coder" or "reviewer" or "council")
                config["taskBrief"] = brief;
            if (hasSourceConnection && type is ("coder" or "reviewer" or "council" or "test" or "deliver"))
                config["sourceConnection"] = SourceAlias;
            if (type is "coder" or "reviewer")
            {
                aliases.Add(Alias);
                if (model is not null)
                    config["model"] = model;
            }
            if (type == "council" && connection.Provider is "codex" or "claude")
                aliases.Add(connection.Provider);
            var id = $"step-{index + 1}";
            nodes.Add(NewNode(id, type!, label, index + 1, config));
            var edge = new JsonObject { ["source"] = previousId, ["target"] = id };
            if (previousType == "approval")
                edge["when"] = "true";
            edges.Add(edge);
            previousType = type;
            previousId = id;
        }

        var graph = new JsonObject { ["nodes"] = nodes, ["edges"] = edges };
        try
        {
            Graph.Validate(graph);
            Flows.DraftGraph(graph);
        }
        catch (Exception error) when (error is ArgumentException or ApiError)
        {
            throw InvalidPlan();
        }
        return (name, graph, aliases);
    }

    private static GeneratedStep?[] CompleteImplementationSequence(GeneratedStep?[] steps)
    {
        var lastCoder = Array.FindLastIndex(steps, step => step?.Type == "coder");
        if (lastCoder < 0 || steps.Any(step => step?.Type == "deliver"))
            return steps;

        var lastTest = Array.FindLastIndex(steps, step => step?.Type == "test");
        var reviewer = new GeneratedStep("reviewer", "Bağımsız inceleme",
            "Kabul ölçütlerini güncel kod farkı ve çalıştırılmış test kanıtlarıyla doğrula.");
        if (lastTest > lastCoder)
            return steps.Skip(lastTest + 1).Any(step => step?.Type == "reviewer") ? steps : [.. steps, reviewer];

        // Keep existing steps in order, including any approvals preceding a proposed review.
        var firstReview = Array.FindIndex(steps, lastCoder + 1, step => step?.Type == "reviewer");
        var test = new GeneratedStep("test", "Kabul ölçütlerini doğrula", null);
        return firstReview < 0 ? [.. steps, test, reviewer] : [.. steps[..firstReview], test, .. steps[firstReview..]];
    }

    private static (string Name, JsonObject Graph, HashSet<string> Aliases) CompileGraph(GeneratedPlan plan, ExistingDraft? existing,
        ResourceChoice[] resources, StaffChoice[] staff, SubflowChoice[] subflows, string brief, string? model, RunQueue.RunnerConnection connection,
        string plannerAlias, string? sourceAlias, string runnerToken)
    {
        var secrets = new[] { connection.Secret, runnerToken };
        if (plan.Name?.Trim() is not { Length: > 0 and <= 120 } name || name.Any(char.IsControl) || ContainsCredential(name, secrets) ||
            plan.Graph is not { Count: 2 } declaration || plan.Steps is not null || declaration["nodes"] is not JsonArray { Count: > 0 and <= 10 } entries ||
            declaration["edges"] is not JsonArray { Count: > 0 and <= 40 } links)
            throw InvalidPlan();

        var graph = existing?.Graph.DeepClone().AsObject() ?? new JsonObject
        {
            ["nodes"] = new JsonArray(NewNode("trigger", "trigger", "Görev", 0, new JsonObject())), ["edges"] = new JsonArray()
        };
        var nodes = graph["nodes"]!.AsArray();
        var edges = graph["edges"]!.AsArray();
        // A flow started by a GitHub issue keeps prompt execution: the issue text is untrusted input.
        var intake = nodes.OfType<JsonObject>().Any(item => item["type"]?.GetValue<string>() == "trigger" &&
            item["config"]?["githubIssueTask"] is JsonValue marker && marker.TryGetValue<bool>(out var issue) && issue);
        var registered = nodes.OfType<JsonObject>().Select(item => item["id"]!.GetValue<string>()).ToHashSet(StringComparer.Ordinal);
        var added = new HashSet<string>(StringComparer.Ordinal);
        var aliases = new HashSet<string>(StringComparer.Ordinal);
        foreach (var entry in entries)
        {
            if (entry is not JsonObject step || step.Any(pair => pair.Key is not ("id" or "type" or "label" or "prompt" or "config")) ||
                Text(step["id"]) is not { Length: > 0 and <= 64 } id || id.Any(c => !char.IsAsciiLetterOrDigit(c) && c is not ('_' or '-')) ||
                !registered.Add(id) || Text(step["type"]) is not { } type || Text(step["label"])?.Trim() is not { Length: > 0 and <= 100 } label ||
                label.Any(char.IsControl) || ContainsCredential(step.ToJsonString(), secrets))
                throw InvalidPlan();
            var prompt = Text(step["prompt"])?.Trim() ?? label;
            if (prompt.EnumerateRunes().Count() > PromptLimit || HasInvalidControls(prompt))
                throw InvalidPlan();
            var selected = step["config"] as JsonObject;
            var config = type switch
            {
                "action" when selected is not null => CompileAction(selected, resources),
                "staff" when selected is not null => CompileStaff(selected, staff, prompt),
                "subflow" when selected is not null => CompileSubflow(selected, subflows),
                "join" => new JsonObject(),
                "condition" when selected is not null && selected.All(pair => pair.Key is "source" or "path" or "operator" or "value") =>
                    selected.DeepClone().AsObject(),
                "transform" when selected is not null && selected.All(pair => pair.Key is "source" or "path" or "value" or "parseJson") =>
                    selected.DeepClone().AsObject(),
                "approval" => new JsonObject { ["prompt"] = prompt },
                "coder" or "reviewer" => CoderOrReviewerConfig(type, connection.Provider, plannerAlias, prompt, intake, brief),
                "test" => new JsonObject { ["recipe"] = Graph.ProjectVerificationRecipe },
                "deliver" => new JsonObject { ["mode"] = "diff" },
                _ => throw InvalidPlan()
            };
            if (type is "coder" or "reviewer")
            {
                aliases.Add(plannerAlias);
                if (model is not null)
                    config["model"] = model;
            }
            if (sourceAlias is not null && type is "coder" or "reviewer" or "test" or "deliver")
                config["sourceConnection"] = sourceAlias;
            nodes.Add(NewNode(id, type, label, nodes.Count, config));
            added.Add(id);
        }
        foreach (var entry in links)
        {
            if (entry is not JsonObject link || link.Any(pair => pair.Key is not ("source" or "target" or "when")) ||
                Text(link["source"]) is not { } source || !registered.Contains(source) ||
                Text(link["target"]) is not { } target || !added.Contains(target))
                throw InvalidPlan();
            edges.Add(link.DeepClone());
        }
        try { Graph.Validate(graph); Flows.DraftGraph(graph); }
        catch (Exception error) when (error is ArgumentException or ApiError) { throw InvalidPlan(); }
        return (name, graph, aliases);
    }

    /// <summary>
    /// New generated coders run as an agent without asking the owner; intake flows (GitHub issue) execute through the prompt path.
    /// Reviewers stay prompt-only and carry no coder fields.
    /// </summary>
    private static JsonObject CoderOrReviewerConfig(string type, string? provider, string alias, string? prompt, bool intake, string? brief = null)
    {
        var config = new JsonObject { ["agent"] = provider, ["connection"] = alias, ["prompt"] = prompt };
        if (brief is not null)
            config["taskBrief"] = brief;
        if (type == "coder")
        {
            config["execution"] = !intake && provider is "codex" or "claude" ? "agent" : "prompt";
            config["interaction"] = "autonomous";
        }
        return config;
    }

    private static JsonObject CompileAction(JsonObject config, ResourceChoice[] resources)
    {
        ActionCatalog.Configuration parsed;
        try { parsed = ActionCatalog.Parse(config); }
        catch (ArgumentException) { throw InvalidPlan(); }
        if (!resources.Any(resource => resource.Id == parsed.ResourceId && parsed.Descriptor.ResourceKinds.Contains(resource.Kind)))
            throw InvalidPlan();
        return config.DeepClone().AsObject();
    }

    private static JsonObject CompileStaff(JsonObject config, StaffChoice[] staff, string prompt)
    {
        if (!Guid.TryParse(Text(config["profileId"]), out var id) || staff.SingleOrDefault(profile => profile.Id == id) is not { } profile)
            throw InvalidPlan();
        return new JsonObject { ["profileId"] = profile.Id, ["profileRevision"] = profile.Revision, ["prompt"] = prompt };
    }

    private static JsonObject CompileSubflow(JsonObject config, SubflowChoice[] subflows)
    {
        ActionCatalog.Subflow parsed;
        try { parsed = ActionCatalog.ParseSubflow(config); }
        catch (ArgumentException) { throw InvalidPlan(); }
        if (!subflows.Any(choice => choice.Id == parsed.FlowId && choice.Version == parsed.Version))
            throw InvalidPlan();
        return config.DeepClone().AsObject();
    }

    private static JsonObject NewNode(string id, string type, string label, int index, JsonObject config) => new()
    {
        ["id"] = id, ["type"] = type, ["label"] = label, ["x"] = index % 3 * 272, ["y"] = index / 3 * 150, ["config"] = config,
    };

    private static bool HasInvalidControls(string text) =>
        text.Any(character => char.IsControl(character) && character is not ('\r' or '\n' or '\t'));

    private static bool ContainsCredential(string text, IEnumerable<string> secrets) =>
        secrets.Any(secret => secret.Length > 0 && text.Contains(secret, StringComparison.Ordinal));

    private static ApiError InvalidPlan() => new(502, "The agent did not return a valid workflow draft. Refine the brief and try again.");

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    internal sealed record GenerateRequest(string? Brief, Guid ConnectionId, string? Model, Guid? SourceConnectionId, bool? UseSourceDefault,
        Guid? ExistingFlowId);
    private sealed record GeneratedPlan(string? Name, GeneratedStep?[]? Steps, JsonObject? Graph);
    private sealed record GeneratedStep(string? Type, string? Label, string? Prompt);
    private sealed record ResourceChoice(Guid Id, string Name, string Kind);
    private sealed record StaffChoice(Guid Id, string Name, int Revision, string? RoleTitle);
    private sealed record SubflowChoice(Guid Id, string Name, int Version);
    private sealed record ExistingDraft(JsonObject Graph, int Revision, JsonObject Bindings);
}
