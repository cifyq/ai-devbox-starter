using System.Text.Json;
using System.Text.Json.Nodes;

namespace Studio.Engine;

public static class ActionCatalog
{
    public sealed record Field(string Name, string Label, string Type, bool Required, int? MaxLength);
    public sealed record Action(string Id, int Version, string Label, string Description, string[] ResourceKinds,
        Field[] Inputs, Field[] Outputs);
    public sealed record Document(int Version, Action[] Actions);
    public sealed record Configuration(Action Descriptor, Guid ResourceId, JsonObject Inputs, bool RepairOnFailure);
    public sealed record Reference(string From, string? Path);
    public sealed record Subflow(Guid FlowId, int Version, JsonObject Inputs);

    public static Document Current { get; } = Load();

    public static Configuration Parse(JsonObject config)
    {
        if (config.Any(pair => pair.Key is not ("action" or "version" or "resourceId" or "inputs" or "repairOnFailure")) ||
            Text(config["action"]) is not { } id ||
            config["version"] is not JsonValue number || !number.TryGetValue<int>(out var version) ||
            Current.Actions.FirstOrDefault(action => action.Id == id && action.Version == version) is not { } descriptor ||
            !Guid.TryParse(Text(config["resourceId"]), out var resourceId) || resourceId == Guid.Empty ||
            config["inputs"] is not JsonObject inputs)
            throw Invalid("Choose a supported action version and a registered project resource.");
        var repairOnFailure = false;
        if (config.ContainsKey("repairOnFailure") && (descriptor.Id != "staging.verify" ||
            config["repairOnFailure"] is not JsonValue repair || !repair.TryGetValue<bool>(out repairOnFailure)))
            throw Invalid("Select a boolean correction preference on the staging verification action.");

        foreach (var field in descriptor.Inputs)
        {
            if (!inputs.TryGetPropertyValue(field.Name, out var value))
            {
                if (field.Required)
                    throw Invalid($"Action {id} requires input {field.Name}.");
                continue;
            }
            if (ReferenceOf(value) is null && !ValidValue(field, value))
                throw Invalid($"Action {id} input {field.Name} needs a valid {field.Type} or a workflow output reference.");
        }
        if (inputs.Any(pair => descriptor.Inputs.All(field => field.Name != pair.Key)))
            throw Invalid($"Action {id} has an unsupported input.");
        return new Configuration(descriptor, resourceId, inputs, repairOnFailure);
    }

    public static Reference? ReferenceOf(JsonNode? value)
    {
        if (value is not JsonObject reference || !reference.ContainsKey("from"))
            return null;
        if (reference.Any(pair => pair.Key is not ("from" or "path")) ||
            Text(reference["from"]) is not { Length: > 0 and <= Graph.MaxNodeIdLength } from || from.Any(char.IsWhiteSpace) ||
            reference.ContainsKey("path") && (Text(reference["path"]) is not { Length: > 0 and <= 512 } path ||
                path.Split('.').Any(segment => string.IsNullOrWhiteSpace(segment))))
            throw Invalid("Use a valid output reference with a node and optional dotted output path.");
        return new Reference(from, Text(reference["path"]));
    }

    public static Subflow ParseSubflow(JsonObject config)
    {
        if (config.Count != 3 || !Guid.TryParse(Text(config["flowId"]), out var flowId) || flowId == Guid.Empty ||
            config["version"] is not JsonValue value || !value.TryGetValue<int>(out var version) || version <= 0 ||
            config["inputs"] is not JsonObject { Count: <= 32 } inputs || inputs.Any(pair => pair.Key.Length is < 1 or > 100))
            throw Invalid("Choose a published workflow version and provide up to 32 named subflow inputs.");
        return new Subflow(flowId, version, inputs);
    }

    public static JsonObject Bind(Configuration config, JsonObject completed, IReadOnlySet<string> ancestors)
    {
        var resolved = new JsonObject();
        foreach (var field in config.Descriptor.Inputs)
        {
            if (!config.Inputs.TryGetPropertyValue(field.Name, out var value))
                continue;
            value = Resolve(value, completed, ancestors, field.Name);
            if (!ValidValue(field, value))
                throw Invalid($"Action input {field.Name} did not resolve to a valid {field.Type}.");
            resolved[field.Name] = value?.DeepClone();
        }
        return resolved;
    }

    public static JsonObject BindSubflow(Subflow subflow, JsonObject completed, IReadOnlySet<string> ancestors) =>
        new(subflow.Inputs.Select(pair => KeyValuePair.Create(pair.Key, Resolve(pair.Value, completed, ancestors, pair.Key)?.DeepClone())));

    private static JsonNode? Resolve(JsonNode? value, JsonObject completed, IReadOnlySet<string> ancestors, string field)
    {
        if (ReferenceOf(value) is not { } reference)
            return value;
        if (!ancestors.Contains(reference.From) || Text(completed[reference.From]?["status"]) != "succeeded")
            throw Invalid($"Input {field} needs a completed output on its active upstream path.");
        return Select(completed[reference.From]?["output"], reference.Path) ?? throw Invalid($"Input {field} could not find the selected output.");
    }

    private static JsonNode? Select(JsonNode? value, string? path)
    {
        if (path is null)
            return value;
        foreach (var segment in path.Split('.'))
        {
            value = value switch
            {
                JsonObject map => map[segment],
                JsonArray list when int.TryParse(segment, out var index) && index >= 0 && index < list.Count => list[index],
                _ => null
            };
        }
        return value;
    }

    private static bool ValidValue(Field field, JsonNode? value) => field.Type switch
    {
        "string" => Text(value) is { } text && !string.IsNullOrWhiteSpace(text) &&
            text.Length <= (field.MaxLength ?? 4096) && !text.Any(c => char.IsControl(c) && c is not ('\r' or '\n' or '\t')),
        "array" => value is JsonArray,
        _ => false
    };

    private static string? Text(JsonNode? value) => value is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;
    private static ArgumentException Invalid(string message) => new(message);

    private static Document Load()
    {
        using var stream = typeof(ActionCatalog).Assembly.GetManifestResourceStream("Studio.Engine.actions.json")!;
        return JsonSerializer.Deserialize<Document>(stream, new JsonSerializerOptions(JsonSerializerDefaults.Web))!;
    }
}
