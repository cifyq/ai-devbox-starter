using System.Globalization;
using System.Text.Json.Nodes;

namespace Studio.Server;

internal sealed partial class ExternalActions
{
    internal async Task<TaskOrigin.AzureProof> VerifyAzureReceipt(TaskOrigin.AzureReceipt receipt, CancellationToken ct)
    {
        if (receipt.Marker is null)
            return TaskOrigin.AzureProof.Unknown;
        ExternalResources.Resource? resource;
        ExternalResources.Credential? credential;
        await using (var db = await store.Open(ct))
        {
            if (receipt.ActorId is { } actor && await db.One("SELECT role FROM studio_members WHERE project_id=@p0 AND user_id=@p1",
                row => row.GetString(0), ct, receipt.ProjectId, actor) is null)
                return TaskOrigin.AzureProof.Unknown;
            resource = await ExternalResources.Find(db, receipt.ProjectId, receipt.ResourceId, receipt.ActorId, ct);
            if (resource is not { Kind: "task", Provider: "azure-devops", ConnectionId: { } connectionId })
                return TaskOrigin.AzureProof.Unknown;
            credential = await ExternalResources.FindConnection(db, receipt.ProjectId, connectionId, receipt.ActorId, ct);
        }
        if (credential is not { Provider: "azure-devops", Endpoint: null })
            return TaskOrigin.AzureProof.Unknown;
        ExternalResources.Validate(resource.Kind, resource.Provider, resource.Config, settings);
        var token = credential.AuthMode == "oauth"
            ? await (services.GetService<IExternalTokenSource>()?.AccessToken(receipt.ProjectId, resource.ConnectionId!.Value, receipt.ActorId, ct)
                ?? Task.FromResult<string?>(null))
            : settings.Decrypt(credential.EncryptedSecret, Connections.ConnectionContext(receipt.ProjectId, resource.ConnectionId!.Value));
        if (string.IsNullOrWhiteSpace(token) || token.Any(char.IsControl))
            return TaskOrigin.AzureProof.Unknown;
        using var client = clients.CreateClient(ClientName);
        return await InspectAzureReceipt(new Provider(client, resource, token, credential.AuthMode), receipt, ct);
    }

    private static async Task<TaskOrigin.AzureProof> InspectAzureReceipt(Provider provider, TaskOrigin.AzureReceipt receipt, CancellationToken ct)
    {
        if (receipt is { Outcome: "applied" })
            return TaskOrigin.AzureProof.Applied;
        if (receipt is { Outcome: "released" })
            return TaskOrigin.AzureProof.Released;
        if (receipt.Marker is not { } marker || provider.Resource.Id != receipt.ResourceId || !NumericTask().IsMatch(receipt.TaskId))
            return TaskOrigin.AzureProof.Unknown;
        var item = $"{provider.Azure}/_apis/wit/workItems/{receipt.TaskId}";
        var revisionNumber = receipt.Revision.ToString(CultureInfo.InvariantCulture);
        try
        {
            var revision = (await provider.Call(HttpMethod.Get, $"{item}/revisions/{revisionNumber}?$expand=fields&api-version=7.1",
                ct, allowMissing: true)).Body as JsonObject;
            if (revision is null || PositiveNumber(revision["id"])?.ToString(CultureInfo.InvariantCulture) != receipt.TaskId ||
                ExternalResources.PositiveId(revision["rev"]) != receipt.Revision || revision["fields"] is not JsonObject fields ||
                !string.Equals(Read(fields["System.TeamProject"]), Field(provider.Config, "project"), StringComparison.OrdinalIgnoreCase) ||
                Read(fields["System.State"]) != receipt.TargetStatus)
                return TaskOrigin.AzureProof.Unknown;

            var history = Read(fields["System.History"]);
            if (history?.Contains(marker, StringComparison.Ordinal) == true)
                return TaskOrigin.AzureProof.Applied;
            // Some Azure Boards instances expose the history entry through a comment version on the revision.
            if (revision["commentVersionRef"] is JsonObject reference)
            {
                if (ExternalResources.PositiveId(reference["commentId"]) is not { } id ||
                    ExternalResources.PositiveId(reference["version"]) is not { } version ||
                    ExternalResources.PositiveId(reference["createdInRevision"]) is { } created && created != receipt.Revision)
                    return TaskOrigin.AzureProof.Unknown;
                var path = FormattableString.Invariant($"{item}/comments/{id}/versions/{version}?api-version=7.1-preview.1");
                var comment = (await provider.Call(HttpMethod.Get, path, ct, allowMissing: true)).Body as JsonObject;
                if (comment is null || ExternalResources.PositiveId(comment["id"]) != id ||
                    ExternalResources.PositiveId(comment["version"]) != version || Read(comment["text"]) is not { Length: > 0 } text)
                    return TaskOrigin.AzureProof.Unknown;
                return text.Contains(marker, StringComparison.Ordinal) ? TaskOrigin.AzureProof.Applied : TaskOrigin.AzureProof.Released;
            }
            return TaskOrigin.AzureProof.Unknown;
        }
        catch (ProviderFailure)
        {
            return TaskOrigin.AzureProof.Unknown;
        }
    }
}
