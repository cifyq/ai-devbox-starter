using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Studio.Server;

internal sealed partial class ExternalActions
{
    private static async Task<ActionOutcome> ProposePipeline(Provider provider, JsonObject inputs, Guid operation, JsonObject? receipt,
        bool reconcile, CancellationToken ct)
    {
        var revision = Revision(inputs["baseRevision"]);
        var target = Field(provider.Config, "ref");
        if (!target.StartsWith("refs/heads/", StringComparison.Ordinal))
            throw ApiError.BadRequest("A deployment pull request needs a registered target branch.");
        var targetBranch = target["refs/heads/".Length..];
        var source = "studio-pipeline/" + operation.ToString("N");
        var github = provider.Resource.Provider == "github";
        var path = github ? ".github/workflows/studio-deploy.yml" : "azure-pipelines-studio.yml";
        var yaml = DeploymentYaml(provider.Config, github);
        var digest = Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(Encoding.UTF8.GetBytes(yaml)));
        var marker = $"<!-- studio-pipeline:{operation:N}:{revision}:{digest} -->";
        var repo = Field(provider.Config, "repository");
        var azureRepo = github ? "" : provider.Azure + "/_apis/git/repositories/" + Escape(repo);
        var baseApi = github ? provider.GitHubApi : azureRepo;
        var prApi = baseApi + (github ? "/pulls" : "/pullrequests");
        var version = github ? "" : "?api-version=7.1";
        var sourceRef = "refs/heads/" + source;
        var title = "Configure Studio staging deployment";
        var description = "Generated staging deployment configuration. Review the environment, runner and deployment path.\n\n" + marker;

        var expectedHead = Read(receipt?["headSnapshot"]);
        long? number = Read(receipt?["pullRequestId"]) is { } saved && long.TryParse(saved, out var parsed) && parsed > 0 ? parsed : null;
        if (receipt is not null && (number is null || Read(receipt["baseRevision"]) != revision ||
            expectedHead is not null && !Sha().IsMatch(expectedHead)))
            return Result("blocked", "The saved deployment proposal does not match the requested base and commit.", receipt);
        if (number is null)
        {
            var search = github
                ? "?state=all&head=" + Escape(repo.Split('/')[0] + ":" + source)
                : "?api-version=7.1&searchCriteria.status=all&searchCriteria.sourceRefName=" + Escape(sourceRef);
            var listing = (await provider.Call(HttpMethod.Get, prApi + search, ct)).Body;
            var rows = (github ? listing : listing?["value"]) as JsonArray ??
                throw new ProviderFailure("The provider returned an invalid pull request list.");
            if (rows.Count > 1)
                return Result("uncertain", "The provider returned multiple pull requests for the deployment proposal.");
            if (rows.Count == 1)
                number = Number(rows[0]?[github ? "number" : "pullRequestId"]);
        }
        if (number is null)
        {
            if (reconcile)
                return Result("uncertain", "No exact deployment proposal was located. Inspect the provider before starting another.");
            if (github)
            {
                var tip = (await provider.Call(HttpMethod.Get,
                    provider.GitHubApi + "/git/ref/heads/" + EscapePath(targetBranch), ct)).Body;
                if (Read(tip?["ref"]) != target || Read(tip?["object"]?["sha"]) != revision)
                    return Result("blocked", "The proposal base differs from the current registered target. Refresh the base revision.");
                var contentApi = provider.GitHubApi + "/contents/" + EscapePath(path);
                var existing = await provider.Call(HttpMethod.Get, contentApi + "?ref=" + Escape(revision), ct, allowMissing: true);
                if (existing.Status != 404)
                    return Result("blocked", "The registered target already contains a Studio workflow. Review it before replacing anything.");
                await provider.Call(HttpMethod.Post, provider.GitHubApi + "/git/refs", ct,
                    new { @ref = sourceRef, sha = revision });
                var edit = await provider.Call(HttpMethod.Put, contentApi, ct, new
                {
                    message = title, branch = source, content = Convert.ToBase64String(Encoding.UTF8.GetBytes(yaml))
                });
                expectedHead = Read(edit.Body?["commit"]?["sha"]);
                if (expectedHead is null || !Sha().IsMatch(expectedHead))
                    return Result("uncertain", "GitHub did not confirm the deployment workflow commit.");
                var opened = await provider.Call(HttpMethod.Post, prApi, ct, new
                    { title, body = description, head = source, @base = targetBranch, draft = true });
                number = Number(opened.Body?["number"]);
            }
            else
            {
                var findTarget = baseApi + "/refs?api-version=7.1&filter=" + Escape("heads/" + targetBranch);
                var refs = (await provider.Call(HttpMethod.Get, findTarget, ct)).Body?["value"] as JsonArray;
                if (refs?.OfType<JsonObject>().SingleOrDefault(row => Read(row["name"]) == target) is not { } branch ||
                    Read(branch["objectId"]) != revision)
                    return Result("blocked", "The proposal base differs from the current registered target. Refresh the base revision.");
                var exists = await provider.Call(HttpMethod.Get,
                    baseApi + "/items?api-version=7.1&path=" + Escape("/" + path) +
                    "&versionDescriptor.versionType=commit&versionDescriptor.version=" + Escape(revision), ct, allowMissing: true);
                if (exists.Status != 404)
                    return Result("blocked", "The registered target already contains a Studio pipeline. Review it before replacing anything.");
                var push = await provider.Call(HttpMethod.Post, baseApi + "/pushes" + version, ct, new
                {
                    refUpdates = new[] { new { name = sourceRef, oldObjectId = new string('0', 40) } },
                    commits = new[] { new
                    {
                        comment = title, parents = new[] { revision },
                        changes = new[] { new { changeType = "add", item = new { path = "/" + path },
                                                newContent = new { content = yaml, contentType = "rawtext" } } }
                    } }
                });
                var pushed = push.Body?["refUpdates"] as JsonArray;
                expectedHead = pushed is { Count: 1 } && Read(pushed[0]?["name"]) == sourceRef
                    ? Read(pushed[0]?["newObjectId"]) : null;
                if (expectedHead is null || !Sha().IsMatch(expectedHead) ||
                    push.Body?["commits"] is not JsonArray { Count: 1 } commits || Read(commits[0]?["commitId"]) != expectedHead)
                    return Result("uncertain", "Azure DevOps did not confirm the deployment workflow commit.");
                var opened = await provider.Call(HttpMethod.Post, prApi + version, ct,
                    new { title, description, sourceRefName = sourceRef, targetRefName = target, isDraft = true });
                number = Number(opened.Body?["pullRequestId"]);
            }
        }
        var savedReceipt = new JsonObject { ["pullRequestId"] = number.Value.ToString(), ["baseRevision"] = revision };
        if (expectedHead is not null)
            savedReceipt["headSnapshot"] = expectedHead;
        var detail = (await provider.Call(HttpMethod.Get, prApi + "/" + number + version, ct)).Body;
        var valid = github
            ? Number(detail?["number"]) == number &&
              Read(detail?["head"]?["ref"]) == source &&
              Read(detail?["base"]?["ref"]) == targetBranch &&
              string.Equals(Read(detail?["head"]?["repo"]?["full_name"]), repo, StringComparison.OrdinalIgnoreCase) &&
              string.Equals(Read(detail?["base"]?["repo"]?["full_name"]), repo, StringComparison.OrdinalIgnoreCase)
            : Number(detail?["pullRequestId"]) == number &&
              Read(detail?["sourceRefName"]) == sourceRef && Read(detail?["targetRefName"]) == target &&
              (string.Equals(Read(detail?["repository"]?["name"]), repo, StringComparison.OrdinalIgnoreCase) ||
               Guid.TryParse(repo, out var repoId) && Guid.TryParse(Read(detail?["repository"]?["id"]), out var actualRepo) && repoId == actualRepo) &&
              detail?["forkSource"] is null;
        if (!valid || Read(detail?[github ? "body" : "description"])?.Contains(marker, StringComparison.Ordinal) != true)
            return Result("uncertain", "The provider pull request differs from the recorded deployment proposal.", savedReceipt);
        var url = github ? provider.GitHubWeb + "/pull/" + number : provider.Azure + "/_git/" + Escape(repo) + "/pullrequest/" + number;
        var output = new JsonObject { ["pullRequestUrl"] = url, ["url"] = url, ["baseRevision"] = revision, ["workflowPath"] = path };
        var open = Read(detail?[github ? "state" : "status"]) == (github ? "open" : "active");
        if (!open || detail?[github ? "draft" : "isDraft"] is not JsonValue draft || !draft.TryGetValue<bool>(out var isDraft) || !isDraft)
            return Result("blocked", "The provider no longer shows this deployment proposal as an open draft pull request.", savedReceipt, output);
        var head = Read(github ? detail?["head"]?["sha"] : detail?["lastMergeSourceCommit"]?["commitId"]);
        if (head is null || !Sha().IsMatch(head))
            return Result("uncertain", "The provider has not confirmed the draft pull request's source commit.", savedReceipt, output);
        if (expectedHead is not null && head != expectedHead ||
            !await VerifyProposal(provider, baseApi, github, source, head, revision, path, yaml, ct))
            return Result("blocked", "The draft's current commit or generated workflow differs from the planned proposal.", savedReceipt, output);
        savedReceipt["headSnapshot"] = head;
        output["headSnapshot"] = head;
        return Result("succeeded", "A draft pull request contains the verified generated deployment configuration.", savedReceipt, output);
    }

    private static async Task<bool> VerifyProposal(Provider provider, string api, bool github, string source, string head, string revision,
        string path, string yaml, CancellationToken ct)
    {
        var sourceRef = "refs/heads/" + source;
        var commitApi = api + "/commits/" + head;
        if (github)
        {
            var branch = (await provider.Call(HttpMethod.Get, api + "/git/ref/heads/" + EscapePath(source), ct)).Body;
            if (Read(branch?["ref"]) != sourceRef || Read(branch?["object"]?["type"]) != "commit" || Read(branch?["object"]?["sha"]) != head)
                return false;
            var commit = (await provider.Call(HttpMethod.Get, commitApi, ct)).Body;
            if (Read(commit?["sha"]) != head || commit?["parents"] is not JsonArray { Count: 1 } parents ||
                Read(parents[0]?["sha"]) != revision || commit?["files"] is not JsonArray { Count: 1 } files ||
                Read(files[0]?["filename"]) != path || Read(files[0]?["status"]) != "added")
                return false;
            var file = (await provider.Call(HttpMethod.Get, api + "/contents/" + EscapePath(path) + "?ref=" + head, ct,
                allowMissing: true)).Body;
            if (Read(file?["type"]) != "file" || Read(file?["path"]) != path || Read(file?["encoding"]) != "base64" ||
                Read(file?["content"]) is not { } encoded)
                return false;
            try
            {
                return Convert.FromBase64String(encoded).AsSpan().SequenceEqual(Encoding.UTF8.GetBytes(yaml));
            }
            catch (FormatException)
            {
                return false;
            }
        }

        const string version = "?api-version=7.1";
        var refs = (await provider.Call(HttpMethod.Get, api + "/refs" + version + "&filter=" + Escape("heads/" + source), ct)).Body;
        var recognized = (refs?["value"] as JsonArray)?.OfType<JsonObject>()
            .Where(branch => Read(branch["name"]) == sourceRef).Take(2).ToArray();
        if (recognized is not { Length: 1 } || Read(recognized[0]["objectId"]) != head)
            return false;
        var observed = (await provider.Call(HttpMethod.Get, commitApi + version, ct)).Body;
        if (Read(observed?["commitId"]) != head || observed?["parents"] is not JsonArray { Count: 1 } lineage ||
            Read(lineage[0]) != revision)
            return false;
        var delta = (await provider.Call(HttpMethod.Get, commitApi + "/changes" + version + "&top=2", ct)).Body;
        var fullPath = "/" + path;
        if (delta?["changes"] is not JsonArray { Count: 1 } changes || Read(changes[0]?["changeType"]) != "add" ||
            Read(changes[0]?["item"]?["path"]) != fullPath)
            return false;
        var content = (await provider.Call(HttpMethod.Get, api + "/items" + version + "&path=" + Escape(fullPath) +
            "&includeContent=true&$format=json&versionDescriptor.versionType=commit&versionDescriptor.version=" + head, ct,
            allowMissing: true)).Body;
        return Read(content?["gitObjectType"]) == "blob" && Read(content?["commitId"]) == head &&
            Read(content?["path"]) == fullPath && Read(content?["content"]) == yaml;
    }

    internal static string DeploymentYaml(JsonObject config, bool github)
    {
        var path = Field(config, "path");
        var runner = JsonSerializer.Serialize(Field(config, "runner"));
        var mode = Field(config, "mode");
        var command = mode switch
        {
            "kubernetes" => $"kubectl --context '{Field(config, "kubeContext")}' --namespace '{Field(config, "namespace")}' apply -f './{path}'",
            "compose" => $"docker compose --project-name '{Field(config, "composeProject")}' -f './{path}' up -d --build" +
                         (Read(config["composeService"]) is { } service ? $" '{service}'" : ""),
            "ssh" => SshDeploy(config, path),
            _ => throw ApiError.BadRequest("Choose a supported deployment method.")
        };
        var secret = mode == "ssh" ? Field(config, "sshSecret") : null;
        var indent = new string(' ', github ? 10 : 16);
        var secretReference = github ? "${{ secrets." + secret + " }}" : "$(" + secret + ")";
        var secretLine = secret is null ? "" : "\n" + indent + "STUDIO_SSH_KEY: " + secretReference;
        var cleanCheckout = mode == "compose" ? "\n" + new string(' ', github ? 10 : 14) + "clean: true" : "";
        var azureDirectory = mode == "compose" ? "\n              workingDirectory: $(Build.SourcesDirectory)" : "";
        var script = command.Replace("\n", "\n" + indent, StringComparison.Ordinal);
        return github ? $$$"""
            name: Studio staging deployment
            run-name: Studio deployment ${{ inputs.studio_operation }}
            on:
              workflow_dispatch:
                inputs:
                  studio_revision:
                    description: Exact commit to deploy
                    required: true
                    type: string
                  studio_operation:
                    description: Studio operation ID
                    required: true
                    type: string
            permissions:
              contents: read
            jobs:
              deploy:
                environment: staging
                runs-on: {{{runner}}}
                steps:
                  - name: Verify the expected event revision
                    shell: bash
                    env:
                      STUDIO_REQUESTED_SHA: ${{ inputs.studio_revision }}
                    run: test "$GITHUB_SHA" = "$STUDIO_REQUESTED_SHA"
                  - uses: actions/checkout@v4
                    with:
                      ref: ${{ github.sha }}
                      persist-credentials: false{{{cleanCheckout}}}
                  - name: Deploy staging
                    shell: bash
                    run: |
                      test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
                      {{{script}}}
                    env:
                      STUDIO_REQUESTED_SHA: ${{ inputs.studio_revision }}{{{secretLine}}}
            """ + "\n" : $$$"""
            trigger: none
            pr: none
            parameters:
              - name: studio_revision
                type: string
                default: ''
              - name: studio_operation
                type: string
                default: ''
            pool:
              name: {{{runner}}}
            jobs:
              - deployment: StudioStaging
                environment: staging
                strategy:
                  runOnce:
                    deploy:
                      steps:
                        - checkout: self
                          persistCredentials: false{{{cleanCheckout}}}
                        - bash: |
                            set -eu
                            test "$BUILD_SOURCEVERSION" = "$STUDIO_REQUESTED_SHA"
                            test "$(git rev-parse HEAD)" = "$STUDIO_REQUESTED_SHA"
                            {{{script}}}{{{azureDirectory}}}
                          env:
                            STUDIO_REQUESTED_SHA: ${{ parameters.studio_revision }}{{{secretLine}}}
            """ + "\n";
    }

    private static string SshDeploy(JsonObject config, string remotePath)
    {
        var host = Field(config, "sshHost");
        var port = ExternalResources.PositiveId(config["sshPort"]) ?? 22;
        var user = Field(config, "sshUser");
        var hostKey = Field(config, "sshHostKey", 1500);
        var hostEntry = port == 22 ? host : $"[{host}]:{port}";
        return $$"""
            umask 077
            studio_ssh=$(mktemp -d)
            trap 'rm -rf "$studio_ssh"' EXIT
            printf '%s\n' "$STUDIO_SSH_KEY" > "$studio_ssh/key"
            printf '%s\n' '{{hostEntry}} {{hostKey}}' > "$studio_ssh/known_hosts"
            ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$studio_ssh/known_hosts" -p {{port}} -i "$studio_ssh/key" -- '{{user}}@{{host}}' "bash -- '{{remotePath}}' '$STUDIO_REQUESTED_SHA'"
            """;
    }

    private async Task<ActionOutcome> VerifyStaging(RunQueue.Claim claim, ExternalResources.Resource resource, JsonObject inputs,
        CancellationToken ct)
    {
        ExternalResources.ApprovedStaging(resource.Config, settings);
        var revision = inputs["revision"] is null ? null : Revision(inputs["revision"]);
        var config = resource.Config.DeepClone().AsObject();
        foreach (var field in new[] { "checks", "browserChecks" })
        {
            if (inputs[field] is null)
                continue;
            if (inputs[field] is not JsonArray supplied)
                throw ApiError.BadRequest("Provide a list of staging check definitions.");
            var baseline = config[field] as JsonArray ?? [];
            config[field] = new JsonArray(baseline.Concat(supplied).Select(check => check?.DeepClone()).ToArray());
        }
        ExternalResources.Validate(resource.Kind, resource.Provider, config, settings);
        if (revision is not null)
            config["revision"] = revision;
        var payload = new
        {
            projectId = claim.ProjectId, runId = claim.Run.Id,
            node = new { id = "staging-probe", type = "staging-probe", config },
            previous = new { }, connections = Array.Empty<object>()
        };
        using var message = new HttpRequestMessage(HttpMethod.Post, settings.RunnerUrl)
        {
            Content = new StringContent(JsonSerializer.Serialize(payload, Api.JsonOptions), Encoding.UTF8, "application/json")
        };
        message.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.RunnerToken);
        using var client = clients.CreateClient("runner");
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(100));
        try
        {
            using var response = await client.SendAsync(message, timeout.Token);
            if (!response.IsSuccessStatusCode)
                return Result("failed", "The isolated staging runner did not accept the requested checks.");
            var result = await response.Content.ReadFromJsonAsync<JsonObject>(Api.JsonOptions, timeout.Token);
            if (result?["output"] is not JsonObject output || Read(result["status"]) is not ("succeeded" or "failed") ||
                Read(output["summary"]) is null || output.ToJsonString().Contains(settings.RunnerToken, StringComparison.Ordinal))
                return Result("failed", "The isolated staging runner did not return valid check evidence.");
            // Leave headroom for failure classification and the durable action receipt.
            if (output["artifacts"] is JsonArray artifacts && Encoding.UTF8.GetByteCount(output.ToJsonString()) > 48 * 1024)
            {
                var images = artifacts.OfType<JsonObject>().Where(item => Read(item["type"]) == "image").ToArray();
                foreach (var image in images)
                    artifacts.Remove(image);
                if (images.Length > 0)
                    output["screenshotOmitted"] = true;
            }
            if (Read(result["status"]) == "succeeded" && (revision is null || Read(output["revision"]) == revision))
                return new ActionOutcome("succeeded", output, null);
            var observed = Read(output["revision"]);
            var checks = output["checks"] as JsonArray;
            var mismatch = revision is not null && checks is not null && observed != revision || checks?.OfType<JsonObject>()
                .Any(check => Read(check["failureKind"]) == "revision") == true;
            var assertion = checks?.OfType<JsonObject>().Any(check => Read(check["failureKind"]) == "assertion") == true;
            var infrastructure = checks?.OfType<JsonObject>().Any(check => Read(check["failureKind"]) == "infrastructure") == true;
            output["errorCode"] = mismatch ? "staging_revision_mismatch" :
                revision is not null && assertion && !infrastructure ? "staging_assertion_failed" : "staging_verification_unavailable";
            return new ActionOutcome("failed", output, null);
        }
        catch (Exception error) when (error is HttpRequestException or JsonException ||
                                      error is OperationCanceledException && !ct.IsCancellationRequested)
        {
            return Result("failed", "The isolated staging runner was unavailable or timed out.");
        }
    }
}
