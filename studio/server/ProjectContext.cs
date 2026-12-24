using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using Npgsql;

namespace Studio.Server;

/// <summary>
/// The Studio project context record (stack facts, commands, conventions) and its frozen per-run copy.
/// A restarted run is a new run row, so it freezes the then-current record; retries inside a run reuse the stored value.
/// </summary>
internal static class ProjectContext
{
    private static readonly string[] Languages = ["dotnet", "python", "node", "go", "rust", "java", "other"];
    private const int ContextLimit = 16 * 1024;
    private static readonly JsonSerializerOptions Compact = new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    public static void Map(RouteGroupBuilder api)
    {
        var context = api.MapGroup("/projects/{projectId:guid}/context");
        context.MapGet("", Get);
        context.MapPut("", Put);
    }

    private static async Task<ContextView> Get(Guid projectId, HttpContext ctx, Store store, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        await Projects.Require(db, projectId, ctx.User(), ct);
        return await Read(db, projectId, ct);
    }

    private static async Task<ContextView> Put(Guid projectId, ContextUpdate body, HttpContext ctx, Store store, CancellationToken ct)
    {
        var actor = ctx.User();
        await using var db = await store.Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await Projects.Require(db, projectId, actor, ct, owner: true);
        if (body.Revision is not { } revision)
            throw ApiError.BadRequest("The current revision is required.");
        var language = string.IsNullOrWhiteSpace(body.Language) ? null : body.Language.Trim();
        if (language is not null && !Languages.Contains(language))
            throw ApiError.BadRequest("Select dotnet, python, node, go, rust, java or other as the language.");
        var framework = Line(body.Framework, 80, "The framework");
        var frameworkVersion = Line(body.FrameworkVersion, 40, "The framework version");
        var build = Line(body.BuildCommand, 240, "The build command");
        var test = Line(body.TestCommand, 240, "The test command");
        var conventions = body.Conventions ?? "";
        if (Encoding.UTF8.GetByteCount(conventions) > 4096)
            throw ApiError.BadRequest("The conventions can use up to 4096 bytes.");
        if (conventions.Any(c => char.IsControl(c) && c is not ('\n' or '\r' or '\t')))
            throw ApiError.BadRequest("The conventions cannot contain control characters other than line breaks and tabs.");
        if (body.StackLocked == true && language is null)
            throw ApiError.BadRequest("Teknoloji kilidi için bir dil seçin.");
        var candidate = Build(new ContextView(language, framework, frameworkVersion, body.StackLocked == true, build, test, conventions,
            "manual", new JsonObject(), revision, null, DateTime.UtcNow));
        if (RunnerSize(candidate) > ContextLimit)
            throw ApiError.BadRequest("Proje bağlamı çok büyük: kayıt 16 KiB sınırını aşıyor. Kuralları ve komutları kısaltın.");
        await Ensure(db, projectId, ct);
        var changed = await db.Execute("""
            UPDATE studio_project_context SET language=@p1,framework=@p2,framework_version=@p3,stack_locked=@p4,build_command=@p5,
                test_command=@p6,conventions=@p7,source='manual',revision=revision+1,updated_by=@p8,updated_at=now()
            WHERE project_id=@p0 AND revision=@p9
            """, ct, projectId, language, framework, frameworkVersion, body.StackLocked == true, build, test, conventions, actor.Id, revision);
        if (changed == 0)
            throw ApiError.Conflict("The project context changed. Reload it and apply your edit again.");
        var view = await Read(db, projectId, ct);
        await tx.CommitAsync(ct);
        return view;
    }

    private static string Line(string? value, int limit, string label)
    {
        var text = value?.Trim() ?? "";
        if (Encoding.UTF8.GetByteCount(text) > limit || text.Any(char.IsControl))
            throw ApiError.BadRequest($"{label} must be a single line of up to {limit} bytes.");
        return text;
    }

    private static Task<int> Ensure(NpgsqlConnection db, Guid projectId, CancellationToken ct) =>
        db.Execute("INSERT INTO studio_project_context(project_id) VALUES(@p0) ON CONFLICT (project_id) DO NOTHING", ct, projectId);

    private const string Columns = """
        SELECT c.language,c.framework,c.framework_version,c.stack_locked,c.build_command,c.test_command,c.conventions,c.source,
               c.detected::text,c.revision,u.username,c.updated_at
        FROM studio_project_context c LEFT JOIN studio_users u ON u.id=c.updated_by
        WHERE c.project_id=@p0
        """;

    private static async Task<ContextView> Read(NpgsqlConnection db, Guid projectId, CancellationToken ct)
    {
        await Ensure(db, projectId, ct);
        return (await db.One(Columns, row => new ContextView(row.OptionalString(0), row.GetString(1), row.GetString(2), row.GetBoolean(3),
            row.GetString(4), row.GetString(5), row.GetString(6), row.GetString(7), row.Object(8), row.GetInt32(9),
            row.OptionalString(10), row.GetDateTime(11)), ct, projectId))!;
    }

    /// <summary>The v1 contract. Strings are empty and flags false when unset; record and stack are never null.</summary>
    internal static JsonObject Build(ContextView view) => new()
    {
        ["version"] = 1,
        ["record"] = new JsonObject
        {
            ["stack"] = new JsonObject
            {
                ["language"] = view.Language ?? "",
                ["framework"] = view.Framework,
                ["version"] = view.FrameworkVersion,
                ["locked"] = view.StackLocked
            },
            ["buildCommand"] = view.BuildCommand,
            ["testCommand"] = view.TestCommand,
            ["conventions"] = view.Conventions,
            ["source"] = view.Source,
            ["updatedAt"] = view.UpdatedAt.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'")
        },
        ["memory"] = new JsonObject { ["mode"] = "none", ["entries"] = new JsonArray() }
    };

    /// <summary>
    /// Returns the run's frozen context, assembling it on first use. The conditional UPDATE and the re-read make
    /// concurrent or repeated dispatches (retries) send identical text.
    /// </summary>
    /// <summary>
    /// Size as the runner measures it: json.dumps(ensure_ascii=False) in UTF-8, i.e. minimal escaping plus the
    /// one space Python writes after each separator outside strings.
    /// </summary>
    internal static int RunnerSize(JsonObject context)
    {
        var json = context.ToJsonString(Compact);
        var extra = 0;
        bool inString = false, escaped = false;
        foreach (var c in json)
        {
            if (inString)
            {
                if (escaped) escaped = false;
                else if (c == '\\') escaped = true;
                else if (c == '"') inString = false;
            }
            else if (c == '"') inString = true;
            else if (c is ',' or ':') extra++;
        }
        return Encoding.UTF8.GetByteCount(json) + extra;
    }

    /// <summary>Returns null when the assembled context exceeds the 16 KiB runner limit.</summary>
    public static async Task<JsonObject?> Frozen(Store store, Guid runId, Guid projectId, CancellationToken ct)
    {
        await using var db = await store.Open(ct);
        var stored = await Stored(db, runId, ct);
        if (stored is not null)
            return stored;
        var context = Build(await Read(db, projectId, ct));
        if (RunnerSize(context) > ContextLimit)
            return null;
        await db.Execute("UPDATE studio_runs SET project_context=@p1::jsonb WHERE id=@p0 AND project_context IS NULL", ct, runId, context.ToJsonString(Compact));
        return await Stored(db, runId, ct) ?? context;
    }

    private static Task<JsonObject?> Stored(NpgsqlConnection db, Guid runId, CancellationToken ct) =>
        db.One("SELECT project_context::text FROM studio_runs WHERE id=@p0 AND project_context IS NOT NULL",
            row => row.Object(0), ct, runId);

    internal sealed record ContextView(string? Language, string Framework, string FrameworkVersion, bool StackLocked, string BuildCommand,
        string TestCommand, string Conventions, string Source, JsonObject Detected, int Revision, string? UpdatedBy, DateTime UpdatedAt);

    internal sealed record ContextUpdate(string? Language, string? Framework, string? FrameworkVersion, bool? StackLocked,
        string? BuildCommand, string? TestCommand, string? Conventions, int? Revision);
}
