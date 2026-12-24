using System.Globalization;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Npgsql;

namespace Studio.Server;

internal static partial class TaskOrigin
{
    public static async Task CheckBinding(NpgsqlConnection db, Guid projectId, string provider, Guid resourceId, CancellationToken ct)
    {
        var resource = await ExternalResources.Find(db, projectId, resourceId, null, ct);
        if (resource is not { Kind: "task" } || resource.Provider != (provider == "azure" ? "azure-devops" : provider) ||
            provider is not ("github" or "azure" or "jira") || provider == "jira" && Read(resource.Config["siteUrl"]) is null)
            throw ApiError.BadRequest("Choose a shared task destination for this webhook provider. Jira needs its saved site URL.");
    }

    public static async Task<Identity?> Verify(NpgsqlConnection db, Triggers.Trigger trigger, JsonNode? input, CancellationToken ct)
    {
        var resource = await ExternalResources.Find(db, trigger.ProjectId, trigger.TaskResourceId!.Value, null, ct);
        if (resource is not { Kind: "task" } || input is not JsonObject)
            return null;
        var taskId = (trigger.Provider, resource.Provider) switch
        {
            ("github", "github") => GitHubTask(resource.Config, input),
            ("jira", "jira") => JiraTask(resource.Config, input),
            ("azure", "azure-devops") => AzureTask(resource.Config, input),
            _ => null
        };
        return taskId is null ? null : new Identity(resource.Id, taskId);
    }

    public static JsonNode? Output(JsonObject origin, JsonNode? input)
    {
        if (origin["taskIdentity"] is not JsonObject identity || input is not JsonObject payload)
            return input;
        var output = payload.DeepClone().AsObject();
        output["taskId"] = identity["taskId"]?.DeepClone();
        return output;
    }

    public static async Task<bool> RequiresFence(Store store, ExternalResources.Resource resource, CancellationToken ct)
    {
        var eventType = resource.Provider switch
        {
            "github" => "labeled",
            "jira" => "jira:issue_updated",
            "azure-devops" => "workitem.updated",
            _ => null
        };
        await using var db = await store.Open(ct);
        return eventType is not null && await db.One("""
            SELECT id FROM studio_triggers WHERE task_resource_id=@p0 AND filter->>'event'=@p1 LIMIT 1
            """, row => row.GetGuid(0).ToString(), ct, resource.Id, eventType) is not null;
    }

    public static async Task Expect(Store store, ExternalResources.Resource resource, Guid operationId, string taskId,
        string previousStatus, string targetStatus, string? actorId, int? revision, CancellationToken ct, string? azureMarker = null)
    {
        await using var db = await store.Open(ct);
        var recorded = await db.One("""
            INSERT INTO studio_task_status_expectations(operation_id,resource_id,task_id,previous_status,target_status,actor_key,
                provider_revision,azure_outcome,azure_marker,azure_probe_at)
            SELECT operation_id,resource_id,@p2,@p3,@p4,@p5,@p6::integer,CASE WHEN @p6 IS NULL THEN 'unverified' ELSE 'pending' END,
                @p7::text,CASE WHEN @p7 IS NOT NULL THEN now()+interval '2 minutes' END FROM studio_action_operations
            WHERE operation_id=@p0 AND resource_id=@p1 AND action='task.update' AND stage='dispatching' AND inputs->>'taskId'=@p2
            ON CONFLICT (operation_id) DO UPDATE SET operation_id=excluded.operation_id
                WHERE studio_task_status_expectations.previous_status=excluded.previous_status
                  AND studio_task_status_expectations.target_status=excluded.target_status
                  AND studio_task_status_expectations.actor_key IS NOT DISTINCT FROM excluded.actor_key
                  AND studio_task_status_expectations.provider_revision IS NOT DISTINCT FROM excluded.provider_revision
                  AND studio_task_status_expectations.azure_marker IS NOT DISTINCT FROM excluded.azure_marker
            RETURNING operation_id::text
            """, row => row.GetString(0), ct, operationId, resource.Id, taskId, previousStatus, targetStatus, actorId, revision, azureMarker);
        if (recorded is null)
            throw ApiError.Conflict("The original task update is no longer available for webhook confirmation.");
    }

    public static async Task<bool> Suppressed(NpgsqlConnection db, Triggers.Trigger trigger, Identity identity, JsonNode? input,
        string eventId, byte[]? digest, CancellationToken ct)
    {
        if (trigger.Provider == "azure")
            return false;
        var change = ReadChange(trigger.Provider, input);
        var previous = await db.One("""
            SELECT s.operation_id::text FROM studio_task_webhook_suppressions s
            JOIN studio_task_status_expectations e USING(operation_id)
            WHERE s.trigger_id=@p0 AND (s.event_key=@p1 OR s.event_digest=@p2::bytea) LIMIT 1
            """, row => row.GetString(0), ct, trigger.Id, eventId, digest);
        if (previous is not null)
            return true;
        if (change is null)
            return false;

        return await db.Execute("""
            INSERT INTO studio_task_webhook_suppressions(operation_id,trigger_id,event_key,event_digest)
            SELECT e.operation_id,@p0,@p1,@p2::bytea FROM studio_task_status_expectations e
            JOIN studio_action_operations a USING(operation_id)
            WHERE e.resource_id=@p3 AND e.task_id=@p4 AND e.previous_status=@p5 AND e.target_status=@p6
                AND e.actor_key IS NOT DISTINCT FROM @p7::text AND e.provider_revision IS NOT DISTINCT FROM @p8::integer
                AND a.stage IN ('dispatching','pending','uncertain','succeeded')
                AND e.expires_at>now() AND NOT EXISTS(
                    SELECT 1 FROM studio_task_webhook_suppressions s WHERE s.trigger_id=@p0 AND s.operation_id=e.operation_id)
            ORDER BY e.expires_at LIMIT 1 ON CONFLICT DO NOTHING
            """, ct, trigger.Id, eventId, digest, identity.ResourceId, identity.TaskId, change.Previous, change.Target,
                change.Actor, change.Revision) == 1;
    }

    internal static async Task<AzureDelivery> RouteAzure(NpgsqlConnection db, Triggers.Trigger trigger, Flows.Published version, Identity identity,
        JsonNode? input, string eventId, CancellationToken ct)
    {
        if (trigger.Provider != "azure" || ReadChange("azure", input) is not { Revision: { } revision } change)
            return AzureDelivery.Deliver;
        if (await db.One("""
            SELECT p.event_key FROM studio_azure_pending_webhooks p JOIN studio_task_status_expectations e USING(operation_id)
            WHERE p.trigger_id=@p0 AND (p.event_key=@p1 OR (e.resource_id=@p2 AND e.task_id=@p3 AND e.provider_revision=@p4
                AND e.previous_status=@p5 AND e.target_status=@p6)) LIMIT 1
            """, row => row.GetString(0), ct, trigger.Id, eventId, identity.ResourceId, identity.TaskId, revision, change.Previous,
            change.Target) is not null)
            return AzureDelivery.Defer;
        var matched = await db.One("""
            SELECT operation_id,azure_outcome FROM studio_task_status_expectations
            WHERE resource_id=@p0 AND task_id=@p1 AND previous_status=@p2 AND target_status=@p3 AND provider_revision=@p4
                AND azure_outcome IN ('applied','pending')
            ORDER BY azure_outcome,operation_id LIMIT 1 FOR SHARE
            """, row => new { Operation = row.GetGuid(0), Outcome = row.GetString(1) }, ct, identity.ResourceId, identity.TaskId,
                change.Previous, change.Target, revision);
        if (matched is null)
            return AzureDelivery.Deliver;
        if (matched.Outcome == "applied")
            return AzureDelivery.Suppress;

        await db.Execute("""
            INSERT INTO studio_azure_pending_webhooks(trigger_id,operation_id,event_key,project_id,flow_id,version,source,bindings,input)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5,@p6::jsonb,@p7::jsonb,@p8::jsonb) ON CONFLICT DO NOTHING
            """, ct, trigger.Id, matched.Operation, eventId, trigger.ProjectId, trigger.FlowId, version.Version, version.Source.ToJsonString(),
                version.Bindings.ToJsonString(), input!.ToJsonString());
        return AzureDelivery.Defer;
    }

    internal static async Task FinishAzure(Store store, Guid operationId, AzureProof proof)
    {
        await using var db = await store.Open(CancellationToken.None);
        if (proof == AzureProof.Unknown)
        {
            await db.Execute("""
                UPDATE studio_task_status_expectations SET azure_probe_at=least(azure_probe_at,now())
                WHERE operation_id=@p0 AND azure_outcome='pending' AND azure_marker IS NOT NULL
                """, CancellationToken.None, operationId);
            return;
        }
        await db.Execute("""
            UPDATE studio_task_status_expectations SET azure_outcome=@p1,azure_probe_at=NULL WHERE operation_id=@p0 AND azure_outcome='pending'
            """, CancellationToken.None, operationId, proof == AzureProof.Applied ? "applied" : "released");
    }

    internal static async Task<AzureReceipt?> ReadAzure(Store store, Guid operationId, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await db.One("""
            SELECT e.operation_id,e.resource_id,e.task_id,e.provider_revision,e.target_status,e.azure_marker,e.azure_outcome,r.project_id,r.actor_id
            FROM studio_task_status_expectations e JOIN studio_action_operations a USING(operation_id) JOIN studio_runs r ON r.id=a.run_id
            WHERE e.operation_id=@p0 AND e.provider_revision IS NOT NULL
            """, ReadAzure, ct, operationId);
    }

    internal static async Task<AzureReceipt?> ClaimAzureProbe(Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return await db.One("""
            WITH due AS (
                SELECT e.operation_id,r.project_id,r.actor_id FROM studio_task_status_expectations e
                JOIN studio_action_operations a USING(operation_id) JOIN studio_runs r ON r.id=a.run_id
                WHERE e.azure_outcome='pending' AND e.azure_marker IS NOT NULL AND e.azure_probe_at<=now()
                    AND EXISTS (
                        SELECT 1 FROM studio_azure_pending_webhooks p
                        JOIN studio_task_status_expectations attached USING(operation_id)
                        WHERE (attached.resource_id,attached.task_id,attached.provider_revision,attached.previous_status,attached.target_status)
                            =(e.resource_id,e.task_id,e.provider_revision,e.previous_status,e.target_status)
                    )
                ORDER BY e.azure_probe_at,e.operation_id LIMIT 1 FOR UPDATE OF e SKIP LOCKED
            )
            UPDATE studio_task_status_expectations e SET azure_probe_at=now()+interval '30 seconds' FROM due
            WHERE e.operation_id=due.operation_id
            RETURNING e.operation_id,e.resource_id,e.task_id,e.provider_revision,e.target_status,e.azure_marker,e.azure_outcome,due.project_id,due.actor_id
            """, ReadAzure, ct);
    }

    private static AzureReceipt ReadAzure(NpgsqlDataReader row) => new(row.GetGuid(0), row.GetGuid(1), row.GetString(2), row.GetInt32(3),
        row.GetString(4), row.OptionalString(5), row.GetString(6), row.GetGuid(7), row.OptionalId(8));

    private static Change? ReadChange(string provider, JsonNode? input)
    {
        if (provider == "github" && Read(Get(input, "action")) == "labeled" &&
            ActorNumber(Get(Get(input, "sender"), "id")) is { } sender && Read(Get(Get(input, "label"), "name")) is { } label)
            return new Change("", label, sender, null);
        if (provider == "jira" && Read(Get(input, "webhookEvent")) == "jira:issue_updated" &&
            Read(Get(Get(input, "user"), "accountId")) is { } actor && Get(Get(input, "changelog"), "items") is JsonArray fields)
        {
            var statuses = fields.Where(entry => (Read(Get(entry, "fieldId")) ?? Read(Get(entry, "field"))) == "status").Take(2).ToArray();
            if (statuses.Length == 1 && Read(Get(statuses[0], "fromString")) is { } from && Read(Get(statuses[0], "toString")) is { } target && from != target)
                return new Change(from, target, actor, null);
        }
        if (provider == "azure" && Read(Get(input, "eventType")) == "workitem.updated")
        {
            var resource = Get(input, "resource");
            var state = Get(Get(resource, "fields"), "System.State");
            var revision = ExternalResources.PositiveId(Get(Get(resource, "revision"), "rev")) ?? ExternalResources.PositiveId(Get(resource, "rev"));
            if (revision is not null && Read(Get(state, "oldValue")) is { } before && Read(Get(state, "newValue")) is { } after && before != after)
                return new Change(before, after, null, revision);
        }
        return null;
    }

    private static string? GitHubTask(JsonObject config, JsonNode input)
    {
        var expectedRepository = Read(config["repository"]);
        var issue = Get(input, "issue");
        return Same(expectedRepository, Read(Get(Get(input, "repository"), "full_name"))) && Get(issue, "pull_request") is null
            ? WorkItemNumber(Get(issue, "number")) : null;
    }

    // The panel's Jira pull runs the same issue check as a webhook.
    internal static string? VerifyJira(JsonObject config, JsonNode input) => JiraTask(config, input);

    private static string? JiraTask(JsonObject config, JsonNode input)
    {
        var issue = Get(input, "issue");
        var project = Read(config["projectKey"]);
        var id = Read(Get(issue, "id"));
        var key = Read(Get(issue, "key"));
        if (project is null || id is null || !Numeric().IsMatch(id) || key is null || !JiraKey().IsMatch(key) ||
            !key.StartsWith(project + "-", StringComparison.Ordinal) || Read(Get(Get(Get(issue, "fields"), "project"), "key")) != project ||
            !Https(Read(Get(issue, "self")), out var self) || !Https(Read(config["siteUrl"]), out var registeredSite))
            return null;
        var path = self.AbsolutePath;
        return Same(self.IdnHost, registeredSite.IdnHost) && JiraIssuePath(path, id) ||
            self.IdnHost == "api.atlassian.com" && Read(config["cloudId"]) is { } cloud &&
            path.StartsWith($"/ex/jira/{cloud}/", StringComparison.Ordinal) && JiraIssuePath(path[(cloud.Length + 9)..], id)
            ? key : null;
    }

    private static bool JiraIssuePath(string path, string id) => path == "/rest/api/2/issue/" + id || path == "/rest/api/3/issue/" + id;

    private static string? AzureTask(JsonObject config, JsonNode input)
    {
        var resource = Get(input, "resource");
        var revision = Get(resource, "revision");
        var deltaId = WorkItemNumber(Get(resource, "workItemId"));
        var revisionId = WorkItemNumber(Get(revision, "id"));
        if (deltaId is not null && revisionId is not null && deltaId != revisionId)
            return null;
        var task = deltaId ?? revisionId ?? WorkItemNumber(Get(resource, "id"));
        var organization = Read(config["organization"]);
        var project = Read(config["project"]);
        var actualProject = Read(TriggerFilter.WorkItemField(resource, "System.TeamProject"));
        if (task is null || organization is null || project is null || !Same(project, actualProject))
            return null;
        var sourceUrl = Read(Get(resource, "url")) ?? Read(Get(revision, "url"));
        if (!Https(sourceUrl, out var uri))
            return null;
        var path = uri.AbsolutePath.Split('/', StringSplitOptions.RemoveEmptyEntries);
        var service = Array.FindIndex(path, segment => Same(segment, "_apis"));
        if (service < 0 || path.Length - service is not (4 or 6) || !Same(path[service + 1], "wit") ||
            !Same(path[service + 2], "workitems") || path[service + 3] != task ||
            path.Length - service == 6 && path[service + 4] is not ("updates" or "revisions"))
            return null;
        return uri.IdnHost == "dev.azure.com" && service is 1 or 2 && Same(path[0], organization) ||
            Same(uri.IdnHost, organization + ".visualstudio.com") && service is 0 or 1 or 2
            ? task : null;
    }

    private static bool Https(string? value, out Uri uri)
    {
        uri = null!;
        if (!Uri.TryCreate(value, UriKind.Absolute, out var parsed) || parsed.Scheme != "https" || !parsed.IsDefaultPort ||
            parsed.UserInfo.Length != 0 || parsed.Query.Length != 0 || parsed.Fragment.Length != 0)
            return false;
        uri = parsed;
        return true;
    }

    private static bool Same(string? expected, string? observed) => expected is not null &&
        string.Equals(expected, observed, StringComparison.OrdinalIgnoreCase);

    private static JsonNode? Get(JsonNode? node, string key) => node is JsonObject obj ? obj[key] : null;
    private static string? Read(JsonNode? node) => ExternalResources.CleanText(node, 350);
    private static string? WorkItemNumber(JsonNode? node) => ExternalResources.PositiveId(node)?.ToString(CultureInfo.InvariantCulture);
    private static string? ActorNumber(JsonNode? node) => node is JsonValue value && value.TryGetValue<long>(out var id) && id > 0
        ? id.ToString(CultureInfo.InvariantCulture) : null;

    [GeneratedRegex(@"\A[1-9][0-9]{0,19}\z", RegexOptions.CultureInvariant)]
    private static partial Regex Numeric();

    [GeneratedRegex(@"\A[A-Z][A-Z0-9_]*-[1-9][0-9]*\z", RegexOptions.CultureInvariant)]
    private static partial Regex JiraKey();

    public sealed record Identity(Guid ResourceId, string TaskId);
    internal enum AzureDelivery { Deliver, Suppress, Defer }
    internal enum AzureProof { Unknown, Applied, Released }
    internal sealed record AzureReceipt(Guid OperationId, Guid ResourceId, string TaskId, int Revision, string TargetStatus,
        string? Marker, string Outcome, Guid ProjectId, Guid? ActorId);
    private sealed record Change(string Previous, string Target, string? Actor, int? Revision);
}
