using System.Globalization;
using System.Text;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Npgsql;
using Studio.Engine;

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

    private sealed record StoredAnswer(string Node, int Round, Guid Gate, JsonObject Answer, JsonObject Question);
    internal sealed record AnswerRequest(Guid RequestId, string? NodeId, Guid? GateToken, int? Round, string? OptionId, string? Text);

    public static bool Eligible(RunQueue.Claim claim, JsonObject node, ReviewRepair.Request? repair, StagingRepair.Checkout? staging) =>
        node["type"]?.GetValue<string>() == "coder" && repair is null && staging is null && !Graph.IsAutonomous(node) &&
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

    internal const string UnsupportedSource = "unsupported_operation";
    internal const string AutoActor = "Studio (otomatik mod)";
    internal const string AutoExplainText = "Proje sahibi otomatik modda: bulguyu en iyi bildiğin şekilde, görevin amacına uygun biçimde uygula. Uygulayamadığın kısmı raporla.";
    private const string SkipOption = "skip-finding";
    private const string ExplainOption = "explain";
    private const string ExplainLabel = "Açıklayacağım";

    /// <summary>
    /// The owner question for a correction coder that reported it cannot implement the findings. The gate is stored on the reviewer step.
    /// Returns null when the composed question would not pass the same validation as a coder's question.
    /// </summary>
    public static JsonObject? RepairGate(ReviewRepair.Request request, JsonObject result, bool offerSkip, State state)
    {
        var reason = (result["output"] as JsonObject)?["reason"] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
        if (!state.Allowed || reason is null)
            return null;
        var visible = Collapse(reason, 900);
        var options = new JsonArray();
        if (offerSkip)
            options.Add(new JsonObject
            {
                ["id"] = SkipOption, ["label"] = "Bu bulguyu atla, teslime devam et",
                ["description"] = "Bu turdaki inceleme bulguları düzeltilmeden kayda geçer; çalıştırma incelenen ve testleri geçen sürümle teslime ilerler."
            });
        options.Add(new JsonObject
        {
            ["id"] = ExplainOption, ["label"] = ExplainLabel,
            ["description"] = "Nasıl düzeltileceğini yanıt metnine yazın; kodlayıcı aynı düzeltme turunu yanıtınızla yeniden dener."
        });
        var asked = Normalize(new JsonObject
        {
            ["question"] = $"Kodlayıcı inceleme düzeltmesini (düzeltme turu {request.Round}) yapamadı: {(visible.Length == 0 ? "neden belirtilmedi" : visible)}{(visible.EndsWith('.') ? "" : ".")} Nasıl ilerleyelim?",
            ["options"] = options,
            ["allowFreeText"] = true
        });
        if (asked is null)
            return null;
        var findings = request.Findings.Select(item => Collapse(item, 2000)).Where(item => item.Length > 0).Take(20)
            .Select(item => (JsonNode)item).ToArray();
        return new JsonObject
        {
            ["summary"] = "The coder could not finish the review correction and needs the owner's decision.",
            ["kind"] = Kind,
            ["questionSource"] = ReviewRepair.QuestionSource,
            ["clarification"] = asked,
            ["reason"] = Truncate(reason, 2000),
            ["correctionRound"] = request.Round,
            ["coderId"] = request.CoderId,
            ["findings"] = new JsonArray(findings),
            ["snapshot"] = request.ExpectedSnapshot,
            ["round"] = state.Answers.Count + 1,
            ["maxRounds"] = MaxRounds,
            ["gateToken"] = Guid.NewGuid().ToString("D"),
            ["askedAt"] = DateTimeOffset.UtcNow
        };
    }

    /// <summary>
    /// Reviewer steps whose skipped findings were decided by the project owner: a reviewer-type node in the graph, repairState "skipped"
    /// and a stored owner answer for that reviewer choosing skip-finding on a repair question.
    /// </summary>
    public static async Task<IReadOnlySet<string>> OwnerSkippedReviewers(Store store, RunQueue.Claim claim, CancellationToken ct)
    {
        var trusted = new HashSet<string>(StringComparer.Ordinal);
        var reviewers = claim.Graph["nodes"]!.AsArray().OfType<JsonObject>().Where(item => item["type"]?.GetValue<string>() == "reviewer")
            .Select(item => item["id"]!.GetValue<string>()).Where(id => Text(claim.Run.Steps[id]?["repairState"]) == "skipped").ToArray();
        if (reviewers.Length == 0)
            return trusted;
        await using var db = await store.Open(ct);
        foreach (var id in reviewers)
            if ((await History(db, claim.Run.Id, id, ct)).Any(item => Text(item.Question["source"]) == ReviewRepair.QuestionSource &&
                Text(item.Answer["optionId"]) == SkipOption && item.Answer["auto"] is null))
                trusted.Add(id);
        return trusted;
    }

    /// <summary>
    /// Autonomous mode: stores, once per reviewer node, the automatic "explain" answer for a correction that reported it cannot implement the findings.
    /// Returns false when this reviewer already received one (or the round budget is spent), so the second report stops the run as before.
    /// The row is never a skip answer, so it cannot satisfy <see cref="OwnerSkippedReviewers"/>.
    /// </summary>
    public static async Task<bool> StoreAutoExplain(Store store, Guid runId, string reviewerId, JsonObject gate, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        var history = await History(db, runId, reviewerId, ct);
        if (history.Count >= MaxRounds || history.Any(item => Text(item.Question["source"]) == ReviewRepair.QuestionSource && item.Answer["auto"] is not null) ||
            gate["clarification"] is not JsonObject asked || gate["round"] is not JsonValue roundValue || !roundValue.TryGetValue<int>(out var round) ||
            Text(gate["gateToken"]) is not { } token || !Guid.TryParse(token, out var gateToken))
            return false;
        var question = (JsonObject)asked.DeepClone();
        question["source"] = ReviewRepair.QuestionSource;
        question["correctionRound"] = gate["correctionRound"]!.DeepClone();
        question["findings"] = gate["findings"]?.DeepClone() ?? new JsonArray();
        question["reason"] = gate["reason"]?.DeepClone();
        var answer = new JsonObject { ["optionId"] = ExplainOption, ["text"] = AutoExplainText, ["actorId"] = null, ["auto"] = true };
        return await db.Execute("""
            INSERT INTO studio_run_clarifications(run_id,node_id,round,request_id,gate_token,question,answer,answered_by)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5::jsonb,@p6::jsonb,NULL) ON CONFLICT DO NOTHING
            """, ct, runId, reviewerId, round, Guid.NewGuid(), gateToken, question.ToJsonString(), answer.ToJsonString()) == 1;
    }

    /// <summary>Model-written text as one plain line: whitespace collapsed, control and format characters removed.</summary>
    internal static string Collapse(string value, int limit)
    {
        var line = new StringBuilder();
        foreach (var rune in value.EnumerateRunes())
        {
            var category = Rune.GetUnicodeCategory(rune);
            if (Rune.IsWhiteSpace(rune))
            {
                if (line.Length > 0 && line[^1] != ' ')
                    line.Append(' ');
            }
            else if (category is not (UnicodeCategory.Control or UnicodeCategory.Format or UnicodeCategory.Surrogate or UnicodeCategory.OtherNotAssigned))
                line.Append(rune.ToString());
        }
        return Truncate(line.ToString().Trim(), limit);
    }

    private static string Truncate(string value, int limit)
    {
        var end = 0;
        var count = 0;
        foreach (var rune in value.EnumerateRunes())
        {
            if (count++ >= limit)
                return value[..end];
            end += rune.Utf16SequenceLength;
        }
        return value;
    }

    /// <summary>The payload.repairClarification object for a correction coder, or null when the owner explained nothing for this round.</summary>
    public static async Task<JsonObject?> RepairPayload(Store store, Guid runId, ReviewRepair.Request request, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        var rows = (await History(db, runId, request.ReviewerId, ct)).Where(item =>
            Text(item.Question["source"]) == ReviewRepair.QuestionSource && item.Question["correctionRound"] is JsonValue round &&
            round.TryGetValue<int>(out var asked) && asked == request.Round && Text(item.Answer["optionId"]) == ExplainOption &&
            Text(item.Answer["text"]) is not null).Take(MaxRounds).ToArray();
        if (rows.Length == 0)
            return null;
        return new JsonObject
        {
            ["correctionRound"] = request.Round,
            ["answers"] = new JsonArray(rows.Select(item => (JsonNode)new JsonObject
            {
                ["round"] = item.Round,
                ["question"] = item.Question["question"]!.DeepClone(),
                ["findings"] = item.Question["findings"]?.DeepClone() ?? new JsonArray(),
                ["answer"] = new JsonObject
                {
                    ["optionId"] = ExplainOption,
                    ["label"] = Text(item.Answer["label"]) ?? ExplainLabel,
                    ["text"] = Text(item.Answer["text"])
                }
            }).ToArray())
        };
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
            FROM studio_run_clarifications c LEFT JOIN studio_users u ON u.id=c.answered_by
            WHERE c.run_id=@p0 AND (@p1::text IS NULL OR c.node_id=@p1) ORDER BY c.node_id,c.round
            """, row => new AnsweredRound(row.GetString(5), row.GetInt32(0), row.Object(1), Label(row.Object(1), row.Object(2)),
                row.IsDBNull(3) ? AutoActor : row.GetString(3), row.GetDateTime(4)), ct, runId, nodeId);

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
        if (stored["auto"] is JsonValue auto && auto.TryGetValue<bool>(out var automatic) && automatic)
            answer["auto"] = true;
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
        var stored = await db.One("SELECT node_id,round,gate_token,answer::text,question::text FROM studio_run_clarifications WHERE run_id=@p0 AND request_id=@p1",
            row => new StoredAnswer(row.GetString(0), row.GetInt32(1), row.GetGuid(2), row.Object(3), row.Object(4)), ct, runId, body.RequestId);
        if (stored is not null)
        {
            if (stored.Node != nodeId || stored.Round != round || stored.Gate != gateToken ||
                Text(stored.Answer["optionId"]) != (Text(stored.Question["source"]) == ReviewRepair.QuestionSource ? body.OptionId ?? ExplainOption : body.OptionId) || Text(stored.Answer["text"]) != body.Text?.Trim())
                throw ApiError.Conflict("That answer request UUID already applies to a different answer.");
            return await Runs.Visible(db, projectId, actor, run, ct) with { Clarifications = await Views(db, runId, ct) };
        }
        var gate = run.Steps[nodeId]?["output"] as JsonObject;
        if (run.Status != "waiting_approval" || run.PendingNodeId != nodeId || Text(gate?["kind"]) != Kind ||
            Text(gate?["gateToken"]) != gateToken.ToString("D") || gate?["round"] is not JsonValue current ||
            !current.TryGetValue<int>(out var gateRound) || gateRound != round || gate["clarification"] is not JsonObject asked)
            throw ApiError.Conflict("The question has changed. Reload the run and review the current question.");
        var repair = Text(gate["questionSource"]) == ReviewRepair.QuestionSource;
        var optionId = repair ? body.OptionId ?? ExplainOption : body.OptionId;
        var answerText = body.Text?.Trim();
        if (optionId is not null && !asked["options"]!.AsArray().OfType<JsonObject>().Any(option => Text(option["id"]) == optionId))
            throw ApiError.BadRequest("Select one of the offered options.");
        if (answerText is not null && (!PlainText(answerText, 1, 2000, out answerText, owner: true) ||
            asked["allowFreeText"]?.GetValue<bool>() != true))
            throw ApiError.BadRequest("Write an answer of up to 2000 characters, only when the question allows free text.");
        if (repair && optionId == ExplainOption && answerText is null)
            throw ApiError.BadRequest("Write the explanation the coder should use.");
        if (optionId is null && answerText is null)
            throw ApiError.BadRequest("Select an option or write an answer.");
        var answer = new JsonObject();
        if (optionId is not null) answer["optionId"] = optionId;
        if (answerText is not null) answer["text"] = answerText;
        var storedQuestion = (JsonObject)asked.DeepClone();
        if (Text(gate["questionSource"]) == UnsupportedSource)
        {
            storedQuestion["source"] = UnsupportedSource;
            storedQuestion["operation"] = Text(gate["operation"]) is { } operation ? Collapse(operation, 200) : null;
            storedQuestion["report"] = Text(gate["report"]) is { } report ? Truncate(report, 4000) : null;
        }
        if (repair)
        {
            storedQuestion["source"] = ReviewRepair.QuestionSource;
            storedQuestion["correctionRound"] = gate["correctionRound"]!.DeepClone();
            storedQuestion["findings"] = gate["findings"]?.DeepClone() ?? new JsonArray();
            storedQuestion["reason"] = gate["reason"]?.DeepClone();
        }
        await db.Execute("""
            INSERT INTO studio_run_clarifications(run_id,node_id,round,request_id,gate_token,question,answer,answered_by)
            VALUES(@p0,@p1,@p2,@p3,@p4,@p5::jsonb,@p6::jsonb,@p7)
            """, ct, runId, nodeId, round, body.RequestId, gateToken, storedQuestion.ToJsonString(), answer.ToJsonString(), actor.Id);
        if (repair)
            ReviewRepair.ResumeAfterAnswer(run.Steps, nodeId, new ReviewRepair.OwnerDecision(optionId == SkipOption, actor.Username, actor.Id, round,
                optionId == SkipOption ? answerText : null));
        else
        {
            var step = new JsonObject { ["status"] = "queued" };
            var retained = ReviewRepair.Snapshot(run.Steps[nodeId] as JsonObject, ReviewRepair.InitialRetrySnapshotField) ?? ReviewRepair.Snapshot(gate);
            if (retained is { } snapshot)
                step[ReviewRepair.InitialRetrySnapshotField] = snapshot;
            run.Steps[nodeId] = step;
        }
        var updated = await db.One($"""
            UPDATE studio_runs SET status='queued',pending_node=NULL,steps=@p0::jsonb,error=NULL,updated_at=now()
            WHERE id=@p1 RETURNING {Runs.Fields}
            """, Runs.Read, ct, run.Steps.ToJsonString(), runId);
        var visible = await Runs.Visible(db, projectId, actor, updated!, ct) with { Clarifications = await Views(db, runId, ct) };
        await tx.CommitAsync(ct);
        return visible;
    }
}
