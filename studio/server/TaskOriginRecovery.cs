using System.Text.Json.Nodes;

namespace Studio.Server;

internal sealed class TaskOriginRecovery(Store store, ExternalActions actions, ILogger<TaskOriginRecovery> logger) : BackgroundService
{
    private const string Resolvable = """
        FROM studio_azure_pending_webhooks p JOIN studio_task_status_expectations e USING(operation_id)
        CROSS JOIN LATERAL (
            SELECT coalesce(bool_or(m.azure_outcome='applied'),false) AS applied,
                coalesce(bool_or(m.azure_outcome='pending'),false) AS awaiting
            FROM studio_task_status_expectations m
            WHERE (m.resource_id,m.task_id,m.provider_revision,m.previous_status,m.target_status)
                =(e.resource_id,e.task_id,e.provider_revision,e.previous_status,e.target_status)
        ) receipt
        WHERE (receipt.applied OR NOT receipt.awaiting)
        """;

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        while (!stoppingToken.IsCancellationRequested)
        {
            try
            {
                if (await Drain(stoppingToken))
                    continue;
                await Probe(stoppingToken);
            }
            catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
            {
                return;
            }
            catch (Exception error)
            {
                logger.LogWarning("Studio could not resolve an Azure webhook receipt ({ErrorType}).", error.GetType().Name);
            }
            await Task.Delay(TimeSpan.FromSeconds(1), stoppingToken);
        }
    }

    internal async Task<bool> Probe(CancellationToken ct)
    {
        var receipt = await TaskOrigin.ClaimAzureProbe(store, ct);
        if (receipt is null)
            return false;
        var proof = await actions.VerifyAzureReceipt(receipt, ct);
        if (proof != TaskOrigin.AzureProof.Unknown)
            await TaskOrigin.FinishAzure(store, receipt.OperationId, proof);
        return true;
    }

    internal async Task<bool> Drain(CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        // Lock the trigger first, in the same order as webhook ingress.
        var trigger = await db.One($"""
            SELECT id::text FROM studio_triggers WHERE id IN (SELECT p.trigger_id {Resolvable})
            ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
            """, row => row.GetString(0), ct);
        if (trigger is null)
            return false;
        var triggerId = Guid.Parse(trigger);
        var delivery = await db.One($"""
            SELECT p.operation_id,p.event_key,p.project_id,p.flow_id,p.version,p.source,p.bindings,p.input,e.resource_id,e.task_id,receipt.applied
            {Resolvable} AND p.trigger_id=@p0 ORDER BY p.created_at,p.operation_id LIMIT 1
            """, row => new Pending(row.GetGuid(0), row.GetString(1), row.GetGuid(2), row.GetGuid(3), row.GetInt32(4),
                row.Object(5), row.Object(6), row.Json(7), row.GetGuid(8), row.GetString(9), row.GetBoolean(10)), ct, triggerId);
        if (delivery is null)
            return false;

        if (!delivery.Applied && await db.One("SELECT run_id::text FROM studio_deliveries WHERE trigger_id=@p0 AND event_key=@p1",
                row => row.GetString(0), ct, triggerId, delivery.EventId) is null)
        {
            var origin = new JsonObject
            {
                ["provider"] = "azure", ["eventId"] = delivery.EventId, ["triggerId"] = triggerId,
                ["taskIdentity"] = new JsonObject { ["resourceId"] = delivery.ResourceId, ["taskId"] = delivery.TaskId }
            };
            var graph = await db.One("SELECT graph FROM studio_versions WHERE project_id=@p0 AND flow_id=@p1 AND version=@p2",
                row => row.Object(0), ct, delivery.ProjectId, delivery.FlowId, delivery.Version);
            var published = new Flows.Published(delivery.Version, delivery.Source, delivery.Bindings, graph);
            var run = await Runs.Start(db, delivery.ProjectId, delivery.FlowId, published, null, delivery.Input,
                delivery.Bindings, null, ct, origin);
            await db.Execute("INSERT INTO studio_deliveries(trigger_id,event_key,run_id) VALUES(@p0,@p1,@p2)",
                ct, triggerId, delivery.EventId, run.Id);
        }
        await db.Execute("DELETE FROM studio_azure_pending_webhooks WHERE trigger_id=@p0 AND operation_id=@p1",
            ct, triggerId, delivery.OperationId);
        await tx.CommitAsync(ct);
        return true;
    }

    private sealed record Pending(Guid OperationId, string EventId, Guid ProjectId, Guid FlowId, int Version, JsonObject Source,
        JsonObject Bindings, JsonNode? Input, Guid ResourceId, string TaskId, bool Applied);
}
