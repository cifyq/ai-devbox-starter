using System.Text.Json;
using System.Text.RegularExpressions;

namespace Studio.Server;

internal static partial class Api
{
    public static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web);

    public static string Username(string? value)
    {
        var name = value?.Trim().ToLowerInvariant();
        if (name is null || !UsernamePattern().IsMatch(name))
            throw ApiError.BadRequest("Use 2–64 characters for the username. Letters, digits, dots, underscores, hyphens and @ are allowed.");
        return name;
    }

    public static string Name(string? value)
    {
        var name = value?.Trim();
        if (name is not { Length: > 0 and <= 120 } || name.Any(char.IsControl))
            throw ApiError.BadRequest("A name of up to 120 characters is required.");
        return name;
    }

    public static User User(this HttpContext context) => (User)context.Items[typeof(User)]!;
    public static string Json<T>(T value) => JsonSerializer.Serialize(value, JsonOptions);

    [GeneratedRegex(@"\A[a-z0-9][a-z0-9._@-]{1,63}\z", RegexOptions.CultureInvariant)]
    private static partial Regex UsernamePattern();
}

internal sealed class ApiError(int status, string message) : Exception(message)
{
    public int Status { get; } = status;
    public static ApiError BadRequest(string message) => new(400, message);
    public static ApiError Unauthorized(string message = "Sign in to Studio.") => new(401, message);
    public static ApiError Forbidden(string message = "You do not have permission for this action.") => new(403, message);
    public static ApiError Missing(string message = "This resource does not exist.") => new(404, message);
    public static ApiError Conflict(string message) => new(409, message);
}

internal sealed record User(Guid Id, string Username, bool IsAdmin);
internal sealed record SourceSpec(string? Kind, string? Location, string? Ref,
    [property: System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    Guid? RepositoryGrantId = null);
