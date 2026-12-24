using System.Globalization;
using System.Text;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Npgsql;

namespace Studio.Server;

/// <summary>
/// A coder step can pause its run with a question (waiting_approval, kind "clarification") and continue with an owner's answer.
/// The server decides eligibility and the round limit; it validates and stamps the runner's question before storing it.
/// </summary>
internal static partial class Clarifications
{
    internal const int MaxRounds = 2;
    internal const string Kind = "clarification";
    private static readonly HashSet<string> QuestionKeys = ["question", "options", "allowFreeText"];

    /// <summary>One answered round of a run, as shown to the panel and sent back to the runner.</summary>
    internal sealed record AnsweredRound(string NodeId, int Round, JsonObject Question, JsonObject Answer, string AnsweredBy, DateTime AnsweredAt);
    internal sealed record State(bool Eligible, IReadOnlyList<AnsweredRound> Answers)
    {
        public bool Allowed => Eligible && Answers.Count < MaxRounds;
    }

    private sealed record StoredAnswer(string Node, int Round, Guid Gate, JsonObject Answer);
    internal sealed record AnswerRequest(Guid RequestId, string? NodeId, Guid? GateToken, int? Round, string? OptionId, string? Text);

    public static bool Eligible(RunQueue.Claim claim, JsonObject node, ReviewRepair.Request? repair, StagingRepair.Checkout? staging) =>
        node["type"]?.GetValue<string>() == "coder" && repair is null && staging is null &&
        ReviewRepair.CanReplayRole(claim.AgentProfiles, node["id"]!.GetValue<string>());

    public static async Task<State> Load(Store store, Guid runId, string nodeId, bool eligible, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        return new State(eligible, await History(db, runId, nodeId, ct));
    }

    /// <summary>The payload.clarification object. Answers are sent even when asking is no longer allowed.</summary>
    public static JsonObject Payload(State state) => new()
    {
        ["allowed"] = state.Allowed,
        ["round"] = Math.Min(state.Answers.Count + 1, MaxRounds),
        ["maxRounds"] = MaxRounds,
        ["answers"] = new JsonArray(state.Answers.Select(item => (JsonNode)new JsonObject
        {
            ["round"] = item.Round,
            ["question"] = item.Question["question"]!.DeepClone(),
            ["options"] = item.Question["options"]!.DeepClone(),
            ["allowFreeText"] = item.Question["allowFreeText"]!.DeepClone(),
            ["answer"] = item.Answer.DeepClone()
        }).ToArray())
    };

    /// <summary>
    /// Validates a coder's waiting_approval output. Returns the stored gate (question normalized, round and token stamped)
    /// or null when the dispatch was not allowed to ask or the shape is invalid.
    /// </summary>
    public static JsonObject? Gate(JsonObject output, State state)
    {
        if (!state.Allowed || KindOf(output) != Kind || output["clarification"] is not JsonObject asked ||
            Normalize(asked) is not { } question)
            return null;
        var gate = (JsonObject)output.DeepClone();
        gate["clarification"] = question;
        gate["round"] = state.Answers.Count + 1;
        gate["maxRounds"] = MaxRounds;
        gate["gateToken"] = Guid.NewGuid().ToString("D");
        gate["askedAt"] = DateTimeOffset.UtcNow;
        return gate;
    }

    internal static JsonObject Invalid(JsonObject? output)

    {
        var details = new JsonObject
        {
            ["summary"] = "The coder asked an unexpected question.",
            ["errorCode"] = "clarification_invalid"
        };
        if (ReviewRepair.Snapshot(output) is { } snapshot)
            details["snapshot"] = snapshot;
        return details;
    }

    private static JsonObject? Normalize(JsonObject asked)
    {
        if (asked.Any(pair => !QuestionKeys.Contains(pair.Key)) || !PlainText(Text(asked["question"]), 1, 1000, out var question) || asked["allowFreeText"] is not JsonValue freeText || !freeText.TryGetValue<bool>(out var allowFreeText) ||
            asked["options"] is not JsonArray offered || offered.Count > 4 || offered.Count == 0 && !allowFreeText)
            return null;
        var ids = new HashSet<string>(StringComparer.Ordinal);
        var options = new JsonArray();
        foreach (var item in offered)
        {
            if (item is not JsonObject option || option.Any(pair => pair.Key is not ("id" or "label" or "description")) ||
                Text(option["id"]) is not { } id || !OptionId().IsMatch(id) || !ids.Add(id) ||
                !PlainText(Text(option["label"]), 1, 120, out var label))
                return null;
            var description = option.ContainsKey("description") ? Text(option["description"]) : "";
            if (!PlainText(description, 0, 400, out description))
                return null;
            options.Add(new JsonObject { ["id"] = id, ["label"] = label, ["description"] = description });
        }
        return new JsonObject { ["question"] = question, ["options"] = options, ["allowFreeText"] = allowFreeText };
    }

    internal static string? KindOf(JsonNode? output) => output is JsonObject details ? Text(details["kind"]) : null;

    /// <summary>The runner's plain_text rules: code-point length, no control characters, no whitespace-only text where text is required.</summary>
    private static bool PlainText(string? value, int low, int high, out string text, bool owner = false)
    {
        text = value ?? "";
        if (value is null)
            return false;
        var length = 0;
        foreach (var rune in value.EnumerateRunes())
        {
            length++;
            var category = Rune.GetUnicodeCategory(rune);
            if (category == UnicodeCategory.Control && !(owner && rune.Value is '\n' or '\t') || category == UnicodeCategory.Format && !owner)
                return false;
        }
        return length >= low && length <= high && (low == 0 || !string.IsNullOrWhiteSpace(value));
    }

    private static string? Text(JsonNode? value) => value is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;

    [GeneratedRegex(@"\A[a-z0-9][a-z0-9-]{0,31}\z", RegexOptions.CultureInvariant)]
    private static partial Regex OptionId();

    public static async Task<List<AnsweredRound>> History(NpgsqlConnection db, Guid runId, string? nodeId, CancellationToken ct) =>
        await db.Query("""
            SELECT c.round,c.question::text,c.answer::text,u.username,c.answered_at,c.node_id
            FROM studio_run_clarifications c JOIN studio_users u ON u.id=c.answered_by
            WHERE c.run_id=@p0 AND (@p1::text IS NULL OR c.node_id=@p1) ORDER BY c.node_id,c.round
            """, row => new AnsweredRound(row.GetString(5), row.GetInt32(0), row.Object(1), Label(row.Object(1), row.Object(2)),
                row.GetString(3), row.GetDateTime(4)), ct, runId, nodeId);

    private static JsonObject Label(JsonObject question, JsonObject stored)
    {
        var answer = new JsonObject();
        if (Text(stored["optionId"]) is { } id)
        {
            answer["optionId"] = id;
            var label = question["options"]!.AsArray().OfType<JsonObject>().FirstOrDefault(option => Text(option["id"]) == id);
            if (label is not null)
                answer["label"] = label["label"]!.DeepClone();
        }
        if (Text(stored["text"]) is { } text)
            answer["text"] = text;
        return answer;
    }

    /// <summary>Run-wide history for the DTO.</summary>
    public static async Task<List<ClarificationView>> Views(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        (await History(db, runId, null, ct)).Select(item =>
            new ClarificationView(item.NodeId, item.Round, item.Question, item.Answer, item.AnsweredBy, item.AnsweredAt)).ToList();

    internal sealed record ClarificationView(string NodeId, int Round, JsonObject Question, JsonObject Answer, string AnsweredBy, DateTime AnsweredAt);

    public static async Task<Runs.Run> Answer(Guid projectId, Guid runId, AnswerRequest body, HttpContext ctx, Store store, CancellationToken ct)
    {
        if (body.RequestId == Guid.Empty || body.NodeId is not { Length: > 0 and <= 64 } nodeId || body.GateToken is not { } gateToken ||
            body.Round is not (1 or 2))
            throw ApiError.BadRequest("Specify the request UUID, step ID, question token and round.");
        var round = body.Round.Value;
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        var run = await Runs.RequireAction(db, projectId, runId, actor, ct, ownerOnly: true);
        var stored = await db.One("SELECT node_id,round,gate_token,answer::text FROM studio_run_clarifications WHERE run_id=@p0 AND request_id=@p1",
            row => new StoredAnswer(row.GetString(0), row.GetInt32(1), row.GetGuid(2), row.Object(3)), ct, runId, body.RequestId);
        if (stored is not null)
        {
            if (stored.Node != nodeId || stored.Round != round || stored.Gate != gateToken ||
                Text(stored.Answer["optionId"]) != body.OptionId || Text(stored.Answer["text"]) != body.Text?.Trim())
                throw ApiError.Conflict("That answer request UUID already applies to a different answer.");
            return await Runs.Visible(db, projectId, actor, run, ct) with { Clarifications = await Views(db, runId, ct) };
        }
        var gate = run.Steps[nodeId]?["output"] as JsonObject;
        if (run.Status != "waiting_approval" || run.PendingNodeId != nodeId || Text(gate?["kind"]) != Kind ||
            Text(gate?["gateToken"]) != gateToken.ToString("D") || gate?["round"] is not JsonValue current ||
            !current.TryGetValue<int>(out var gateRound) || gateRound != round || gate["clarification"] is not JsonObject asked)
            throw ApiError.Conflict("The question has changed. Reload the run and review the current question.");
        var optionId = body.OptionId;
        var answerText = body.Text?.Trim();
        if (optionId is not null && !asked["options"]!.AsArray().OfType<JsonObject>().Any(option => Text(option["id"]) == optionId))
            throw ApiError.BadRequest("Select one of the offered options.");
        if (answerText is not null && (!PlainText(answerText, 1, 2000, out answerText, owner: true) ||
            asked["allowFreeText"]?.GetValue<bool>() != true))
            throw ApiError.BadRequest("Write an answer of up to 2000 characters, only when the question allows free text.");
        if (optionId is null && answerText is null)
            throw ApiError.BadRequest("Select an option or write an answer.");
        var answer = new JsonObject();
        if (optionId is not null) answer["optionId"] = optionId;
        if (answerText is not null) answer["text"] = answerText;
        await db.Execute("""
            INSERT INTO studio_run_clarifications(run_id,node_id,round,request_id,gate_token,question,answer,answered_by)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5::jsonb,@p6::jsonb,@p7)
            """, ct, runId, nodeId, round, body.RequestId, gateToken, asked.ToJsonString(), answer.ToJsonString(), actor.Id);
        var step = new JsonObject { ["status"] = "queued" };
        var retained = ReviewRepair.Snapshot(run.Steps[nodeId] as JsonObject, ReviewRepair.InitialRetrySnapshotField) ?? ReviewRepair.Snapshot(gate);
        if (retained is { } snapshot)
            step[ReviewRepair.InitialRetrySnapshotField] = snapshot;
        run.Steps[nodeId] = step;
        var updated = await db.One($"""
            UPDATE studio_runs SET status='queued',pending_node=NULL,steps=@p0::jsonb,error=NULL,updated_at=now()
            WHERE id=@p1 RETURNING {Runs.Fields}
            """, Runs.Read, ct, run.Steps.ToJsonString(), runId);
        var visible = await Runs.Visible(db, projectId, actor, updated!, ct) with { Clarifications = await Views(db, runId, ct) };
        await tx.CommitAsync(ct);
        return visible;
    }
}
