using System.Text.Json.Nodes;
using Microsoft.Agents.AI.Workflows;

namespace Studio.Engine;

public static class Graph
{
    public const string CodexOnlyCouncilMode = "codex-only";
    public const string ProjectVerificationRecipe = "project";
    public const string WeatherForecastRecipe = "weatherforecast";
    public const int MaxNodeIdLength = 128;
    public const int MaxCorrectionRoundLimit = 10;

    private static readonly HashSet<string> NodeTypes =
        ["trigger", "council", "coder", "test", "reviewer", "deliver", "transform", "condition", "approval", "http", "agent", "staff", "action", "join", "subflow"];

    private const int DefaultCorrectionRoundLimit = 2;

    public static void Validate(JsonObject graph)
    {
        if (graph.ContainsKey("correctionRoundLimit") && ReadCorrectionRoundLimit(graph) is null)
            throw Invalid($"The correction round limit must be an integer from 1 to {MaxCorrectionRoundLimit}.");
        if (graph.ContainsKey("correctionMode") && Text(graph["correctionMode"]) is not ("automatic" or "manual"))
            throw Invalid("The correction mode must be automatic or manual.");
        _ = Parse(graph, validateIdentifiers: true);
    }

    public static int CorrectionRoundLimit(JsonObject graph) => ReadCorrectionRoundLimit(graph) ?? DefaultCorrectionRoundLimit;
    public static bool RequiresCorrectionConfirmation(JsonObject graph) => Text(graph["correctionMode"]) == "manual";

    private static int? ReadCorrectionRoundLimit(JsonObject graph) =>
        graph["correctionRoundLimit"] is JsonValue value && value.TryGetValue<int>(out var limit) && limit is >= 1 and <= MaxCorrectionRoundLimit
            ? limit : null;

    public static bool RequiresGitHubIssue(JsonObject? graph) => graph?["nodes"] is JsonArray nodes &&
        nodes.OfType<JsonObject>().Any(node => Text(node["type"]) == "trigger" && node["config"] is JsonObject config &&
            config["githubIssueTask"] is JsonValue marker && marker.TryGetValue<bool>(out var enabled) && enabled);

    public static IReadOnlySet<string> ActiveAncestorIds(JsonObject graph, JsonObject completed, string nodeId)
    {
        var order = Parse(graph).Order;
        var selected = order.Single(node => node.Id == nodeId);
        return ActiveAncestors(order.TakeWhile(node => node != selected), selected, completed)
            .Where(node => node != selected).Select(node => node.Id).ToHashSet(StringComparer.Ordinal);
    }

    public static JsonObject[] ParallelStaff(JsonObject graph, JsonObject completed, Func<string, bool> eligible)
    {
        var open = Parse(graph).Order.Where(node => !IsFinal(completed[node.Id]));
        return open.TakeWhile(node => eligible(node.Id) && IsReadyStaff(node, completed))
            .Take(3).Select(node => node.Data.DeepClone().AsObject()).ToArray();
    }

    public static JsonObject? ReadyStaff(JsonObject graph, JsonObject completed, string nodeId) =>
        Parse(graph).Order.SingleOrDefault(node => node.Id == nodeId && IsReadyStaff(node, completed))?.Data.DeepClone().AsObject();

    public static string? NextNodeId(JsonObject graph, JsonObject completed) =>
        Parse(graph).Order.FirstOrDefault(node => !IsFinal(completed[node.Id]))?.Id;

    public static string? LatestCompletedCheckoutId(JsonObject graph, JsonObject completed, string beforeNodeId)
    {
        var before = Parse(graph).Order.TakeWhile(node => node.Id != beforeNodeId)
            .Where(node => Text(completed[node.Id]?["status"]) == "succeeded").ToArray();
        // Only coder steps can change the working checkout's commit.
        return (before.LastOrDefault(node => node.Type == "coder") ??
            before.LastOrDefault(node => node.Type is "council" or "test" or "reviewer" or "deliver"))?.Id;
    }

    public static bool RequiresMergeCompletion(JsonObject graph, string deliveryId)
    {
        var order = Parse(graph).Order;
        var descendants = new HashSet<string>(StringComparer.Ordinal) { deliveryId };
        foreach (var node in order.SkipWhile(node => node.Id != deliveryId).Skip(1))
        {
            if (!node.Incoming.Any(edge => descendants.Contains(edge.Source.Id)))
                continue;
            descendants.Add(node.Id);
            if (node.Type == "subflow" || node.Type == "action" && Text(node.Data["config"]?["action"]) == "pipeline.run")
                return true;
        }
        return false;
    }

    private static bool IsReadyStaff(Node node, JsonObject completed) => node.Type == "staff" &&
        node.Incoming.All(edge => IsFinal(completed[edge.Source.Id])) && node.Incoming.Any(edge => Active(edge, completed));

    public static string[] ActivePredecessors(JsonObject graph, JsonObject completed, string nodeId) =>
        Parse(graph).Order.Single(node => node.Id == nodeId).Incoming
            .Where(edge => Active(edge, completed)).Select(edge => edge.Source.Id).Distinct(StringComparer.Ordinal).ToArray();

    public static string? VerificationMode(JsonObject graph, JsonObject completed, string coderId, string[]? repairTests)
    {
        var definition = Parse(graph);
        if (repairTests is not null)
            return AdaptiveRecipes(definition.Order.Where(node => repairTests.Contains(node.Id, StringComparer.Ordinal)));

        var descendants = new HashSet<Node>();
        foreach (var node in definition.Order)
        {
            if (node.Id == coderId || node.Type != "coder" && node.Incoming.Any(edge =>
                    descendants.Contains(edge.Source) && (!completed.ContainsKey(edge.Source.Id) || Active(edge, completed))))
                descendants.Add(node);
        }
        return AdaptiveRecipes(descendants);
    }

    public static bool UsesAdaptiveVerification(JsonObject node) =>
        Text(node["type"]) == "test" && Text((node["config"] as JsonObject)?["recipe"]) is ProjectVerificationRecipe or WeatherForecastRecipe;

    private static string? AdaptiveRecipes(IEnumerable<Node> nodes)
    {
        var recipes = nodes.Where(node => UsesAdaptiveVerification(node.Data))
            .Select(node => Text(node.Data["config"]!["recipe"])).ToArray();
        return recipes.Contains(ProjectVerificationRecipe) ? ProjectVerificationRecipe : recipes.FirstOrDefault();
    }

    public static (string CoderId, string[] TestIds)? ReviewRepairPath(JsonObject graph, JsonObject completed,
        string reviewerId, string snapshot, out string? blockedBy) =>
        ReviewRepairPath(Parse(graph), completed, reviewerId, snapshot, out blockedBy);

    public sealed record StagingPath(string CoderId, string[] TestIds, string ReviewerId, string DeliveryId, string PipelineId,
        string[] BeforeMerge, string[] BeforePipeline, string[] BeforeVerify);

    public static StagingPath? StagingRepairPath(JsonObject graph, JsonObject completed, JsonObject approvals, string verifyId,
        out string? blockedBy)
    {
        blockedBy = null;
        var definition = Parse(graph);
        var verify = definition.Order.Single(node => node.Id == verifyId);
        var before = definition.Order.TakeWhile(node => node != verify).ToArray();
        if (verify.Type != "action" || ActionCatalog.Parse(verify.Data["config"]!.AsObject()) is not { RepairOnFailure: true } verification ||
            ActionCatalog.ReferenceOf(verification.Inputs["revision"]) is not { Path: "revision" } pipelineInput)
            return null;

        var upstream = ActiveAncestors(before, verify, completed);
        var pipeline = before.SingleOrDefault(node => node.Id == pipelineInput.From && upstream.Contains(node) &&
            node.Type == "action" && Text(node.Data["config"]?["action"]) == "pipeline.run");
        if (pipeline is null || ActionCatalog.ReferenceOf(pipeline.Data["config"]?["inputs"]?["revision"]) is not { Path: "mergeSnapshot" } deliveryInput)
            return null;
        var beforePipeline = before.TakeWhile(node => node != pipeline).ToArray();
        var pipelineUpstream = ActiveAncestors(beforePipeline, pipeline, completed);
        var delivery = beforePipeline.SingleOrDefault(node => node.Id == deliveryInput.From && pipelineUpstream.Contains(node));
        if (delivery is null || delivery.Type != "deliver" || Text((completed[delivery.Id]?["output"] as JsonObject)?["snapshot"]) is not { } reviewed ||
            MergeRepairPath(graph, completed, approvals, delivery.Id, reviewed, out blockedBy, repeatApprovals: true) is not { } path)
            return null;

        var replaced = path.TestIds.Append(path.CoderId).Append(path.ReviewerId).Append(delivery.Id).Append(pipeline.Id).ToHashSet(StringComparer.Ordinal);
        var correctionChecks = path.TestIds.Append(path.ReviewerId).ToHashSet(StringComparer.Ordinal);
        var checkGates = before.Where(node => correctionChecks.Contains(node.Id))
            .SelectMany(node => ActiveAncestors(before.TakeWhile(candidate => candidate != node), node, completed))
            .Where(node => node.Type == "approval").ToHashSet();
        List<string> beforeMerge = [], beforeDeploy = [], beforeVerify = [];
        var gates = beforeMerge;
        foreach (var node in before.SkipWhile(node => node.Id != path.CoderId).Skip(1))
        {
            if (node == delivery)
                gates = beforeDeploy;
            else if (node == pipeline)
                gates = beforeVerify;
            if (!upstream.Contains(node) || replaced.Contains(node.Id))
                continue;
            if (node.Type == "approval" && completed[node.Id]?["output"]?["approved"] is JsonValue approval &&
                approval.TryGetValue<bool>(out var approved) && approved)
            {
                // The replay executes tests and review first. Stop before dispatch if a fresh gate would have to precede them.
                if (checkGates.Contains(node))
                {
                    blockedBy = node.Id;
                    return null;
                }
                gates.Add(node.Id);
            }
            else if (node.Type == "condition" && Text(node.Data["config"]?["source"]) == delivery.Id &&
                Text(node.Data["config"]?["path"]) == "mergeState")
                gates.Add(node.Id);
            else if (node.Type is not ("condition" or "transform") ||
                Text(node.Data["config"]?["source"]) is { } source && replaced.Contains(source))
            {
                blockedBy = node.Id;
                return null;
            }
        }
        return new StagingPath(path.CoderId, path.TestIds, path.ReviewerId, delivery.Id, pipeline.Id,
            beforeMerge.ToArray(), beforeDeploy.ToArray(), beforeVerify.ToArray());
    }

    public static (string ReviewerId, string CoderId, string[] TestIds)? MergeRepairPath(JsonObject graph,
        JsonObject completed, JsonObject approvals, string deliveryId, string snapshot, out string? blockedBy,
        bool repeatApprovals = false)
    {
        blockedBy = null;
        var definition = Parse(graph);
        var delivery = definition.Order.Single(node => node.Id == deliveryId);
        var previous = definition.Order.TakeWhile(node => node != delivery).ToArray();
        bool Succeeded(Node node) => Text(completed[node.Id]?["status"]) == "succeeded";
        string? Snapshot(Node node) => Text((completed[node.Id]?["output"] as JsonObject)?["snapshot"]);

        var coder = previous.LastOrDefault(node => node.Type == "coder" && Succeeded(node));
        if (delivery.Type != "deliver" || Text(delivery.Data["config"]?["mode"]) != "merge-pr" ||
            coder is null || Snapshot(coder) != snapshot)
            return null;

        var upstream = ActiveAncestors(previous, delivery, completed);
        var downstream = new HashSet<Node> { coder };
        var sinceCoder = previous.SkipWhile(node => node != coder).Skip(1).Where(Succeeded).ToArray();
        foreach (var node in sinceCoder)
            if (node.Incoming.Any(edge => downstream.Contains(edge.Source) && Active(edge, completed)))
                downstream.Add(node);

        var reviewer = sinceCoder.LastOrDefault(node => node.Type == "reviewer" && upstream.Contains(node));
        if (reviewer is null || Snapshot(reviewer) != snapshot || completed[reviewer.Id]?["output"] is not JsonObject review ||
            Text(review["verdict"]) != "approve" || review["findings"] is not JsonArray { Count: 0 })
            return null;

        var tests = sinceCoder.TakeWhile(node => node != reviewer).Where(node =>
            node.Type == "test" && downstream.Contains(node) && upstream.Contains(node)).ToArray();
        var beforeReviewer = previous.TakeWhile(node => node != reviewer);
        var reviewAncestors = ActiveAncestors(beforeReviewer, reviewer, completed);
        if (!tests.Any(reviewAncestors.Contains) || tests.Any(node => Snapshot(node) != snapshot))
            return null;

        var replaced = tests.Append(coder).Append(reviewer).ToHashSet();
        var replacedIds = replaced.Select(node => node.Id).ToHashSet(StringComparer.Ordinal);
        foreach (var node in previous.Append(delivery))
        {
            var config = node.Data["config"]!.AsObject();
            var completedStepWouldBecomeStale = node.Type switch
            {
                "deliver" => node != delivery,
                "action" or "subflow" => sinceCoder.Contains(node),
                "approval" => !repeatApprovals && (upstream.Contains(node) || sinceCoder.Contains(node)),
                "test" or "reviewer" or "http" or "agent" or "council" => sinceCoder.Contains(node) && !replaced.Contains(node),
                "staff" => downstream.Contains(node),
                "condition" or "transform" when node.Type == "condition" || !config.ContainsKey("value") =>
                    Text(config["source"]) is { } source && replacedIds.Contains(source),
                _ => false
            };
            if ((replaced.Contains(node) || node == delivery) && approvals.ContainsKey(node.Id) ||
                Succeeded(node) && completedStepWouldBecomeStale)
            {
                blockedBy = node.Id;
                return null;
            }
        }
        return (reviewer.Id, coder.Id, tests.Select(node => node.Id).ToArray());
    }

    private static HashSet<Node> ActiveAncestors(IEnumerable<Node> previous, Node target, JsonObject completed)
    {
        var ancestors = new HashSet<Node> { target };
        foreach (var node in previous.Append(target).Reverse())
            if (ancestors.Contains(node))
                ancestors.UnionWith(node.Incoming.Where(edge => Active(edge, completed)).Select(edge => edge.Source));
        return ancestors;
    }

    public static (string ReviewerId, string CoderId, string[] TestIds)? InitialTestRepairPath(
        JsonObject graph, JsonObject completed, string testId, string snapshot, out string? blockedBy)
    {
        blockedBy = null;
        var definition = Parse(graph);
        var failed = definition.Order.Single(node => node.Id == testId);
        if (!UsesAdaptiveVerification(failed.Data))
            return null;

        // Predict only the test chain and its next reviewer. An unresolved gate or unrelated
        // step must receive its normal workflow dispatch before any later node can execute.
        var projected = completed.DeepClone().AsObject();
        var chain = new HashSet<Node> { failed };
        projected[testId] = PredictedPass();
        foreach (var node in definition.Order.SkipWhile(node => node != failed).Skip(1))
        {
            if (!node.Incoming.Any(edge => chain.Contains(edge.Source) && Active(edge, projected)))
                return null;
            if (node.Type == "reviewer")
            {
                var path = ReviewRepairPath(definition, projected, node.Id, snapshot, out blockedBy);
                return path is { } repair && chain.All(test => repair.TestIds.Contains(test.Id, StringComparer.Ordinal))
                    ? (node.Id, repair.CoderId, repair.TestIds) : null;
            }
            if (node.Type != "test")
                return null;
            chain.Add(node);
            projected[node.Id] = PredictedPass();
        }
        return null;

        JsonObject PredictedPass() => new() { ["status"] = "succeeded", ["output"] = new JsonObject { ["snapshot"] = snapshot } };
    }

    private static (string CoderId, string[] TestIds)? ReviewRepairPath(Definition definition, JsonObject completed,
        string reviewerId, string snapshot, out string? blockedBy)
    {
        blockedBy = null;
        var reviewer = definition.Order.Single(node => node.Id == reviewerId);
        var previous = definition.Order.TakeWhile(node => node != reviewer).ToArray();
        bool Succeeded(Node node) => Text(completed[node.Id]?["status"]) == "succeeded";
        bool MatchesSnapshot(Node node) => Text((completed[node.Id]?["output"] as JsonObject)?["snapshot"]) == snapshot;
        var coder = previous.LastOrDefault(node => node.Type == "coder" && Succeeded(node));
        if (reviewer.Type != "reviewer" || coder is null || !MatchesSnapshot(coder) ||
            previous.Any(node => node.Type == "deliver" && Succeeded(node)))
            return null;

        var descendants = new HashSet<Node> { coder };
        foreach (var node in previous)
            if (Succeeded(node) && node.Incoming.Any(edge => descendants.Contains(edge.Source) && Active(edge, completed)))
                descendants.Add(node);

        var ancestors = ActiveAncestors(previous, reviewer, completed);

        var tests = previous.Where(node => node.Type == "test" && descendants.Contains(node) && ancestors.Contains(node)).ToArray();
        if (tests.Length == 0 || !tests.All(MatchesSnapshot))
            return null;

        var changedOutputs = tests.Select(node => node.Id).Append(coder.Id).ToHashSet(StringComparer.Ordinal);
        foreach (var node in previous.Where(Succeeded))
        {
            var config = node.Data["config"]!.AsObject();
            var selection = node.Type switch
            {
                "condition" => config,
                "transform" when !config.ContainsKey("value") => config,
                "http" => config["bodyFrom"] as JsonObject,
                _ => null
            };
            if (Text(selection?["source"]) is { } source && changedOutputs.Contains(source) ||
                node.Type is "approval" or "staff" or "action" or "subflow" && descendants.Contains(node) ||
                node.Type == "council" && MatchesSnapshot(node))
            {
                blockedBy = node.Id;
                return null;
            }
        }
        return (coder.Id, tests.Select(node => node.Id).ToArray());
    }

    public static async Task<JsonObject> StepAsync(JsonObject graph, JsonObject completed,
        Func<JsonObject, CancellationToken, Task<JsonObject>> execute, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var definition = Parse(graph);
        var selected = definition.Order.FirstOrDefault(node => !IsFinal(completed[node.Id]));
        if (selected is null)
            return new JsonObject { ["status"] = "completed" };

        var executors = definition.Order.ToDictionary(node => node.Id,
            node => new NodeExecutor(node, selected, definition, completed, execute), StringComparer.Ordinal);
        var builder = new WorkflowBuilder(executors[definition.Order[0].Id]);
        foreach (var node in definition.Order.Skip(1))
        {
            ExecutorBinding[] parents = node.Incoming.Select(edge => edge.Source.Id).Distinct(StringComparer.Ordinal)
                .Select(id => (ExecutorBinding)executors[id]).ToArray();
            var binding = executors[node.Id];
            if (parents.Length == 1)
            {
                var label = string.Join(" / ", node.Incoming.Select(edge => edge.When switch { true => "true", false => "false", null => "always" }));
                builder.AddEdge(parents[0], binding, label);
            }
            else
                builder.AddFanInBarrierEdge(parents, binding);
        }
        var workflow = builder.WithOutputFrom(executors[selected.Id]).Build();
        await using var run = await InProcessExecution.RunStreamingAsync(workflow, new Signal("", null), cancellationToken: cancellationToken);
        await foreach (var evt in run.WatchStreamAsync(cancellationToken))
        {
            if (evt is WorkflowOutputEvent { Data: JsonObject result })
                return result;
            if (evt is WorkflowErrorEvent error)
                throw new InvalidOperationException("The workflow runtime failed to execute this step.", error.Exception);
        }
        cancellationToken.ThrowIfCancellationRequested();
        throw new InvalidOperationException("The workflow runtime ended without a step result.");
    }

    private static Definition Parse(JsonObject graph, bool validateIdentifiers = false)
    {
        if (graph["nodes"] is not JsonArray { Count: > 0 and <= 128 } nodes || graph["edges"] is not JsonArray { Count: <= 512 } edges)
            throw Invalid("Include 1–128 nodes and up to 512 edges.");
        var byId = new Dictionary<string, Node>(StringComparer.Ordinal);
        foreach (var entry in nodes)
        {
            if (entry is not JsonObject data || Text(data["id"]) is not { Length: > 0 and <= MaxNodeIdLength } id ||
                id.Any(char.IsWhiteSpace) || validateIdentifiers && (!char.IsAsciiLetterOrDigit(id[0]) ||
                    id.Any(character => !char.IsAsciiLetterOrDigit(character) && character is not ('_' or '.' or ':' or '-'))))
                throw Invalid("Node identifiers must be 1–128 characters, start with an ASCII letter or digit, and use only ASCII letters, digits, _, ., :, or -.");
            if (Text(data["type"]) is not { } type || !NodeTypes.Contains(type))
                throw Invalid($"Node {id} has an unknown type.");
            if (data["config"] is not JsonObject config)
                throw Invalid($"Node {id} needs a configuration object.");
            CheckConfiguration(type, id, config);
            if (!byId.TryAdd(id, new Node(id, type, data)))
                throw Invalid($"Node identifier {id} is duplicated.");
        }
        var edgeKeys = new HashSet<(string, string, string?)>();
        foreach (var entry in edges)
        {
            if (entry is not JsonObject edge || Text(edge["source"]) is not { } sourceId || Text(edge["target"]) is not { } targetId ||
                !byId.TryGetValue(sourceId, out var source) || !byId.TryGetValue(targetId, out var target))
                throw Invalid("Every edge must link existing nodes.");
            var when = Text(edge["when"]);
            if (edge["when"] is not null && (when is not ("true" or "false") || source.Type is not ("condition" or "approval")))
                throw Invalid("A true or false edge must leave a condition or approval node.");
            if (!edgeKeys.Add((sourceId, targetId, when)))
                throw Invalid($"The edge from {sourceId} to {targetId} is duplicated.");
            target.Incoming.Add(new Edge(source, when is null ? null : when == "true"));
            source.Outgoing.Add(target);
        }
        if (byId.Values.Count(node => node.Type == "trigger") != 1 ||
            byId.Values.Any(node => (node.Type == "trigger") != (node.Incoming.Count == 0)))
            throw Invalid("Connect every node to one starting trigger.");

        var indegrees = byId.Values.ToDictionary(node => node.Id, node => node.Incoming.Count, StringComparer.Ordinal);
        var ready = new Queue<Node>(byId.Values.Where(node => node.Incoming.Count == 0));
        var order = new List<Node>(byId.Count);
        while (ready.TryDequeue(out var node))
        {
            order.Add(node);
            foreach (var next in node.Outgoing)
            {
                if (--indegrees[next.Id] == 0)
                    ready.Enqueue(next);
            }
        }
        if (order.Count != byId.Count)
            throw Invalid("A flow cannot contain a cycle.");

        var definition = new Definition(order);
        var ancestors = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        foreach (var node in definition.Order)
        {
            var current = new HashSet<string>(StringComparer.Ordinal);
            foreach (var edge in node.Incoming)
            {
                current.Add(edge.Source.Id);
                current.UnionWith(ancestors[edge.Source.Id]);
            }
            ancestors.Add(node.Id, current);
            var config = node.Data["config"]!.AsObject();
            var selection = node.Type switch
            {
                "transform" or "condition" => config,
                "http" => config["bodyFrom"] as JsonObject,
                _ => null
            };
            if (Text(selection?["source"]) is { } outputNode && !current.Contains(outputNode))
                throw Invalid($"Node {node.Id} must select an earlier connected node output.");
            var bindings = node.Type switch
            {
                "action" => ActionCatalog.Parse(config).Inputs,
                "subflow" => ActionCatalog.ParseSubflow(config).Inputs,
                _ => null
            };
            if (bindings?.Any(pair =>
                    ActionCatalog.ReferenceOf(pair.Value) is { } reference && !current.Contains(reference.From)) == true)
                throw Invalid($"Step {node.Id} must reference an earlier connected node output.");
            if (node.Type == "join" && node.Incoming.Select(edge => edge.Source.Id).Distinct().Count() < 2)
                throw Invalid($"Join {node.Id} needs two or more incoming steps.");
            if (node.Type == "deliver" && !HasDeliveryPath(definition, node, null))
                throw Invalid($"Delivery {node.Id} needs a connected coder → test → reviewer sequence after the final coder on that path.");
        }
        return definition;
    }

    public const int MinAgentTimeoutSeconds = 120, MaxAgentTimeoutSeconds = 1500;
    public const double MinAgentBudgetUsd = 0.5, MaxAgentBudgetUsd = 50;

    /// <summary>True when the coder is autonomous: it asks for it, or runs in agent execution (which cannot ask in v1). Otherwise absent means ask.</summary>
    public static bool IsAutonomous(JsonObject? node) =>
        Text(node?["type"]) == "coder" && (Text((node?["config"] as JsonObject)?["interaction"]) == "autonomous" || IsAgentExecution(node));

    public static bool IsAgentExecution(JsonObject? node) =>
        Text(node?["type"]) == "coder" && Text((node?["config"] as JsonObject)?["execution"]) == "agent";

    private static void CheckCoderExecution(string type, string id, JsonObject config)
    {
        if (config.ContainsKey("agentOnIntake") && (type != "coder" || Text(config["execution"]) != "agent" ||
            config["agentOnIntake"] is not JsonValue flag || !flag.TryGetValue<bool>(out _)))
            throw Invalid($"Node {id} may only set a boolean agentOnIntake on a coder with agent execution.");
        var known = new[] { "execution", "interaction", "agentLimits" }.Where(config.ContainsKey).ToArray();
        if (known.Length == 0)
            return;
        if (type != "coder")
            throw Invalid($"Node {id} cannot use {known[0]}; only coder nodes do.");
        if (config.ContainsKey("execution") && Text(config["execution"]) is not ("agent" or "prompt"))
            throw Invalid($"Coder {id} execution must be \"agent\" or \"prompt\".");
        if (config.ContainsKey("interaction") && Text(config["interaction"]) is not ("autonomous" or "ask"))
            throw Invalid($"Coder {id} interaction must be \"autonomous\" or \"ask\".");
        var agent = Text(config["execution"]) == "agent";
        if (agent && Text(config["interaction"]) == "ask")
            throw Invalid($"Coder {id} with agent execution cannot ask the owner; use autonomous interaction.");
        if (config.ContainsKey("agentLimits"))
        {
            if (!agent)
                throw Invalid($"Coder {id} uses agent limits only with agent execution.");
            if (config["agentLimits"] is not JsonObject limits || limits.Any(pair => pair.Key is not ("timeoutSeconds" or "maxBudgetUsd")))
                throw Invalid($"Coder {id} agent limits may only set timeoutSeconds and maxBudgetUsd.");
            if (limits.ContainsKey("timeoutSeconds") && (limits["timeoutSeconds"] is not JsonValue timeout ||
                !timeout.TryGetValue<int>(out var seconds) || seconds < MinAgentTimeoutSeconds || seconds > MaxAgentTimeoutSeconds))
                throw Invalid($"Coder {id} agent timeout must be an integer from {MinAgentTimeoutSeconds} to {MaxAgentTimeoutSeconds} seconds.");
            if (limits.ContainsKey("maxBudgetUsd") && (limits["maxBudgetUsd"] is not JsonValue budget ||
                !budget.TryGetValue<double>(out var usd) || !(usd >= MinAgentBudgetUsd && usd <= MaxAgentBudgetUsd)))
                throw Invalid($"Coder {id} agent budget must be a number from {MinAgentBudgetUsd} to {MaxAgentBudgetUsd} USD.");
        }
        if (!agent)
            return;
        if (Text(config["agent"]) is not ("codex" or "claude"))
            throw Invalid($"Coder {id} with agent execution must use the codex or claude agent.");
        if (new[] { "profile", "profileId", "profileRevision", "profileBindings", "mcpServers" }.Any(config.ContainsKey))
            throw Invalid($"Coder {id} with agent execution cannot use an agent profile or MCP servers.");
    }

    private static void CheckConfiguration(string type, string id, JsonObject config)
    {
        if (config.ContainsKey("githubIssueTask") && (type != "trigger" ||
            config["githubIssueTask"] is not JsonValue marker || !marker.TryGetValue<bool>(out _)))
            throw Invalid($"Node {id} may only use a boolean GitHub issue task setting on the starting trigger.");
        if (config.ContainsKey("repositoryGrantId") &&
            (type is not ("trigger" or "deliver") || !Guid.TryParse(Text(config["repositoryGrantId"]), out var grant) || grant == Guid.Empty))
            throw Invalid($"Node {id} needs a valid checkout or pull-request repository grant.");
        if (config.ContainsKey("repositoryRef") && (type != "trigger" || !config.ContainsKey("repositoryGrantId") ||
            Text(config["repositoryRef"]) is not { Length: > 0 and <= 256 }))
            throw Invalid($"Node {id} needs a repository grant and valid reference.");
        CheckCoderExecution(type, id, config);
        if (type == "staff")
        {
            if (!Guid.TryParse(Text(config["profileId"]), out var profileId) || profileId == Guid.Empty ||
                config["profileRevision"] is not JsonValue revision || !revision.TryGetValue<int>(out var version) || version <= 0)
                throw Invalid($"Staff node {id} needs a saved profile and revision.");
            if (Text(config["prompt"]) is not { Length: > 0 and <= 16_384 } task || string.IsNullOrWhiteSpace(task) ||
                task.Any(character => char.IsControl(character) && character is not ('\r' or '\n' or '\t')))
                throw Invalid($"Staff node {id} needs a task of up to 16,384 characters.");
            if (config["sourceConnection"] is not null)
                throw Invalid($"Staff node {id} does not use a repository connection.");
        }
        if (type == "council" && config.TryGetPropertyValue("mode", out var councilMode) && Text(councilMode) != CodexOnlyCouncilMode)
            throw Invalid($"Council {id} must omit mode for Codex and Claude or use '{CodexOnlyCouncilMode}'.");
        if (type is "coder" or "reviewer" or "council" && config["taskBrief"] is not null &&
            (Text(config["taskBrief"]) is not { Length: > 0 and <= 4_000 } brief || string.IsNullOrWhiteSpace(brief) ||
             brief.Any(character => char.IsControl(character) && character is not ('\r' or '\n' or '\t'))))
            throw Invalid($"Node {id} needs a workflow brief of up to 4,000 characters.");
        foreach (var field in new[] { "connection", "sourceConnection" })
        {
            if (config[field] is not null && Text(config[field]) is not { Length: <= 120 })
                throw Invalid($"Node {id} needs a text {field} alias of up to 120 characters.");
        }
        if (config["connections"] is not null && (config["connections"] is not JsonObject { Count: <= 16 } aliases ||
            aliases.Any(pair => Text(pair.Value) is not { Length: > 0 and <= 120 })))
            throw Invalid($"Node {id} needs named connection aliases.");
        if (type is "transform" or "condition")
            CheckSelection(id, config);
        if (type == "transform" && config.ContainsKey("parseJson") &&
            (config["parseJson"] is not JsonValue parse || !parse.TryGetValue<bool>(out _)))
            throw Invalid($"Transform {id} needs a boolean parseJson setting.");
        if (type == "condition" && config["operator"] is not null && Text(config["operator"]) is not ("equals" or "notEquals" or "exists" or "truthy"))
            throw Invalid($"Condition {id} has an unknown operator.");
        if (type == "http" && config.TryGetPropertyValue("bodyFrom", out var bodyFrom))
        {
            if (bodyFrom is not JsonObject selection || config.ContainsKey("body"))
                throw Invalid($"HTTP node {id} must choose either a fixed JSON body or a bodyFrom selection.");
            CheckSelection(id, selection);
        }
    }

    private static void CheckSelection(string id, JsonObject config)
    {
        if (config["source"] is not null && Text(config["source"]) is not { Length: > 0 and <= MaxNodeIdLength } ||
            config["path"] is not null && Text(config["path"]) is not { Length: <= 512 })
            throw Invalid($"Node {id} must use text for its source and path.");
    }

    private static bool HasDeliveryPath(Definition graph, Node delivery, JsonObject? completed)
    {
        // All coder nodes write the same run checkout, even on different active branches.
        var beforeDelivery = graph.Order.TakeWhile(node => node != delivery).ToArray();
        var latestCoder = completed is null ? null : beforeDelivery.LastOrDefault(node =>
            node.Type == "coder" && Text(completed[node.Id]?["status"]) == "succeeded");
        var latestSnapshot = latestCoder is null ? null : Text((completed![latestCoder.Id]?["output"] as JsonObject)?["snapshot"]);
        var progress = new Dictionary<string, int>(StringComparer.Ordinal);
        int Previous(Node node) => node.Incoming.Where(edge => completed is null || Active(edge, completed))
            .Select(edge => progress[edge.Source.Id]).DefaultIfEmpty(0).Max();
        foreach (var node in beforeDelivery)
        {
            var previous = Previous(node);
            var succeeded = completed is null || Text(completed[node.Id]?["status"]) == "succeeded";
            if (succeeded)
            {
                previous = node.Type switch
                {
                    "coder" => completed is null || node == latestCoder ? 1 : 0,
                    "test" when previous == 1 && MatchesSnapshot(node) => 2,
                    "reviewer" when previous == 2 && MatchesSnapshot(node) => 3,
                    _ => previous
                };
            }
            progress.Add(node.Id, previous);
        }
        return Previous(delivery) == 3;

        bool MatchesSnapshot(Node node) => latestSnapshot is null ||
            Text((completed![node.Id]?["output"] as JsonObject)?["snapshot"]) == latestSnapshot;
    }

    private static bool Active(Edge edge, JsonObject completed)
    {
        return ActiveResult(edge, completed[edge.Source.Id]);
    }

    private static bool ActiveResult(Edge edge, JsonNode? result)
    {
        if (result is not JsonObject || Text(result["status"]) != "succeeded")
            return false;
        if (edge.When is null && edge.Source.Type != "approval")
            return true;
        var expected = edge.When ?? true;
        var value = edge.Source.Type == "approval" && result["output"] is JsonObject approval ? approval["approved"] : result["output"];
        return value is JsonValue boolean && boolean.TryGetValue<bool>(out var actual) && actual == expected;
    }

    private static string? Text(JsonNode? value) => value is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;
    private static ArgumentException Invalid(string message) => new(message, "graph");

    private sealed record Definition(List<Node> Order);
    private sealed record Node(string Id, string Type, JsonObject Data)
    {
        public List<Edge> Incoming { get; } = [];
        public List<Node> Outgoing { get; } = [];
    }
    private sealed record Edge(Node Source, bool? When);
    private static bool IsFinal(JsonNode? result) => Text(result?["status"]) is "succeeded" or "skipped";
    private sealed record Signal(string NodeId, JsonNode? Result);

    private sealed class NodeExecutor(Node node, Node selected, Definition graph, JsonObject completed,
        Func<JsonObject, CancellationToken, Task<JsonObject>> execute) : Executor<Signal>(node.Id)
    {
        private readonly Dictionary<string, JsonNode?> incoming = new(StringComparer.Ordinal);
        private readonly int parentCount = node.Incoming.Select(edge => edge.Source.Id).Distinct(StringComparer.Ordinal).Count();
        private bool entered;

        protected override ProtocolBuilder ConfigureProtocol(ProtocolBuilder protocol) =>
            base.ConfigureProtocol(protocol).SendsMessage<Signal>().YieldsOutput<JsonObject>();

        public override async ValueTask HandleAsync(Signal signal, IWorkflowContext context, CancellationToken cancellationToken)
        {
            lock (incoming)
            {
                // MAF's fan-in barrier releases one message per predecessor. Collect the entire batch before evaluating branches.
                if (parentCount > 0)
                    incoming.TryAdd(signal.NodeId, signal.Result);
                if (entered || incoming.Count != parentCount)
                    return;
                entered = true;
            }

            if (node != selected)
            {
                if (IsFinal(completed[node.Id]))
                    await context.SendMessageAsync(new Signal(node.Id, completed[node.Id]), cancellationToken);
                return;
            }

            JsonObject result;
            if (parentCount != 0 && !node.Incoming.Any(edge => ActiveResult(edge, incoming[edge.Source.Id])))
                result = Result(node, "skipped", null);
            else if (node.Type == "deliver" && !HasDeliveryPath(graph, node, completed))
                result = Result(node, "failed", new JsonObject { ["summary"] = "Delivery requires successful coder, test, and reviewer steps on an active path from the latest successful coder." });
            else
            {
                var outcome = await execute(node.Data.DeepClone().AsObject(), cancellationToken);
                var status = Text(outcome["status"]);
                if (status is not ("succeeded" or "failed" or "waiting_connection" or "waiting_approval") &&
                    (node.Type is not ("action" or "deliver" or "subflow") || status is not ("waiting_external" or "interrupted")) ||
                    node.Type == "condition" && status == "succeeded" &&
                    (outcome["output"] is not JsonValue value || !value.TryGetValue<bool>(out _)))
                    throw new InvalidOperationException("A workflow step returned an invalid outcome.");
                result = Result(node, status, outcome["output"]);
            }
            await context.YieldOutputAsync(result, cancellationToken);
        }

        private static JsonObject Result(Node node, string status, JsonNode? output) =>
            new() { ["nodeId"] = node.Id, ["status"] = status, ["output"] = output?.DeepClone() };
    }
}
