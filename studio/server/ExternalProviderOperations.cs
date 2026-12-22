using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Globalization;

namespace Studio.Server;

internal sealed partial class ExternalActions
{
    private static async Task ValidateJiraTaskSite(Provider provider, CancellationToken ct)
    {
        var cloud = Field(provider.Config, "cloudId", 40);
        var site = IntegrationDiscovery.JiraSiteOrigin(Read(provider.Config["siteUrl"]));
        if (!Guid.TryParse(cloud, out var expected) || site is null)
            throw ApiError.BadRequest("Select the Jira Cloud site identified by this task connection.");
        var authorized = (await provider.Call(HttpMethod.Get, "https://api.atlassian.com/oauth/token/accessible-resources", ct)).Body as JsonArray;
        var matches = authorized?.OfType<JsonObject>().Where(entry => Guid.TryParse(Read(entry["id"]), out var id) && id == expected).Take(2).ToArray();
        if (matches is not { Length: 1 } || IntegrationDiscovery.JiraSiteOrigin(Read(matches[0]["url"])) != site)
            throw ApiError.BadRequest("The registered Jira site and Cloud ID do not identify the same site for this provider account.");
    }

    private static string OriginTask(Provider provider, JsonObject trigger, JsonObject inputs)
    {
        var identity = trigger["taskIdentity"] as JsonObject;
        var task = Field(inputs, "taskId", 100);
        if (identity is null || !Guid.TryParse(Read(identity["resourceId"]), out var origin) || origin != provider.Resource.Id ||
            !string.Equals(Read(identity["taskId"]), task, StringComparison.Ordinal))
            throw ApiError.BadRequest("The selected update must identify the exact task and project that triggered the workflow.");
        return task;
    }

    private async Task<ActionOutcome> UpdateTask(Provider provider, JsonObject trigger, JsonObject inputs, Guid operation, bool reconcile,
        CancellationToken ct)
    {
        var task = OriginTask(provider, trigger, inputs);
        var status = Field(inputs, "status", 40);
        var mapped = Read((provider.Config["statusMap"] as JsonObject)?[status]) ??
            throw ApiError.BadRequest("The destination has no provider status mapping for this value.");
        var output = new JsonObject { ["taskId"] = task, ["status"] = status };

        if (provider.Resource.Provider == "jira")
        {
            var project = Field(provider.Config, "projectKey");
            if (!JiraIssue().IsMatch(task) || !task.StartsWith(project + "-", StringComparison.Ordinal))
                throw ApiError.BadRequest("The Jira issue is outside the registered project.");
            await ValidateJiraTaskSite(provider, ct);
            var path = $"https://api.atlassian.com/ex/jira/{Escape(Field(provider.Config, "cloudId"))}/rest/api/3/issue/{Escape(task)}";
            if (Read(provider.Config["siteUrl"]) is { } site)
                output["url"] = site.TrimEnd('/') + "/browse/" + Escape(task);
            async Task<string?> Current()
            {
                var result = (await provider.Call(HttpMethod.Get, path + "?fields=status,project", ct)).Body as JsonObject;
                if (Read(result?["key"]) != task || Read(result?["fields"]?["project"]?["key"]) != project)
                    throw new ProviderFailure("Jira returned a different issue or project.");
                return Read(result?["fields"]?["status"]?["name"]);
            }
            var current = await Current();
            if (current != mapped)
            {
                if (reconcile)
                    return Result("uncertain", "Jira has not confirmed the selected transition.", output: output);
                var transitions = (await provider.Call(HttpMethod.Get, path + "/transitions", ct)).Body?["transitions"] as JsonArray;
                var matches = transitions?.OfType<JsonObject>().Where(item => Read(item["to"]?["name"]) == mapped &&
                    item["isAvailable"]?.GetValue<bool>() != false).ToArray();
                if (matches is not { Length: 1 } || Read(matches[0]["id"]) is not { } id)
                    return Result("blocked", "Jira does not offer one available transition to the mapped status.", output: output);
                if (await TaskOrigin.RequiresFence(store, provider.Resource, ct))
                {
                    var account = (await provider.Call(HttpMethod.Get,
                        $"https://api.atlassian.com/ex/jira/{Escape(Field(provider.Config, "cloudId"))}/rest/api/3/myself", ct)).Body;
                    if (Read(account?["accountId"]) is not { Length: > 0 and <= 200 } actor || current is null)
                        return Result("blocked", "Jira did not confirm the status and account needed to suppress the update webhook.", output: output);
                    await TaskOrigin.Expect(store, provider.Resource, operation, task, current, mapped, actor, null, ct);
                }
                await provider.Call(HttpMethod.Post, path + "/transitions", ct, new { transition = new { id } });
                if (await Current() != mapped)
                    return Result("uncertain", "Jira accepted the transition but has not confirmed its final status.", output: output);
            }
        }
        else if (provider.Resource.Provider == "azure-devops")
        {
            if (!NumericTask().IsMatch(task))
                throw ApiError.BadRequest("Use the exact Azure Boards work item number.");
            var path = provider.Azure + $"/_apis/wit/workitems/{task}";
            output["url"] = provider.Azure + "/_workitems/edit/" + task;
            if (reconcile && await TaskOrigin.ReadAzure(store, operation, ct) is { } receipt)
            {
                var observed = await InspectAzureReceipt(provider, receipt, ct);
                if (observed != TaskOrigin.AzureProof.Unknown)
                    await TaskOrigin.FinishAzure(store, operation, observed);
                return observed switch
                {
                    TaskOrigin.AzureProof.Applied => Result("succeeded", "Azure Boards confirmed Studio's status update in the work item history.", output: output),
                    TaskOrigin.AzureProof.Released => Result("blocked", "Azure Boards confirmed a different status update. The original webhook can run normally.", output: output),
                    _ => Result("uncertain", "Azure Boards has not yet confirmed who wrote the saved revision. Recheck the work item history before retrying.", output: output)
                };
            }
            async Task<JsonObject> Current()
            {
                var item = (await provider.Call(HttpMethod.Get, path + "?fields=System.State,System.TeamProject&api-version=7.1", ct)).Body
                    as JsonObject;
                if (item is null || Number(item["id"]).ToString() != task ||
                    !string.Equals(Read(item["fields"]?["System.TeamProject"]), Field(provider.Config, "project"), StringComparison.OrdinalIgnoreCase))
                    throw new ProviderFailure("Azure DevOps returned a work item outside the registered project.");
                return item;
            }
            var current = await Current();
            var currentState = Read(current["fields"]?["System.State"]);
            if (currentState != mapped)
            {
                if (reconcile)
                    return Result("uncertain", "Azure Boards has not confirmed the selected status.", output: output);
                var rev = ExternalResources.PositiveId(current["rev"]);
                if (rev is null || rev == int.MaxValue || currentState is null)
                    return Result("blocked", "Azure Boards did not return a verified current state and revision.", output: output);
                var fenced = await TaskOrigin.RequiresFence(store, provider.Resource, ct);
                var marker = fenced ? $"Studio operation {operation:N} ({Guid.NewGuid():N})" : null;
                if (fenced)
                    await TaskOrigin.Expect(store, provider.Resource, operation, task, currentState, mapped, null, rev + 1, ct, marker);
                List<object> operations =
                [
                    new { op = "test", path = "/rev", value = rev.Value },
                    new { op = "add", path = "/fields/System.State", value = mapped }
                ];
                if (marker is not null)
                    operations.Add(new { op = "add", path = "/fields/System.History", value = marker });
                var proof = TaskOrigin.AzureProof.Unknown;
                try
                {
                    var updated = (await provider.Call(HttpMethod.Patch, path + "?api-version=7.1", ct, operations,
                        media: "application/json-patch+json")).Body;
                    var applied = updated is JsonObject item && Number(item["id"]).ToString(CultureInfo.InvariantCulture) == task &&
                        ExternalResources.PositiveId(item["rev"]) == rev + 1 && Read(item["fields"]?["System.State"]) == mapped;
                    if (!applied)
                        return Result("uncertain", "Azure Boards did not confirm the exact updated work item revision and status.", output: output);
                    proof = TaskOrigin.AzureProof.Applied;
                }
                catch (ProviderFailure error) when (!error.Uncertain && error.Status is 400 or 401 or 403 or 404 or 409 or 412 or 422)
                {
                    proof = TaskOrigin.AzureProof.Released;
                    throw;
                }
                finally
                {
                    // An ambiguous response keeps the callback pending while an exact revision read verifies the marker.
                    if (fenced)
                        await TaskOrigin.FinishAzure(store, operation, proof);
                }
            }
        }
        else
        {
            if (!NumericTask().IsMatch(task))
                throw ApiError.BadRequest("Use the exact GitHub issue number.");
            var path = provider.GitHubApi + "/issues/" + task;
            output["url"] = provider.GitHubWeb + "/issues/" + task;
            var statuses = provider.Config["statusMap"]!.AsObject().Select(pair => Read(pair.Value)!).ToHashSet(StringComparer.OrdinalIgnoreCase);
            async Task<HashSet<string>> Current()
            {
                var issue = (await provider.Call(HttpMethod.Get, path, ct)).Body as JsonObject;
                if (issue is null || Number(issue["number"]).ToString() != task ||
                    !string.Equals(Read(issue["repository_url"]), provider.GitHubApi, StringComparison.OrdinalIgnoreCase) ||
                    issue["pull_request"] is not null || issue["labels"] is not JsonArray labels)
                    throw new ProviderFailure("GitHub did not return the registered issue.");
                return labels.OfType<JsonObject>().Select(label => Read(label["name"]))
                    .Where(label => label is not null && statuses.Contains(label)).Select(label => label!)
                    .ToHashSet(StringComparer.OrdinalIgnoreCase);
            }
            var labels = await Current();
            if (labels.Count != 1 || !labels.Contains(mapped))
            {
                if (reconcile)
                    return Result("uncertain", "GitHub has not confirmed exactly one mapped status label.", output: output);
                if (!labels.Contains(mapped))
                {
                    if (await TaskOrigin.RequiresFence(store, provider.Resource, ct))
                    {
                        var account = (await provider.Call(HttpMethod.Get, "https://api.github.com/user", ct)).Body;
                        var actor = Number(account?["id"]).ToString(CultureInfo.InvariantCulture);
                        await TaskOrigin.Expect(store, provider.Resource, operation, task, "", mapped, actor, null, ct);
                    }
                    await provider.Call(HttpMethod.Post, path + "/labels", ct, new { labels = new[] { mapped } });
                }
                foreach (var old in labels.Where(label => !string.Equals(label, mapped, StringComparison.OrdinalIgnoreCase)))
                    await provider.Call(HttpMethod.Delete, path + "/labels/" + Escape(old), ct, allowMissing: true);
                labels = await Current();
                if (labels.Count != 1 || !labels.Contains(mapped))
                    return Result("uncertain", "GitHub has not confirmed exactly one mapped status label.", output: output);
            }
        }
        return Result("succeeded", "The provider confirmed the status of the originating task.", output: output);
    }

    private static async Task<ActionOutcome> RunPipeline(Provider provider, JsonObject inputs, Guid operation,
        JsonObject? receipt, bool reconcile, CancellationToken ct)
    {
        var sha = Revision(inputs["revision"]);
        var registered = Field(provider.Config, "ref");
        var reference = ExternalResources.ReadRef(Read(inputs["ref"]) ?? registered);
        if (reference != registered)
            throw ApiError.BadRequest("The pipeline input ref must match the registered deployment ref.");
        var github = provider.Resource.Provider == "github";
        var parameters = new Dictionary<string, string> { ["studio_revision"] = sha, ["studio_operation"] = operation.ToString() };
        string endpoint;
        long pipelineId;
        if (github)
        {
            var workflow = provider.GitHubApi + "/actions/workflows/" + Escape(Field(provider.Config, "workflow"));
            var registeredWorkflow = (await provider.Call(HttpMethod.Get, workflow, ct)).Body;
            if (Read(registeredWorkflow?["state"]) != "active")
                return Result("blocked", "Enable the registered GitHub Actions workflow before dispatch.", receipt);
            pipelineId = Number(registeredWorkflow?["id"]);
            endpoint = provider.GitHubApi + "/actions/runs";
            if (receipt is null && !reconcile)
            {
                var refName = reference["refs/".Length..];
                var tip = (await provider.Call(HttpMethod.Get, provider.GitHubApi + "/git/ref/" + EscapePath(refName), ct)).Body;
                if (Read(tip?["ref"]) != reference || Read(tip?["object"]?["type"]) != "commit" || Read(tip?["object"]?["sha"]) != sha)
                    return Result("blocked", "The registered GitHub ref no longer points to the requested merge commit.");
                var dispatched = await provider.Call(HttpMethod.Post, workflow + "/dispatches", ct,
                    new { @ref = refName[(refName.IndexOf('/') + 1)..], inputs = parameters });
                if (dispatched.Status != 200 || PositiveNumber(dispatched.Body?["workflow_run_id"]) is not { } runId)
                    return Result("uncertain", "GitHub accepted the dispatch without returning an exact run ID.");
                return Result("pending", "GitHub queued the verified deployment request.", PipelineReceipt(runId, sha, reference),
                    PipelineOutput(runId, sha, provider.GitHubWeb + "/actions/runs/" + runId));
            }
        }
        else
        {
            pipelineId = Number(provider.Config["pipelineId"]);
            endpoint = provider.Azure + $"/_apis/pipelines/{pipelineId}/runs";
            if (receipt is null && !reconcile)
            {
                var run = await provider.Call(HttpMethod.Post, endpoint + "?api-version=7.1", ct, new
                {
                    resources = new { repositories = new { self = new { refName = reference, version = sha } } },
                    templateParameters = parameters
                });
                var runId = Number(run.Body?["id"]);
                return Result("pending", "Azure Pipelines queued deployment for the requested commit.", PipelineReceipt(runId, sha, reference),
                    PipelineOutput(runId, sha, provider.Azure + "/_build/results?buildId=" + runId));
            }
        }
        if (receipt is null)
            return Result("uncertain", "No exact run ID was recorded. Verify the dispatch in the provider before starting another.");
        if (Read(receipt["revision"]) != sha || Read(receipt["ref"]) != reference)
            return Result("blocked", "The saved deployment receipt identifies a different revision or ref.", receipt);
        var id = Number(receipt["runId"]);
        var observed = (await provider.Call(HttpMethod.Get, endpoint + "/" + id + (github ? "" : "?api-version=7.1"), ct)).Body as JsonObject;
        var url = github ? provider.GitHubWeb + "/actions/runs/" + id : provider.Azure + "/_build/results?buildId=" + id;
        var output = PipelineOutput(id, sha, url);
        var observedRevision = github ? Read(observed?["head_sha"]) : Read(observed?["resources"]?["repositories"]?["self"]?["version"]);
        var observedState = Read(observed?[github ? "status" : "state"]);
        if (Number(observed?["id"]) != id || Number(github ? observed?["workflow_id"] : observed?["pipeline"]?["id"]) != pipelineId ||
            (github && Read(observed?["event"]) != "workflow_dispatch"))
            return Result("uncertain", "The provider returned a different pipeline run.", receipt, output);
        if (observedRevision is not null && observedRevision != sha)
            return Result("blocked", "The provider ran a different commit. Deployment verification has stopped.", receipt, output);
        if (observedState != "completed")
            return Result("pending", "The provider is still running the deployment.", receipt, output);
        var conclusion = Read(observed?[github ? "conclusion" : "result"]);
        output["conclusion"] = conclusion;
        if (observedRevision != sha)
            return Result("blocked", "The pipeline did not report the exact deployed commit.", receipt, output);
        return conclusion == (github ? "success" : "succeeded")
            ? Result("succeeded", "The provider confirmed successful deployment of the exact commit.", receipt, output)
            : Result("failed", "The provider pipeline completed without a successful deployment.", receipt, output);
    }

    private static JsonObject PipelineReceipt(long id, string sha, string reference) =>
        new() { ["runId"] = id, ["revision"] = sha, ["ref"] = reference };

    private static JsonObject PipelineOutput(long id, string sha, string url) =>
        new() { ["runId"] = id, ["revision"] = sha, ["url"] = url };

    private static async Task<ActionOutcome> Notify(Provider provider, JsonObject inputs, Guid operation, JsonObject? receipt,
        bool reconcile, CancellationToken ct)
    {
        var message = EvidenceText(inputs);
        if (message is null || string.IsNullOrWhiteSpace(message) || message.Length > 12_000 || message.Any(character =>
            char.IsControl(character) && character is not ('\r' or '\n' or '\t')))
            throw ApiError.BadRequest("Provide notification text of up to 12,000 characters.");
        if (provider.ContainsToken(message))
            throw ApiError.BadRequest("The notification contains a provider credential.");
        if (reconcile)
            return Read(receipt?["messageId"]) is { } prior
                ? Result("succeeded", "The provider already confirmed the message.", receipt, new JsonObject { ["messageId"] = prior })
                : Result("uncertain", "No exact message receipt was recorded. Check the destination before sending again.");
        string? messageId;
        if (provider.Resource.Provider == "slack")
        {
            var channel = Field(provider.Config, "channelId");
            var response = (await provider.Call(HttpMethod.Post, "https://slack.com/api/chat.postMessage", ct,
                new { channel, text = message, mrkdwn = false, unfurl_links = false, unfurl_media = false })).Body;
            if (response?["ok"]?.GetValue<bool>() != true)
                return Result("blocked", "Slack declined the message. Check channel access and the connection’s posting permission.");
            messageId = Read(response["channel"]) == channel ? Read(response["ts"]) : null;
        }
        else
        {
            var graph = "https://graph.microsoft.com/v1.0";
            var destination = Read(provider.Config["chatId"]) is { } chat
                ? "/chats/" + Escape(chat)
                : $"/teams/{Escape(Field(provider.Config, "teamId"))}/channels/{Escape(Field(provider.Config, "channelId"))}";
            var response = (await provider.Call(HttpMethod.Post, graph + destination + "/messages", ct,
                new { body = new { content = message, contentType = "text" } })).Body;
            messageId = Read(response?["id"]);
        }
        if (messageId is not { Length: > 0 and <= 250 } || messageId.Any(char.IsControl))
            return Result("uncertain", "The provider did not confirm the exact message receipt.");
        var confirmed = new JsonObject { ["messageId"] = messageId, ["operationId"] = operation.ToString() };
        return Result("succeeded", "The provider confirmed the notification.", confirmed, new JsonObject { ["messageId"] = messageId });
    }

    [GeneratedRegex(@"\A[A-Z][A-Z0-9_]*-[1-9][0-9]*\z", RegexOptions.CultureInvariant)]
    private static partial Regex JiraIssue();

    [GeneratedRegex(@"\A[1-9][0-9]{0,9}\z", RegexOptions.CultureInvariant)]
    private static partial Regex NumericTask();
}
