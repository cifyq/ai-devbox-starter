using System.Text.Json.Nodes;
using Npgsql;
using NpgsqlTypes;

namespace Studio.Server;

internal sealed class Store : IAsyncDisposable
{
    private readonly NpgsqlDataSource source;

    public Store(Settings settings) => source = NpgsqlDataSource.Create(settings.Database);

    public ValueTask<NpgsqlConnection> Open(CancellationToken ct) => source.OpenConnectionAsync(ct);

    public async Task Initialize(CancellationToken ct)
    {
        await using var db = await Open(ct);
        await using var tx = await db.BeginTransactionAsync(ct);
        await db.Execute("SELECT pg_advisory_xact_lock(812115244229011010)", ct);
        foreach (var name in new[] { "Schema.sql", "ExternalSchema.sql", "IntegrationSchema.sql", "ProjectMemorySchema.sql" })
        {
            await using var stream = typeof(Store).Assembly.GetManifestResourceStream($"Studio.Server.{name}")!;
            using var reader = new StreamReader(stream);
            await db.Execute(await reader.ReadToEndAsync(ct), ct);
        }
        await GitDefaultOriginsMigration.Backfill(db, ct);
        await tx.CommitAsync(ct);
    }

    public ValueTask DisposeAsync() => source.DisposeAsync();
}

internal static class Sql
{
    public static NpgsqlCommand Command(this NpgsqlConnection db, string sql, params object?[] values)
    {
        var command = db.CreateCommand();
        command.CommandText = sql;
        for (var i = 0; i < values.Length; i++)
        {
            var name = $"p{i}";
            if (values[i] is null)
                command.Parameters.AddWithValue(name, NpgsqlDbType.Unknown, DBNull.Value);
            else
                command.Parameters.AddWithValue(name, values[i]!);
        }
        return command;
    }

    public static async Task<int> Execute(this NpgsqlConnection db, string sql, CancellationToken ct, params object?[] values)
    {
        await using var command = db.Command(sql, values);
        return await command.ExecuteNonQueryAsync(ct);
    }

    public static async Task<List<T>> Query<T>(this NpgsqlConnection db, string sql, Func<NpgsqlDataReader, T> read,
        CancellationToken ct, params object?[] values)
    {
        await using var command = db.Command(sql, values);
        await using var rows = await command.ExecuteReaderAsync(ct);
        var result = new List<T>();
        while (await rows.ReadAsync(ct))
            result.Add(read(rows));
        return result;
    }

    public static async Task<T?> One<T>(this NpgsqlConnection db, string sql, Func<NpgsqlDataReader, T> read,
        CancellationToken ct, params object?[] values) where T : class
    {
        await using var command = db.Command(sql, values);
        await using var rows = await command.ExecuteReaderAsync(ct);
        return await rows.ReadAsync(ct) ? read(rows) : null;
    }

    public static JsonObject Object(this NpgsqlDataReader row, int index) => JsonNode.Parse(row.GetString(index))!.AsObject();
    public static JsonNode? Json(this NpgsqlDataReader row, int index) => JsonNode.Parse(row.GetString(index));
    public static string? OptionalString(this NpgsqlDataReader row, int index) => row.IsDBNull(index) ? null : row.GetString(index);
    public static Guid? OptionalId(this NpgsqlDataReader row, int index) => row.IsDBNull(index) ? null : row.GetGuid(index);
    public static int? OptionalInt(this NpgsqlDataReader row, int index) => row.IsDBNull(index) ? null : row.GetInt32(index);
}
