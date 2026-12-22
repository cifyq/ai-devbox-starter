using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using Npgsql;

namespace Studio.Server;

internal sealed class RunVolumeCleanup(Store store, Settings settings, IHttpClientFactory clients, ILogger<RunVolumeCleanup> logger)
    : BackgroundService
{
    internal const string RecoveryWindow = "interval '720 hours'";
    private const string PastRecoveryWindow = "updated_at <= now() - " + RecoveryWindow;

    // Retry already holds the run row lock. Once cleanup has claimed the row, keep it retired even if the broker reply is lost.
    internal static async Task<bool> RecoveryExpired(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        await db.One($"""
            SELECT id::text FROM studio_runs WHERE id=@p0 AND (volume_cleanup_at IS NOT NULL OR {PastRecoveryWindow})
            """, row => row.GetString(0), ct, runId) is not null;

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        using var timer = new PeriodicTimer(TimeSpan.FromMinutes(1));
        do
        {
            for (var index = 0; index < 32 && !stoppingToken.IsCancellationRequested; index++)
            {
                try
                {
                    if (!await ReleaseNext(stoppingToken))
                        break;
                }
                catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
                {
                    return;
                }
                catch (Exception error)
                {
                    logger.LogWarning("Studio will retry expired run volume cleanup ({ErrorType}).", error.GetType().Name);
                    break;
                }
            }
        }
        while (await timer.WaitForNextTickAsync(stoppingToken));
    }

    private async Task<bool> ReleaseNext(CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        var candidate = await db.One($"""
            WITH candidate AS (
                SELECT id FROM studio_runs WHERE status IN ('succeeded','failed','canceled','interrupted')
                    AND (claim_expires_at IS NULL OR claim_expires_at <= now())
                    AND volume_cleanup_at IS DISTINCT FROM 'infinity'::timestamptz
                    AND coalesce(volume_cleanup_at <= now(), {PastRecoveryWindow})
                ORDER BY updated_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE studio_runs r SET volume_cleanup_at=now()+interval '5 minutes'
            FROM candidate WHERE r.id=candidate.id RETURNING r.project_id,r.id,r.volume_cleanup_at
            """, row => new Candidate(row.GetGuid(0), row.GetGuid(1), row.GetDateTime(2)), ct);
        if (candidate is null)
            return false;

        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(45));
        using var client = clients.CreateClient("runner");
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(settings.RunnerUrl, "/run-volumes/release"))
        {
            Content = new StringContent(JsonSerializer.Serialize(new { projectId = candidate.ProjectId, runId = candidate.RunId }),
                Encoding.UTF8, "application/json")
        };
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", settings.RunnerToken);
        using var response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, timeout.Token);
        if (response.StatusCode == HttpStatusCode.NoContent)
            await db.Execute("""
                UPDATE studio_runs SET volume_cleanup_at='infinity'::timestamptz
                WHERE id=@p0 AND volume_cleanup_at=@p1
                """, ct, candidate.RunId, candidate.RetryAt);
        else
            logger.LogWarning("Studio will retry cleanup of expired run {RunId} after the runner returned HTTP {StatusCode}.",
                candidate.RunId, (int)response.StatusCode);
        return true;
    }

    private sealed record Candidate(Guid ProjectId, Guid RunId, DateTime RetryAt);
}
