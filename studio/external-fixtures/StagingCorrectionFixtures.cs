using System.Net;
using System.Text;
using System.Text.Json.Nodes;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;
using Studio.Engine;
using Studio.Server;

internal static class StagingCorrectionFixtures
{
    internal static async Task Run()
    {
        var settings = new Settings();
        settings.CheckServer();
        await using var store = new Store(settings);
        await store.Initialize(default);
        using var services = new ServiceCollection().BuildServiceProvider();
        await using var db = await store.Open(default);
        var owner = Guid.NewGuid();
        await db.Execute("INSERT INTO studio_users(id,username,password_hash,is_admin) VALUES(@p0,@p0::text,'fixture',true)", default, owner);

        foreach (var scenario in new[] { "recover", "exhaust", "wrong-revision", "unavailable", "no-change", "opt-out" })
        {
            using var fixture = new StagingTransport(scenario);
            var actions = new ActionOperations(store, new ExternalActions(store, settings, fixture, services), NullLogger<ActionOperations>.Instance);
            var queue = new RunQueue(store, fixture);
            RunWorker Worker() => new(queue, actions, new Subflows(store, settings), fixture, settings, NullLogger<RunWorker>.Instance,
                new RepositoryGrants(store, new IntegrationOAuth(store, settings, fixture), fixture));

            var project = Guid.NewGuid();
            var flowId = Guid.NewGuid();
            var deployment = Guid.NewGuid();
            var verification = Guid.NewGuid();
            var notification = Guid.NewGuid();
            var connection = Guid.NewGuid();
            var slack = Guid.NewGuid();
            var source = new JsonObject { ["kind"] = "git", ["location"] = "https://github.com/fixture/repo", ["ref"] = "refs/heads/main" };
            var graph = Workflow(deployment, verification, notification, scenario != "opt-out");
            Graph.Validate(graph);
            var bindings = new JsonObject { ["delivery"] = connection.ToString() };
            await db.Execute("""
                INSERT INTO studio_projects(id,name,source) VALUES(@p0,@p0::text,@p1::jsonb);
                INSERT INTO studio_connections(id,project_id,name,provider,secret) VALUES
                    (@p2,@p0,'GitHub','github',@p3),(@p4,@p0,'Slack','slack',@p5);
                INSERT INTO studio_external_resources(id,project_id,connection_id,name,kind,provider,config) VALUES
                    (@p6,@p0,@p2,'Deployment','pipeline','github','{"repository":"fixture/repo","workflow":"stage.yml","ref":"refs/heads/main"}'),
                    (@p7,@p0,NULL,'Staging','staging','http','{"url":"https://fixture.invalid/health"}'),
                    (@p8,@p0,@p4,'Notification','notification','slack','{"channelId":"C123"}');
                INSERT INTO studio_flows(id,project_id,name,draft) VALUES(@p9,@p0,'Fixture',@p10::jsonb);
                INSERT INTO studio_versions(project_id,flow_id,version,revision,graph,bindings,published_by)
                    VALUES(@p0,@p9,1,1,@p10::jsonb,@p11::jsonb,@p12);
                """, default, project, source.ToJsonString(), connection,
                settings.Encrypt("fixture-test-github-key", Connections.ConnectionContext(project, connection)), slack,
                settings.Encrypt("fixture-test-slack-key", Connections.ConnectionContext(project, slack)), deployment, verification, notification,
                flowId, graph.ToJsonString(), bindings.ToJsonString(), owner);
            var run = await Runs.Start(db, project, flowId, new Flows.Published(1, source, bindings), null,
                new JsonObject { ["task"] = "Original business requirement" }, bindings, null, default);

            var worker = Worker();
            await worker.StartAsync(default);
            try
            {
                var initialGate = await Wait(run.Id, "waiting_approval");
                Check(initialGate.PendingNodeId == "gate", "initial approval should precede deployment");
                await Approve(run.Id);
                if (scenario == "recover")
                {
                    try { await fixture.UnacknowledgedMerge.Task.WaitAsync(TimeSpan.FromSeconds(12)); }
                    catch (TimeoutException)
                    {
                        var stalled = await db.One($"SELECT {Runs.Fields} FROM studio_runs WHERE id=@p0", Runs.Read, default, run.Id);
                        throw new InvalidOperationException($"Corrected merge did not dispatch: {stalled?.Status} {stalled?.Error}\n{stalled?.Steps}");
                    }
                    await worker.StopAsync(default);
                    worker.Dispose();
                    await db.Execute("UPDATE studio_runs SET claim_expires_at=now()-interval '1 second' WHERE id=@p0 AND status='running'", default, run.Id);
                    worker = Worker();
                    await worker.StartAsync(default);
                }
                if (scenario is "recover" or "exhaust")
                {
                    var correctionGate = await Wait(run.Id, "waiting_approval");
                    Check(correctionGate.Steps["gate"]?["output"]?["snapshot"]?.GetValue<string>() == StagingTransport.Merge(1),
                        "the fresh deployment gate must be bound to the corrected merged commit");
                    Check(fixture.MergeWrites == 2 && fixture.ProbedRevisions.Count == 1, "the fresh correction gate must precede deploy and verification");
                    await Approve(run.Id);
                }
                if (scenario == "exhaust")
                {
                    var secondGate = await Wait(run.Id, "waiting_approval");
                    Check(secondGate.Steps["gate"]?["output"]?["snapshot"]?.GetValue<string>() == StagingTransport.Merge(2),
                        "each new correction must request its own decision again");
                    await Approve(run.Id);
                }

                var final = await Wait(run.Id, scenario == "recover" ? "succeeded" : "failed");
                var verify = final.Steps["verify"]!.AsObject();
                var attempts = await ActionOperations.History(db, run.Id, default);
                var expectedCycles = scenario == "exhaust" ? 2 : scenario is "recover" or "no-change" ? 1 : 0;
                Check(fixture.Checkouts.SequenceEqual(Enumerable.Range(0, expectedCycles + 1).Select(i => i == 0 ? "refs/heads/main" : StagingTransport.Merge(i - 1))),
                    $"{scenario}: coder checkouts did not match the confirmed deployed commits");
                Check(fixture.Notices.SequenceEqual(scenario == "recover" ? ["Start fixture", "staging-probe"] : ["Start fixture"]),
                    $"{scenario}: an acknowledged notification repeated or the verified result was not sent once");
                var deployments = attempts.Where(attempt => attempt.NodeId == "deploy").ToArray();
                var checks = attempts.Where(attempt => attempt.NodeId == "verify").ToArray();
                var shipped = scenario == "no-change" ? 1 : expectedCycles + 1;
                Check(deployments.Length == shipped && checks.Length == shipped && fixture.MergeWrites == shipped,
                    $"{scenario}: provider attempts were missing or duplicated");
                Check(deployments.Select(attempt => attempt.OperationId).Distinct().Count() == shipped &&
                    checks.Select(attempt => attempt.CorrectionCycle).SequenceEqual(Enumerable.Range(0, shipped)),
                    $"{scenario}: correction attempts did not have independent durable operations");
                Check(fixture.ProbedRevisions.SequenceEqual(Enumerable.Range(0, shipped).Select(StagingTransport.Merge)),
                    $"{scenario}: the staging checks did not target each exact deployed commit");
                Check(verify[StagingRepair.CheckpointField] is null, $"{scenario}: a terminal correction retained an active checkpoint");
                if (scenario == "recover")
                    Check(fixture.MergeReads == 1 && (string?)verify["repairState"] == "approved", "lost merge reply must trigger one read-only check");
                if (scenario == "exhaust")
                    Check((string?)verify["repairState"] == "exhausted", "two confirmed correction failures must exhaust the run");
                if (scenario is "wrong-revision" or "unavailable" or "opt-out")
                    Check(verify["repairHistory"] is null, $"{scenario}: non-actionable evidence started a correction");
                Console.WriteLine($"Staging correction fixture passed ({scenario}).");
            }
            finally
            {
                await worker.StopAsync(default);
                worker.Dispose();
            }
        }

        async Task<Runs.Run> Wait(Guid runId, string status)
        {
            for (var i = 0; i < 230; i++)
            {
                var row = (await db.One($"SELECT {Runs.Fields} FROM studio_runs WHERE id=@p0", Runs.Read, default, runId))!;
                if (row.Status == status)
                    return row;
                if (row.Status is "failed" or "canceled" or "succeeded" or "interrupted")
                    throw new InvalidOperationException($"Expected {status}, got {row.Status}: {row.Error}\n{row.Steps}");
                await Task.Delay(100);
            }
            throw new InvalidOperationException($"Timed out waiting for {status}.");
        }

        Task Approve(Guid id) => db.Execute("""
            UPDATE studio_runs SET status='queued',pending_node=NULL,
                steps=jsonb_set(steps,'{gate}','{"status":"succeeded","output":{"approved":true}}'),
                approvals=jsonb_set(approvals,'{gate}','{"approved":true}')
            WHERE id=@p0 AND status='waiting_approval' AND pending_node='gate'
            """, default, id);
    }

    private static JsonObject Workflow(Guid deploy, Guid verify, Guid notification, bool repair)
    {
        static JsonObject Node(string id, string kind, JsonObject? config = null) =>
            new() { ["id"] = id, ["type"] = kind, ["config"] = config ?? new JsonObject() };
        static JsonObject Action(string id, string action, Guid resource, JsonObject inputs, bool repair = false)
        {
            var config = new JsonObject { ["action"] = action, ["version"] = 1, ["resourceId"] = resource.ToString(), ["inputs"] = inputs };
            if (repair)
                config["repairOnFailure"] = true;
            return Node(id, "action", config);
        }
        static JsonObject Ref(string from, string path) => new() { ["from"] = from, ["path"] = path };
        var nodes = new JsonArray(Node("start", "trigger"), Action("notice", "notification.send", notification, new() { ["text"] = "Start fixture" }),
            Node("coder", "coder"), Node("test", "test", new() { ["recipe"] = "project" }), Node("reviewer", "reviewer"),
            Node("pr", "deliver", new() { ["mode"] = "merge-pr", ["connection"] = "delivery" }),
            Node("merged", "condition", new() { ["source"] = "pr", ["path"] = "mergeState", ["operator"] = "equals", ["value"] = "merged" }),
            Node("gate", "approval", new() { ["prompt"] = "Deploy the merged changes?" }),
            Action("deploy", "pipeline.run", deploy, new() { ["revision"] = Ref("pr", "mergeSnapshot"), ["ref"] = Ref("pr", "targetRef") }),
            Action("verify", "staging.verify", verify, new()
            {
                ["revision"] = Ref("deploy", "revision"),
                ["checks"] = new JsonArray(new JsonObject { ["id"] = "feature", ["path"] = "/feature", ["status"] = 200 })
            }, repair), Action("finished", "notification.send", notification, new() { ["text"] = Ref("verify", "summary") }));
        var edges = new JsonArray();
        for (var i = 1; i < nodes.Count; i++)
        {
            var edge = new JsonObject { ["source"] = nodes[i - 1]!["id"]!.DeepClone(), ["target"] = nodes[i]!["id"]!.DeepClone() };
            if (edge["target"]!.GetValue<string>() is "gate" or "deploy")
                edge["when"] = "true";
            edges.Add(edge);
        }
        return new JsonObject { ["nodes"] = nodes, ["edges"] = edges };
    }

    private static void Check(bool predicate, string detail)
    {
        if (!predicate)
            throw new InvalidOperationException(detail);
    }

    private sealed class StagingTransport(string scenario) : HttpMessageHandler, IHttpClientFactory
    {
        public List<string> Notices { get; } = [];
        public int MergeWrites { get; private set; }
        public int MergeReads { get; private set; }
        public TaskCompletionSource UnacknowledgedMerge { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public List<string> Checkouts { get; } = [];
        public List<string> ProbedRevisions { get; } = [];
        private readonly Dictionary<int, string> pipelines = [];
        public static string Head(int cycle) => new((char)('a' + cycle * 2), 40);
        public static string Merge(int cycle) => new((char)('b' + cycle * 2), 40);
        public HttpClient CreateClient(string name) => new(this, disposeHandler: false);

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            var body = request.Content is null ? null : JsonNode.Parse(await request.Content.ReadAsStringAsync(ct));
            var url = request.RequestUri!;
            if (url.AbsolutePath == "/execute")
                return await Broker(body!, ct);
            if (url.Host == "slack.com" && url.AbsolutePath == "/api/chat.postMessage" && request.Method == HttpMethod.Post)
            {
                Notices.Add(body!["text"]!.GetValue<string>());
                return Reply(new() { ["ok"] = true, ["ts"] = "123.456", ["channel"] = "C123" });
            }
            Check(url.Host == "api.github.com", $"Unexpected host {url.Host}");
            return url.AbsolutePath switch
            {
                "/repos/fixture/repo/actions/workflows/stage.yml" => Reply(new() { ["state"] = "active", ["id"] = 32 }),
                "/repos/fixture/repo/git/ref/heads/main" => Reply(new()
                {
                    ["ref"] = "refs/heads/main", ["object"] = new JsonObject { ["type"] = "commit", ["sha"] = Merge(MergeWrites - 1) }
                }),
                "/repos/fixture/repo/actions/workflows/stage.yml/dispatches" => Queue(body!),
                var path when path.StartsWith("/repos/fixture/repo/actions/runs/", StringComparison.Ordinal) => Poll(int.Parse(path.Split('/')[^1])),
                _ => throw new InvalidOperationException($"Unexpected provider request {request.Method} {url.AbsolutePath}")
            };
        }

        private HttpResponseMessage Queue(JsonNode body)
        {
            var sha = body["inputs"]!["studio_revision"]!.GetValue<string>();
            Check(sha == Merge(MergeWrites - 1), "pipeline launch must use the last confirmed merge commit");
            var id = pipelines.Count + 100;
            pipelines.Add(id, sha);
            return Reply(new() { ["workflow_run_id"] = id });
        }

        private HttpResponseMessage Poll(int id) => Reply(new()
        {
            ["id"] = id, ["workflow_id"] = 32, ["head_sha"] = pipelines[id], ["status"] = "completed",
            ["event"] = "workflow_dispatch", ["conclusion"] = "success"
        });

        private async Task<HttpResponseMessage> Broker(JsonNode body, CancellationToken ct)
        {
            var kind = body["node"]!["type"]!.GetValue<string>();
            var cycle = body["stagingCorrection"]?["cycle"]?.GetValue<int>() ?? 0;
            var status = "succeeded";
            var output = new JsonObject { ["summary"] = kind, ["snapshot"] = Head(cycle) };
            switch (kind)
            {
                case "coder":
                    Checkouts.Add(body["source"]!["ref"]!.GetValue<string>());
                    Check(body["input"]?["task"]?.GetValue<string>() == "Original business requirement", "the original task must remain in the coder input");
                    if (cycle > 0)
                    {
                        Check(body["repair"]?["expectedSnapshot"]?.GetValue<string>() == Merge(cycle - 1) &&
                            body["previous"]?["verify"]?["output"]?["errorCode"]?.GetValue<string>() == "staging_assertion_failed",
                            "correction coder must receive trusted failed evidence and the deployed base");
                        output["changed"] = scenario != "no-change";
                        if (scenario == "no-change")
                            output["snapshot"] = Merge(cycle - 1);
                    }
                    break;
                case "test":
                    if (cycle > 0)
                        Check(body["repair"]?["expectedSnapshot"]?.GetValue<string>() == Head(cycle), "tests must pin corrected feature HEAD");
                    break;
                case "reviewer":
                    if (cycle > 0)
                        Check(body["repair"]?["expectedSnapshot"]?.GetValue<string>() == Head(cycle), "review must pin the freshly tested feature HEAD");
                    output["verdict"] = "approve";
                    output["findings"] = new JsonArray();
                    break;
                case "deliver":
                    if (body["recheckMerge"]?.GetValue<bool>() == true)
                        MergeReads++;
                    else
                    {
                        MergeWrites++;
                        if (scenario == "recover" && cycle == 1)
                        {
                            UnacknowledgedMerge.TrySetResult();
                            await Task.Delay(Timeout.InfiniteTimeSpan, ct);
                        }
                    }
                    output["mergeState"] = "merged";
                    output["mergeSnapshot"] = Merge(cycle);
                    output["targetRef"] = "refs/heads/main";
                    output["pullRequestUrl"] = $"https://github.com/fixture/repo/pull/{cycle + 1}";
                    break;
                case "staging-probe":
                    var config = body["node"]!["config"]!;
                    var revision = config["revision"]!.GetValue<string>();
                    ProbedRevisions.Add(revision);
                    Check(config["checks"]?[0]?["id"]?.GetValue<string>() == "feature", "task verification must reuse the saved check definition");
                    if (scenario == "unavailable")
                        return new HttpResponseMessage(HttpStatusCode.ServiceUnavailable);
                    var pass = scenario == "recover" && ProbedRevisions.Count > 1;
                    status = pass ? "succeeded" : "failed";
                    output["revision"] = scenario == "wrong-revision" ? new string('f', 40) : revision;
                    output["checks"] = new JsonArray(new JsonObject
                        { ["id"] = "feature", ["passed"] = pass, ["failureKind"] = pass ? null : "assertion" });
                    break;
                default:
                    throw new InvalidOperationException($"Unexpected runner request {kind}.");
            }
            return Reply(new() { ["status"] = status, ["output"] = output });
        }

        private static HttpResponseMessage Reply(JsonObject json) => new(HttpStatusCode.OK)
        {
            Content = new StringContent(json.ToJsonString(), Encoding.UTF8, "application/json")
        };
    }
}
