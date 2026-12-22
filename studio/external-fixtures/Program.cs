using System.Net;
using System.Text;
using System.Text.Json.Nodes;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;
using Studio.Engine;
using Studio.Server;

if (args is ["github-webhook-provider"])
{
    await GitHubWebhookProviderFixtures.Run();
    return;
}

if (args is ["staging-correction"])
{
    await StagingCorrectionFixtures.Run();
    return;
}

if (args is ["deployment-yaml"])
{
    var templates = new JsonObject();
    foreach (var github in new[] { true, false })
        foreach (var mode in new[] { "kubernetes", "compose", "ssh" })
            templates[(github ? "github" : "azure") + ":" + mode] = ExternalActions.DeploymentYaml(DeploymentConfig(github, mode), github);
    Console.WriteLine(templates.ToJsonString());
    return;
}

Environment.SetEnvironmentVariable("STUDIO_HTTP_TARGETS", "https://staging.test");
var settings = new Settings();
settings.CheckServer();
await using var store = new Store(settings);
await store.Initialize(default);
await GitHubWebhookProviderFixtures.SelectConnections(store);
var project = Guid.NewGuid();
using var services = new ServiceCollection().BuildServiceProvider();
var requests = new Fixture();
var actions = new ExternalActions(store, settings, requests, services);
await using var db = await store.Open(default);
await db.Execute("INSERT INTO studio_projects(id,name,source) VALUES(@p0,'Fixture', '{\"kind\":\"empty\"}'::jsonb)", default, project);
var fixtureUser = Guid.NewGuid();
try
{
    var sha = new string('a', 40);
    var gitHub = await Resource("pipeline", "github", new JsonObject { ["repository"] = "org/repo", ["workflow"] = "staging.yml",
        ["ref"] = "refs/heads/main" });
    var pipeline = new JsonObject { ["revision"] = sha };
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/repos/org/repo/actions/workflows/staging.yml", """{"state":"active","id":32}"""));
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/repos/org/repo/git/ref/heads/main",
        $$$"""{"ref":"refs/heads/main","object":{"type":"commit","sha":"{{{sha}}}"}}"""));
    requests.Steps.Enqueue((req, body) =>
    {
        Check((string?)body?["inputs"]?["studio_revision"] == sha, "dispatch must pin revision");
        Check(req.Headers.GetValues("X-GitHub-Api-Version").Single() == "2026-03-10", "dispatch must request exact run receipts");
        return Reply(req, "POST", "/repos/org/repo/actions/workflows/staging.yml/dispatches", """{"workflow_run_id":23214153535}""");
    });
    var attempt = Guid.NewGuid();
    var queued = await Execute("pipeline.run", gitHub, pipeline, attempt);
    Check(queued.Status == "pending" && (long?)queued.Receipt?["runId"] == 23214153535, "large provider ID must round-trip");
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/repos/org/repo/actions/workflows/staging.yml", """{"state":"active","id":32}"""));
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/repos/org/repo/actions/runs/23214153535",
        $$$"""{"id":23214153535,"workflow_id":32,"head_sha":"{{{sha}}}","status":"completed","event":"workflow_dispatch","conclusion":"success"}"""));
    Check((await Execute("pipeline.run", gitHub, pipeline, attempt, queued.Receipt, true)).Status == "succeeded",
        "provider must confirm exact SHA");

    var azure = await Resource("task", "azure-devops", new JsonObject { ["organization"] = "org", ["project"] = "Project",
        ["statusMap"] = new JsonObject { ["review"] = "In Review" } });
    var identity = new JsonObject { ["taskIdentity"] = new JsonObject { ["resourceId"] = azure.ToString(), ["taskId"] = "41" } };
    Check((await Execute("task.update", azure, new JsonObject { ["taskId"] = "42", ["status"] = "review" },
        Guid.NewGuid(), trigger: identity)).Status == "blocked", "foreign task must refuse without network");
    var (firstWatch, operationId) = await Watch(azure, "azure", "workitem.updated", "41");
    var watchedVersion = await Flows.Current(db, project, firstWatch.FlowId, default);
    var delayedWatch = firstWatch with { Id = Guid.NewGuid() };
    await AddWatch(delayedWatch);
    var recovery = new TaskOriginRecovery(store, actions, NullLogger<TaskOriginRecovery>.Instance);
    var boardsEvent = JsonNode.Parse("""
        {"eventType":"workitem.updated","resource":{"rev":28,"fields":{"System.State":{"oldValue":"Active","newValue":"In Review"}}}}
        """)!.AsObject();
    var boardsIdentity = new TaskOrigin.Identity(azure, "41");
    requests.BeforeResponse = async request =>
    {
        if (request.Method != HttpMethod.Patch)
            return;
        await using var webhook = await store.Open(default);
        Check(await TaskOrigin.RouteAzure(webhook, firstWatch, watchedVersion, boardsIdentity, boardsEvent, "raced-update", default) == TaskOrigin.AzureDelivery.Defer,
            "the pending Azure operation must durably hold the racing callback");
        Check(!await recovery.Drain(default), "a pending expected revision cannot classify its callback before the provider responds");
    };
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/org/Project/_apis/wit/workitems/41",
        """{"id":41,"rev":27,"fields":{"System.TeamProject":"Project","System.State":"Active"}}"""));
    requests.Steps.Enqueue((req, body) =>
    {
        Check((int?)body?[0]?["value"] == 27 && (string?)body?[0]?["path"] == "/rev", "patch must test the observed work item revision");
        Check((string?)body?[1]?["value"] == "In Review" && req.Content?.Headers.ContentType?.MediaType == "application/json-patch+json",
            "patch must target the mapped state and use JSON Patch");
        Check((string?)body?[2]?["path"] == "/fields/System.History" &&
            ((string?)body?[2]?["value"])?.StartsWith($"Studio operation {operationId:N} (") == true,
            "the operation-specific audit marker must share the PATCH that guards and advances the revision");
        return Reply(req, "PATCH", "/org/Project/_apis/wit/workitems/41", """{"id":41,"rev":28,"fields":{"System.State":"In Review"}}""");
    });
    Check((await Execute("task.update", azure, new JsonObject { ["taskId"] = "41", ["status"] = "review" },
        operationId, trigger: identity)).Status == "succeeded", "own task should update");
    requests.BeforeResponse = null;
    Check(await recovery.Drain(default), "the confirmed operation must resolve the held callback");
    Check(await db.One("SELECT run_id::text FROM studio_deliveries WHERE trigger_id=@p0 AND event_key='raced-update'",
        row => row.GetString(0), default, firstWatch.Id) is null, "a confirmed Studio echo must not enqueue a run");
    await db.Execute("""
        UPDATE studio_action_operations SET stage='succeeded' WHERE operation_id=@p0;
        UPDATE studio_task_status_expectations SET expires_at=now()-interval '1 hour' WHERE operation_id=@p0
        """, default, operationId);
    Check(await TaskOrigin.RouteAzure(db, delayedWatch, watchedVersion, boardsIdentity, boardsEvent, "late-first-delivery", default) == TaskOrigin.AzureDelivery.Suppress,
        "a delayed initial exact Azure revision remains attributable to Studio");
    Check(await TaskOrigin.RouteAzure(db, delayedWatch, watchedVersion, boardsIdentity, boardsEvent, "rewritten-provider-delivery-id", default) == TaskOrigin.AzureDelivery.Suppress,
        "the same exact Azure revision must stay deduplicated under a different delivery identifier");
    boardsEvent["resource"]!["rev"] = 29;
    Check(await TaskOrigin.RouteAzure(db, delayedWatch, watchedVersion, boardsIdentity, boardsEvent, "new-human-revision", default) == TaskOrigin.AzureDelivery.Deliver,
        "a genuine later revision remains eligible for the webhook workflow");

    var rejectedOp = await AddStatusOperation(operationId, "rejected-status", azure);
    requests.BeforeResponse = async request =>
    {
        if (request.Method != HttpMethod.Patch)
            return;
        await using var webhook = await store.Open(default);
        Check(await TaskOrigin.RouteAzure(webhook, firstWatch, watchedVersion, boardsIdentity, boardsEvent, "human-won-revision", default) == TaskOrigin.AzureDelivery.Defer,
            "a potentially human revision must wait for the PATCH result instead of being discarded");
    };
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/org/Project/_apis/wit/workitems/41",
        """{"id":41,"rev":28,"fields":{"System.TeamProject":"Project","System.State":"Active"}}"""));
    requests.Steps.Enqueue((req, _) => req.Method == HttpMethod.Patch
        ? new HttpResponseMessage(HttpStatusCode.PreconditionFailed) : throw new InvalidOperationException("Expected provider PATCH"));
    Check((await Execute("task.update", azure, new JsonObject { ["taskId"] = "41", ["status"] = "review" },
        rejectedOp, trigger: identity)).Status is "failed" or "blocked", "a rejected revision must not claim the callback");
    requests.BeforeResponse = null;
    Check(await recovery.Drain(default), "the provider's definitive rejection must release the human event");
    var humanVersion = await db.One("""
        SELECT r.version::text FROM studio_deliveries d JOIN studio_runs r ON r.id=d.run_id
        WHERE d.trigger_id=@p0 AND d.event_key='human-won-revision' AND r.origin->'taskIdentity'->>'taskId'='41'
        """, row => row.GetString(0), default, firstWatch.Id);
    Check(humanVersion == "1" && !await recovery.Drain(default), "the buffered callback must queue exactly once with its captured version and task");

    var candidates = new[] { Guid.NewGuid(), Guid.NewGuid() }.OrderBy(id => id.ToString("N"), StringComparer.Ordinal).ToArray();
    var lostRaceOp = await AddStatusOperation(operationId, "losing-competitor", azure, candidates[0]);
    var lostOp = await AddStatusOperation(operationId, "lost-status", azure, candidates[1]);
    string? lostMarker = null;
    var processingWinner = false;
    boardsEvent["resource"]!["rev"] = 30;
    requests.BeforeResponse = async request =>
    {
        if (request.Method != HttpMethod.Patch)
            return;
        if (!processingWinner)
        {
            processingWinner = true;
            Check((await Execute("task.update", azure, new JsonObject { ["taskId"] = "41", ["status"] = "review" },
                lostOp, trigger: identity)).Status == "uncertain", "the competing PATCH committed but lost its acknowledgement");
            return;
        }
        await using var webhook = await store.Open(default);
        Check(await TaskOrigin.RouteAzure(webhook, firstWatch, watchedVersion, boardsIdentity, boardsEvent, "lost-response", default) == TaskOrigin.AzureDelivery.Defer,
            "the callback from a committed PATCH can arrive before the transport observes failure");
        var attachedTo = await webhook.One("SELECT operation_id::text FROM studio_azure_pending_webhooks WHERE trigger_id=@p0 AND event_key='lost-response'",
            row => row.GetString(0), default, firstWatch.Id);
        Check(attachedTo == lostRaceOp.ToString(), "the callback must be attached to the candidate that will lose the revision");
    };
    for (var read = 0; read < 2; read++)
        requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/org/Project/_apis/wit/workitems/41",
            """{"id":41,"rev":29,"fields":{"System.TeamProject":"Project","System.State":"Active"}}"""));
    requests.Steps.Enqueue((req, body) =>
    {
        Check(req.Method == HttpMethod.Patch && (string?)body?[2]?["path"] == "/fields/System.History", "Expected a single correlated PATCH");
        lostMarker = (string?)body?[2]?["value"];
        Check(lostMarker?.Contains(lostOp.ToString("N"), StringComparison.Ordinal) == true, "Azure must persist the winner's marker");
        throw new HttpRequestException("response lost after Azure committed the status and audit note");
    });
    requests.Steps.Enqueue((req, body) =>
    {
        Check(req.Method == HttpMethod.Patch && ((string?)body?[2]?["value"])?.Contains(lostRaceOp.ToString("N"), StringComparison.Ordinal) == true,
            "the loser still receives the provider's definite revision conflict");
        return new HttpResponseMessage(HttpStatusCode.PreconditionFailed);
    });
    Check((await Execute("task.update", azure, new JsonObject { ["taskId"] = "41", ["status"] = "review" },
        lostRaceOp, trigger: identity)).Status is "failed" or "blocked" &&
        (await TaskOrigin.ReadAzure(store, lostRaceOp, default))?.Outcome == "released", "the losing operation must release its claim");
    requests.BeforeResponse = null;
    Check(!await recovery.Drain(default), "the echoed committed write must not queue while its receipt is unconfirmed");
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/org/Project/_apis/wit/workItems/41/revisions/30",
        """{"id":41,"rev":30,"fields":{"System.TeamProject":"Project","System.State":"In Review"}}"""));
    Check(await recovery.Probe(default) && !await recovery.Drain(default), "an uncorroborated target status must keep the callback held");
    await db.Execute("UPDATE studio_task_status_expectations SET azure_probe_at=now() WHERE operation_id=@p0", default, lostOp);
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/org/Project/_apis/wit/workItems/41/revisions/30",
        $$$"""{"id":41,"rev":30,"fields":{"System.TeamProject":"Project","System.State":"In Review","System.History":"<div>{{{lostMarker}}}</div>"}}"""));
    Check(await recovery.Probe(default) && await recovery.Drain(default),
        "recovery must find the winner for the held transition and suppress the echo without another callback or operator action");
    Check(await TaskOrigin.RouteAzure(db, firstWatch, watchedVersion, boardsIdentity, boardsEvent, "renamed-lost-response", default) == TaskOrigin.AzureDelivery.Suppress,
        "a duplicate remains suppressed after receipt recovery");
    Check((await Execute("task.update", azure, new JsonObject { ["taskId"] = "41", ["status"] = "review" },
        lostOp, trigger: identity, reconcile: true)).Status == "succeeded", "manual reconciliation uses the durable receipt without replaying PATCH");

    var crashedOp = await AddStatusOperation(operationId, "crashed-status", azure);
    var azureResource = (await ExternalResources.Find(db, project, azure, null, default))!;
    var crashedMarker = $"Studio operation {crashedOp:N} ({Guid.NewGuid():N})";
    await TaskOrigin.Expect(store, azureResource, crashedOp, "41", "Active", "In Review", null, 31, default, crashedMarker);
    boardsEvent["resource"]!["rev"] = 31;
    Check(await TaskOrigin.RouteAzure(db, firstWatch, watchedVersion, boardsIdentity, boardsEvent, "worker-crashed", default) == TaskOrigin.AzureDelivery.Defer,
        "the callback must be held durably even if the writer stops before recording a receipt");
    await db.Execute("UPDATE studio_task_status_expectations SET expires_at=now()-interval '1 hour',azure_probe_at=now() WHERE operation_id=@p0",
        default, crashedOp);
    Check(!await recovery.Drain(default), "elapsed worker expiry alone must neither discard nor enqueue the callback");
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/org/Project/_apis/wit/workItems/41/revisions/31", """
        {"id":41,"rev":31,"fields":{"System.TeamProject":"Project","System.State":"In Review"},
         "commentVersionRef":{"commentId":516,"version":1,"createdInRevision":31,"url":"https://ignored.invalid"}}
        """));
    requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/org/Project/_apis/wit/workItems/41/comments/516/versions/1",
        $$$"""{"id":516,"version":1,"text":"{{{crashedMarker}}}"}"""));
    Check(await recovery.Probe(default) && await recovery.Drain(default), "a crashed writer is recovered using the exact comment version through the fixed Azure origin");
    Check(await db.One("""
        SELECT run_id::text FROM studio_deliveries WHERE trigger_id=@p0 AND event_key IN ('lost-response','worker-crashed')
        """, row => row.GetString(0), default, firstWatch.Id) is null, "neither committed echo queues a second workflow");

    var issues = await Resource("task", "github", new JsonObject { ["repository"] = "org/repo",
        ["statusMap"] = new JsonObject { ["review"] = "review" } });
    var actorWatch = firstWatch with { Id = Guid.NewGuid(), Provider = "github", TaskResourceId = issues,
        Filter = new JsonObject { ["event"] = "labeled" } };
    await AddWatch(actorWatch);
    var actorOperation = Guid.NewGuid();
    await db.Execute("""
        INSERT INTO studio_action_operations(run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs)
        SELECT run_id,'actor-label',1,@p0,'dispatching','task.update',1,@p1,inputs FROM studio_action_operations WHERE operation_id=@p2
        """, default, actorOperation, issues, operationId);
    await TaskOrigin.Expect(store, (await ExternalResources.Find(db, project, issues, null, default))!, actorOperation, "41", "", "review",
        "100", null, default);
    var labelEvent = JsonNode.Parse("""{"action":"labeled","label":{"name":"review"},"sender":{"id":101}}""")!.AsObject();
    var issueIdentity = new TaskOrigin.Identity(issues, "41");
    Check(!await TaskOrigin.Suppressed(db, actorWatch, issueIdentity, labelEvent, "different-actor", null, default),
        "another actor's label is eligible during a Studio operation");
    labelEvent["sender"]!["id"] = 100L;
    await db.Execute("UPDATE studio_task_status_expectations SET expires_at=now()-interval '1 hour' WHERE operation_id=@p0", default, actorOperation);
    Check(!await TaskOrigin.Suppressed(db, actorWatch, issueIdentity, labelEvent, "expired-actor-event", null, default),
        "actor-only status attribution remains bounded when there is no exact provider revision");

    var cloud = Guid.NewGuid();
    var jira = await Resource("task", "jira", new JsonObject { ["cloudId"] = cloud.ToString(), ["projectKey"] = "OPS",
        ["siteUrl"] = "https://other.atlassian.net", ["statusMap"] = new JsonObject { ["review"] = "Review" } });
    var jiraIdentity = new JsonObject { ["taskIdentity"] = new JsonObject { ["resourceId"] = jira.ToString(), ["taskId"] = "OPS-41" } };
    var wrongCloud = $$$"""[{"id":"{{{cloud}}}","url":"https://correct.atlassian.net"}]""";
    foreach (var action in new[] { "task.update", "task.comment" })
    {
        requests.Steps.Enqueue((req, _) => Reply(req, "GET", "/oauth/token/accessible-resources", wrongCloud));
        var result = await Execute(action, jira, new JsonObject { ["taskId"] = "OPS-41", ["status"] = "review", ["text"] = "Evidence" },
            Guid.NewGuid(), trigger: jiraIdentity);
        Check(result.Status == "blocked" && ((string?)result.Output?["summary"])?.Contains("same site") == true,
            "the Jira resource site must match its Cloud ID before any issue mutation");
    }

    var slack = await Resource("notification", "slack", new JsonObject { ["channelId"] = "C123" });
    requests.Steps.Enqueue((req, body) =>
    {
        Check(req.RequestUri?.Host == "slack.com" && (string?)body?["channel"] == "C123", "send only to the registered channel");
        throw new HttpRequestException("lost fixture response");
    });
    var notification = new JsonObject { ["text"] = "Staging checks finished.", ["revision"] = sha };
    var notificationId = Guid.NewGuid();
    Check((await Execute("notification.send", slack, notification, notificationId)).Status == "uncertain", "ambiguous send must remain uncertain");
    Check((await Execute("notification.send", slack, notification, notificationId, reconcile: true)).Status == "uncertain",
        "reconciliation must not replay a lost message receipt");
    await VerifyDeploymentProposals(sha);
    await VerifyScreenshotLimits(sha);
    Check(requests.Steps.Count == 0, "fixture provider requests remained");
    Console.WriteLine("Provider fixtures passed: exact GitHub run receipt, live draft proposals and recovered commit integrity on both providers, Azure webhook attribution, Jira site binding, Slack reconciliation and bounded staging screenshots.");
}
finally
{
    await db.Execute("DELETE FROM studio_deliveries WHERE trigger_id IN (SELECT id FROM studio_triggers WHERE project_id=@p0)", default, project);
    await db.Execute("DELETE FROM studio_runs WHERE project_id=@p0", default, project);
    await db.Execute("DELETE FROM studio_projects WHERE id=@p0", default, project);
    await db.Execute("DELETE FROM studio_users WHERE id=@p0", default, fixtureUser);
}

async Task VerifyDeploymentProposals(string revision)
{
    foreach (var github in new[] { true, false })
    {
        var config = DeploymentConfig(github, "compose");
        var resource = await Resource("deployment", github ? "github" : "azure-devops", config);
        var operation = Guid.NewGuid();
        var inputs = new JsonObject { ["baseRevision"] = revision };
        var head = new string('b', 40);
        var other = new string('c', 40);
        var source = $"studio-pipeline/{operation:N}";
        var api = github ? "/repos/org/repo" : "/org/Project/_apis/git/repositories/Repo";
        var pull = api + (github ? "/pulls" : "/pullrequests");
        var path = github ? ".github/workflows/studio-deploy.yml" : "azure-pipelines-studio.yml";
        var yaml = ExternalActions.DeploymentYaml(config, github);
        var hash = Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(Encoding.UTF8.GetBytes(yaml)));
        var marker = $"<!-- studio-pipeline:{operation:N}:{revision}:{hash} -->";

        void Respond(string route, object response, Action<HttpRequestMessage>? check = null)
        {
            requests.Steps.Enqueue((req, _) =>
            {
                check?.Invoke(req);
                return Reply(req, "GET", route, System.Text.Json.JsonSerializer.Serialize(response));
            });
        }

        void Pull(string state, string sha, bool draft = true)
        {
            object payload = github
                ? new { number = 27, state, draft, body = marker, head = new { @ref = source, sha, repo = new { full_name = "org/repo" } },
                    @base = new { @ref = "main", repo = new { full_name = "org/repo" } } }
                : new { pullRequestId = 27, status = state, isDraft = draft, description = marker, sourceRefName = "refs/heads/" + source,
                    targetRefName = "refs/heads/main", lastMergeSourceCommit = new { commitId = sha }, repository = new { name = "Repo" } };
            Respond(pull + "/27", payload);
        }

        void VerifiedCommit(string content, string branchHead)
        {
            if (github)
            {
                Respond(api + "/git/ref/heads/" + source, new { @ref = "refs/heads/" + source, @object = new { type = "commit", sha = branchHead } });
                if (branchHead != head)
                    return;
                Respond(api + "/commits/" + head, new { sha = head, parents = new[] { new { sha = revision } },
                    files = new[] { new { filename = path, status = "added" } } });
                Respond(api + "/contents/" + path, new { type = "file", path, encoding = "base64",
                    content = Convert.ToBase64String(Encoding.UTF8.GetBytes(content)) },
                    req => Check(req.RequestUri?.Query == "?ref=" + head, "GitHub must read the exact proposal commit"));
                return;
            }
            Respond(api + "/refs", new { value = new[] { new { name = "refs/heads/" + source, objectId = branchHead } } },
                req => Check(req.RequestUri?.Query.Contains("filter=heads%2Fstudio-pipeline%2F") == true, "Azure must check the dedicated source ref"));
            if (branchHead != head)
                return;
            Respond(api + "/commits/" + head, new { commitId = head, parents = new[] { revision } });
            Respond(api + "/commits/" + head + "/changes", new { changes = new[] { new { changeType = "add", item = new { path = "/" + path } } } });
            Respond(api + "/items", new { path = "/" + path, gitObjectType = "blob", commitId = head, content },
                req => Check(req.RequestUri?.Query.Contains("versionDescriptor.version=" + head) == true &&
                    req.RequestUri.Query.Contains("includeContent=true"), "Azure must read content from the exact proposal commit"));
        }

        var open = github ? "open" : "active";
        Respond(pull, github ? (object)new[] { new { number = 27 } } : new { value = new[] { new { pullRequestId = 27 } } });
        Pull(open, head);
        VerifiedCommit(yaml, head);
        var recovered = await Execute("pipeline.propose", resource, inputs, operation, reconcile: true);
        Check(recovered.Status == "succeeded" && (string?)recovered.Receipt?["headSnapshot"] == head, "recover the intact exact draft without writes");

        Pull(open, head);
        VerifiedCommit(yaml + "# unexpected contents", head);
        Check((await Execute("pipeline.propose", resource, inputs, operation, recovered.Receipt, true)).Status == "blocked",
            "reject unexpected generated workflow contents");
        Pull(open, head);
        VerifiedCommit(yaml, other);
        Check((await Execute("pipeline.propose", resource, inputs, operation, recovered.Receipt, true)).Status == "blocked",
            "reject a source branch that moved after the pull request was observed");
        Pull(open, other);
        Check((await Execute("pipeline.propose", resource, inputs, operation, recovered.Receipt, true)).Status == "blocked",
            "reject a source commit that differs from the saved receipt");
        Pull(open, head, draft: false);
        Check((await Execute("pipeline.propose", resource, inputs, operation, recovered.Receipt, true)).Status == "blocked",
            "do not identify an opened-for-review pull request as an active draft");
        Pull(github ? "closed" : "abandoned", head);
        Check((await Execute("pipeline.propose", resource, inputs, operation, recovered.Receipt, true)).Status == "blocked",
            "closed or abandoned proposals cannot satisfy an action");
    }
}

async Task VerifyScreenshotLimits(string revision)
{
    var staging = await Resource("staging", "http", new JsonObject { ["url"] = "https://staging.test" });
    foreach (var passed in new[] { true, false })
    {
        var response = new JsonObject
        {
            ["status"] = passed ? "succeeded" : "failed",
            ["output"] = new JsonObject
            {
                ["summary"] = "Fixture checks complete.",
                ["revision"] = revision,
                ["checks"] = new JsonArray(new JsonObject { ["id"] = "feature", ["passed"] = passed,
                    ["failureKind"] = passed ? null : "assertion" }),
                ["artifacts"] = new JsonArray(new JsonObject { ["type"] = "image", ["name"] = "staging.jpg",
                    ["content"] = new string('A', 100_000) })
            }
        };
        requests.Steps.Enqueue((req, _) => Reply(req, "POST", "/execute", response.ToJsonString()));
        var result = await Execute("staging.verify", staging, new JsonObject { ["revision"] = revision }, Guid.NewGuid());
        Check(result.Status == (passed ? "succeeded" : "failed") && (bool?)result.Output?["screenshotOmitted"] == true &&
            result.Output?["checks"] is JsonArray { Count: 1 } && result.Output["artifacts"] is JsonArray { Count: 0 } &&
            Encoding.UTF8.GetByteCount(result.Output.ToJsonString()) < 64 * 1024, "optional large screenshot cannot replace staging check evidence");
        Check(passed || (string?)result.Output?["errorCode"] == "staging_assertion_failed", "preserve assertion classification after removing screenshot");
    }
}

static JsonObject DeploymentConfig(bool github, string mode)
{
    var config = new JsonObject
    {
        ["repository"] = github ? "org/repo" : "Repo", ["ref"] = "refs/heads/main", ["runner"] = "staging-runner", ["mode"] = mode,
        ["path"] = mode == "ssh" ? "/srv/deploy.sh" : "deploy.yml"
    };
    if (!github)
    {
        config["organization"] = "org";
        config["project"] = "Project";
    }
    switch (mode)
    {
        case "kubernetes":
            config["kubeContext"] = "cluster-stage";
            config["namespace"] = "project-stage";
            break;
        case "compose":
            config["composeProject"] = "project-stage";
            config["composeService"] = "web";
            break;
        case "ssh":
            config["sshHost"] = "staging.example.com";
            config["sshPort"] = 2222;
            config["sshUser"] = "deploy";
            config["sshSecret"] = "STAGING_KEY";
            config["sshHostKey"] = "ssh-ed25519 AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
            break;
    }
    return config;
}

async Task<(Triggers.Trigger, Guid)> Watch(Guid resource, string provider, string eventName, string taskId)
{
    var flowId = Guid.NewGuid();
    var runId = Guid.NewGuid();
    var operationId = Guid.NewGuid();
    await db.Execute("""
        INSERT INTO studio_users(id,username,password_hash,is_admin) VALUES(@p0,@p0::text,'fixture',true);
        INSERT INTO studio_flows(id,project_id,name,draft) VALUES(@p1,@p2,'Fixture','{}');
        INSERT INTO studio_versions(project_id,flow_id,version,revision,graph,bindings,published_by)
        VALUES(@p2,@p1,1,1,'{"nodes":[],"edges":[]}','{}',@p0);
        UPDATE studio_flows SET published_version=1 WHERE id=@p1;
        INSERT INTO studio_runs(id,project_id,flow_id,version,source,input,bindings) VALUES(@p3,@p2,@p1,1,'{"kind":"empty"}','{}','{}');
        INSERT INTO studio_action_operations(run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs)
        VALUES(@p3,'status',1,@p4,'dispatching','task.update',1,@p5,jsonb_build_object('taskId',@p6::text));
        """, default, fixtureUser, flowId, project, runId, operationId, resource, taskId);
    var trigger = new Triggers.Trigger(Guid.NewGuid(), project, flowId, "Fixture", provider, new JsonObject { ["event"] = eventName }, resource);
    await AddWatch(trigger);
    return (trigger, operationId);
}

async Task<Guid> AddStatusOperation(Guid parent, string node, Guid resource, Guid? operationId = null)
{
    var operation = operationId ?? Guid.NewGuid();
    await db.Execute("""
        INSERT INTO studio_action_operations(run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs)
        SELECT run_id,@p0,1,@p1,'dispatching','task.update',1,@p2,inputs FROM studio_action_operations WHERE operation_id=@p3
        """, default, node, operation, resource, parent);
    return operation;
}

Task<int> AddWatch(Triggers.Trigger trigger) => db.Execute("""
    INSERT INTO studio_triggers(id,project_id,flow_id,name,provider,secret,filter,task_resource_id)
    VALUES(@p0,@p1,@p2,@p3,@p4,''::bytea,@p5::jsonb,@p6)
    """, default, trigger.Id, trigger.ProjectId, trigger.FlowId, trigger.Name, trigger.Provider, trigger.Filter.ToJsonString(), trigger.TaskResourceId);

async Task<Guid> Resource(string kind, string provider, JsonObject config)
{
    var credential = Guid.NewGuid();
    var resource = Guid.NewGuid();
    var token = settings.Encrypt("provider-fixture-test-token", Connections.ConnectionContext(project, credential));
    await db.Execute("INSERT INTO studio_connections(id,project_id,name,provider,secret) VALUES(@p0,@p1,@p2,@p3,@p4)",
        default, credential, project, resource.ToString(), provider, token);
    await db.Execute("""
        INSERT INTO studio_external_resources(id,project_id,connection_id,name,kind,provider,config)
        VALUES(@p0,@p1,@p2,@p3,@p4,@p5,@p6::jsonb)
        """, default, resource, project, credential, resource.ToString(), kind, provider, config.ToJsonString());
    return resource;
}

Task<ActionOutcome> Execute(string id, Guid resource, JsonObject input, Guid operation, JsonObject? receipt = null, bool reconcile = false,
    JsonObject? trigger = null)
{
    var run = new Runs.Run(Guid.NewGuid(), Guid.NewGuid(), 1, "running", null, new(), DateTime.UtcNow, DateTime.UtcNow,
        null, null, new(), null, null, new(), new(), trigger ?? new());
    var claim = new RunQueue.Claim(Guid.NewGuid(), project, run, new(), new());
    return actions.Execute(claim, ActionCatalog.Current.Actions.Single(action => action.Id == id), resource, input, operation, receipt,
        reconcile, default);
}

static HttpResponseMessage Reply(HttpRequestMessage request, string method, string path, string content)
{
    Check(request.Method.Method == method && request.RequestUri?.AbsolutePath == path, $"unexpected provider request {request.Method} {request.RequestUri}");
    return new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(content, Encoding.UTF8, "application/json") };
}

static void Check(bool predicate, string reason)
{
    if (!predicate)
        throw new InvalidOperationException(reason);
}

internal sealed class Fixture : HttpMessageHandler, IHttpClientFactory
{
    public Queue<Func<HttpRequestMessage, JsonNode?, HttpResponseMessage>> Steps { get; } = new();
    public Func<HttpRequestMessage, Task>? BeforeResponse { get; set; }
    public HttpClient CreateClient(string name) => new(this, disposeHandler: false);

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
    {
        var body = request.Content is null ? null : JsonNode.Parse(await request.Content.ReadAsStringAsync(ct));
        if (BeforeResponse is { } before)
            await before(request);
        return Steps.Dequeue()(request, body);
    }
}
