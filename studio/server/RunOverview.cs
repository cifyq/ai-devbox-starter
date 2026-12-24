using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

internal static class RunOverview
{
    // Only the source's task title is projected. Arbitrary input and provider payloads stay in the detail view.
    internal const string TitleField = """
        (SELECT CASE WHEN jsonb_typeof(subject.value)='string' THEN left(subject.value #>> '{}', 300) END FROM (
            SELECT CASE r.origin->>'provider'
            WHEN 'github' THEN CASE WHEN r.origin ? 'githubIssue' OR r.origin ? 'taskIdentity' THEN r.input #> '{issue,title}' END
            WHEN 'jira' THEN CASE WHEN r.origin ? 'taskIdentity' THEN r.input #> '{issue,fields,summary}' END
            WHEN 'azure' THEN CASE WHEN r.origin ? 'taskIdentity' THEN
                CASE jsonb_typeof(r.input #> '{resource,fields,System.Title}')
                    WHEN 'object' THEN r.input #> '{resource,fields,System.Title,newValue}'
                    ELSE coalesce(r.input #> '{resource,fields,System.Title}', r.input #> '{resource,revision,fields,System.Title}')
                END END
            WHEN 'manual' THEN CASE WHEN jsonb_typeof(r.input->'title')='string' THEN r.input->'title' ELSE r.input->'task' END
            WHEN 'task' THEN CASE WHEN jsonb_typeof(r.input->'title')='string' THEN r.input->'title' ELSE r.input->'task' END
            END AS value
        ) subject)
        """;

    internal static async Task<List<Runs.RunSummary>> List(NpgsqlConnection db, Guid projectId, CancellationToken ct) =>
        await db.Query($$"""
            WITH recent AS MATERIALIZED (
                SELECT id,project_id,flow_id,version,status,created_at,updated_at,pending_node,parent_run_id,actor_id,origin,input,steps,source,volume_cleanup_at
                FROM studio_runs WHERE project_id=@p0 ORDER BY created_at DESC,id LIMIT 100
            )
            SELECT r.id,r.flow_id,r.version,r.status,r.created_at,r.updated_at,r.pending_node,r.parent_run_id,r.actor_id,r.origin,
                title.value, focus.label, focus.code, r.source->>'kind', r.source->>'location', delivery.receipts, delivery.has_diff,
                CASE WHEN r.status='failed' AND focus.repair_state='awaiting_confirmation' AND r.volume_cleanup_at IS NULL
                    AND r.updated_at > now() - {{RunVolumeCleanup.RecoveryWindow}} THEN NOT EXISTS (
                        {{Subflows.CanceledAncestorQuery("r.id")}}
                    ) ELSE false END AS correction_available, focus.kind
            FROM recent r
            JOIN studio_versions v ON (v.project_id,v.flow_id,v.version)=(r.project_id,r.flow_id,r.version)
            CROSS JOIN LATERAL (SELECT {{TitleField}} AS value) title
            LEFT JOIN LATERAL (
                SELECT left(node->>'label', 160) label, left(r.steps->(node->>'id')->'output'->>'errorCode', 48) code,
                    r.steps->(node->>'id')->>'repairState' repair_state,
                    left(r.steps->(node->>'id')->'output'->>'kind', 24) kind
                FROM jsonb_array_elements(v.graph->'nodes') WITH ORDINALITY AS nodes(node, sort)
                WHERE node->>'id'=r.pending_node OR (r.status IN ('failed','interrupted') AND
                    r.steps->(node->>'id')->>'status' IN ('failed','interrupted','rejected'))
                ORDER BY CASE WHEN r.steps->(node->>'id')->>'repairState'='awaiting_confirmation' THEN 1 ELSE 0 END DESC,
                    (node->>'id'=r.pending_node) DESC NULLS LAST, sort DESC LIMIT 1
            ) focus ON r.status IN ('waiting_approval','waiting_connection','waiting_external','failed','interrupted')
            LEFT JOIN LATERAL (
                SELECT jsonb_agg(jsonb_build_object('url', candidate, 'draft', output->'draft', 'mergeState', left(output->>'mergeState', 16))
                    ORDER BY sort DESC) FILTER (WHERE length(candidate) BETWEEN 1 AND 2048) receipts,
                    coalesce(bool_or(step->>'status'='succeeded' AND coalesce(node->'config'->>'mode','diff')='diff' AND
                        jsonb_path_exists(output,'$.artifacts[*] ? (@.type == "diff" && @.name == "studio.patch")')), false) has_diff
                FROM jsonb_array_elements(v.graph->'nodes') WITH ORDINALITY AS nodes(node, sort)
                CROSS JOIN LATERAL (SELECT r.steps->(node->>'id') AS step) saved
                CROSS JOIN LATERAL (SELECT step->'output' AS output) evidence
                CROSS JOIN LATERAL (SELECT coalesce(output->>'pullRequestUrl',
                    jsonb_path_query_first(output,'$.artifacts[*] ? (@.type == "link" && @.name == "pull-request").content') #>> '{}') AS candidate) pr
                WHERE node->>'type'='deliver' AND step IS NOT NULL
            ) delivery ON true
            ORDER BY r.created_at DESC,r.id
            """, Read, ct, projectId);

    private static Runs.RunSummary Read(NpgsqlDataReader row)
    {
        var status = row.GetString(3);
        var label = DisplayText(row.OptionalString(11));
        var location = row.OptionalString(13) == "git" ? row.OptionalString(14) : null;
        var receipts = row.IsDBNull(15) ? null : row.Json(15) as JsonArray;
        var pullRequest = (receipts ?? []).OfType<JsonObject>()
            .Select(receipt => new PullRequest(SafePullRequest(Scalar(receipt["url"]), location), MergeState(receipt)))
            .FirstOrDefault(candidate => candidate.Url is not null);
        var reason = status switch
        {
            "waiting_approval" when row.OptionalString(18) == Clarifications.Kind => "clarification",
            "waiting_approval" => "approval",
            "waiting_connection" when row.OptionalString(12) == "delivery_grant_required" => "repositoryGrant",
            "waiting_connection" => "connection",
            "waiting_external" => "provider",
            "failed" when row.GetBoolean(17) => "correction",
            "failed" => "failed",
            "interrupted" => "interrupted",
            _ => null
        };
        var outcome = reason is not null || pullRequest is not null || row.GetBoolean(16)
            ? new Outcome(reason, reason is null ? null : label, pullRequest?.Url, pullRequest?.State, row.GetBoolean(16))
            : null;
        return new Runs.RunSummary(row.GetGuid(0), row.GetGuid(1), row.GetInt32(2), status, row.GetDateTime(4), row.GetDateTime(5),
            row.OptionalString(6), row.OptionalId(7), row.OptionalId(8), row.Object(9), DisplayText(row.OptionalString(10)), outcome);
    }

    private static string? Scalar(JsonNode? value) => value is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;

    internal static string? DisplayText(string? value)
    {
        if (value is null)
            return null;
        var text = string.Join(' ', value.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));
        return string.IsNullOrEmpty(text) ? null : text;
    }

    private static string MergeState(JsonObject receipt) => Scalar(receipt["mergeState"]) switch
    {
        "merged" => "merged",
        "pending" => "pending",
        "blocked" => "blocked",
        _ => JsonNode.DeepEquals(receipt["draft"], JsonValue.Create(true)) ? "draft" : "open"
    };

    private static string? SafePullRequest(string? candidate, string? location)
    {
        if (candidate is null || location is null || candidate.Any(char.IsWhiteSpace) || candidate.Contains('\\') ||
            !Uri.TryCreate(candidate, UriKind.Absolute, out var url) || url.Scheme != "https" || !url.IsDefaultPort ||
            url.UserInfo.Length != 0 || url.Query.Length != 0 || url.Fragment.Length != 0 ||
            !string.Equals(candidate, url.AbsoluteUri, StringComparison.OrdinalIgnoreCase))
            return null;

        var parts = url.AbsolutePath[1..].Split('/');
        var number = parts[^1];
        if (number.Length is 0 or > 20 || number[0] == '0' || !number.All(char.IsAsciiDigit))
            return null;
        if (url.IdnHost == "github.com" && parts is [var owner, var repo, "pull", _] &&
            GitHubSource.IsRepositoryName($"{owner}/{repo}") &&
            string.Equals(GitHubSource.TryRepository(location), $"{owner}/{repo}", StringComparison.OrdinalIgnoreCase))
            return url.AbsoluteUri;
        if (url.IdnHost == "dev.azure.com" && parts is [var org, var project, "_git", var repository, "pullrequest", _] &&
            ValidAzureSegment(org) && ValidAzureSegment(project) && ValidAzureSegment(repository) &&
            RepositoryGrants.Matches(location, $"https://dev.azure.com/{org}/{project}/_git/{repository}"))
            return url.AbsoluteUri;
        return null;
    }

    private static bool ValidAzureSegment(string value)
    {
        var decoded = Uri.UnescapeDataString(value);
        return decoded is not ("" or "." or "..") && decoded.Trim() == decoded &&
            decoded.All(character => char.IsAsciiLetterOrDigit(character) || character is '.' or '_' or '-' or ' ');
    }

    internal sealed record Outcome(string? Reason, string? StepLabel, string? PullRequestUrl, string? PullRequestState, bool HasDiff);
    private sealed record PullRequest(string? Url, string State);
}
