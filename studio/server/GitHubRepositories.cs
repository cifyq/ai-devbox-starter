using System.Globalization;
using System.Net.Http.Headers;
using System.Text.Json;
using Microsoft.AspNetCore.WebUtilities;

namespace Studio.Server;

internal static class GitHubRepositories
{
    private const int PageSize = 25;
    private const int MaxPage = 100;
    private const string Accept = "application/vnd.github+json";
    private const string RepositoryList = "user/repos";

    internal static async Task<RepositoryPage> List(Guid projectId, Guid connectionId, int? page, HttpContext ctx,
        Store store, Settings settings, IHttpClientFactory clients, CancellationToken ct)
    {
        var number = page ?? 1;
        if (number is < 1 or > MaxPage || connectionId == Guid.Empty)
            throw ApiError.BadRequest("Choose a GitHub connection and a page from 1 to 100.");
        var actor = ctx.User();
        GitHubSource.SourceCredential credential;
        await using (var db = await store.Open(ct))
        await using (var tx = await db.BeginTransactionAsync(ct))
        {
            await Projects.Require(db, projectId, actor, ct);
            credential = await GitHubSource.Connection(db, projectId, actor.Id, connectionId, null, ct, lockRows: true) ??
                throw ApiError.BadRequest(GitHubSource.InvalidCredential);
            await tx.CommitAsync(ct);
        }

        ctx.Response.Headers.CacheControl = "no-store";
        RepositoryPage result;
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(15));
        try
        {
            using var client = clients.CreateClient(GitHubSource.ClientName);
            var probe = deadline.Token;
            result = credential.App is not null && number > 1
                ? new RepositoryPage([], false)
                : await Read(client, projectId, connectionId, credential, number, settings, probe);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new ApiError(504, "GitHub did not respond before the repository listing timed out.");
        }
        catch (Exception error) when (error is HttpRequestException or JsonException)
        {
            throw new ApiError(502, "GitHub did not return the expected repository listing.");
        }

        await using var finalDb = await store.Open(ct);
        await using var finalTx = await finalDb.BeginTransactionAsync(ct);
        await Projects.Require(finalDb, projectId, actor, ct);
        GitHubSource.RequireSameConnection(credential,
            await GitHubSource.Connection(finalDb, projectId, actor.Id, connectionId, null, ct, lockRows: true));
        await finalTx.CommitAsync(ct);
        return result;
    }

    private static async Task<RepositoryPage> Read(HttpClient client, Guid projectId, Guid connectionId,
        GitHubSource.SourceCredential credential, int number, Settings settings, CancellationToken ct)
    {
        var boundRepository = credential.App?.Repository;
        var token = await GitHubSource.CheckoutToken(credential, projectId, connectionId, boundRepository ?? "", settings, client, ct);
        if (boundRepository is not null)
        {
            using var response = await GitHubSource.GetGitHub(client, "repos/" + boundRepository, Accept, token, ct);
            if (!response.IsSuccessStatusCode)
                throw GitHubSource.ProviderError(response);
            var metadata = await response.Content.ReadFromJsonAsync<GitHubSource.RepositoryInfo>(cancellationToken: ct);
            if (!Valid(metadata) || !string.Equals(metadata!.FullName, boundRepository, StringComparison.OrdinalIgnoreCase))
                throw new ApiError(502, "GitHub did not return metadata for this installation's repository.");
            return new RepositoryPage([View(metadata)], false);
        }

        var query = FormattableString.Invariant($"{RepositoryList}?per_page={PageSize}&page={number}");
        using var list = await GitHubSource.GetGitHub(client, query, Accept, token, ct);
        if (!list.IsSuccessStatusCode)
            throw GitHubSource.ProviderError(list);
        var rows = await list.Content.ReadFromJsonAsync<GitHubSource.RepositoryInfo[]>(cancellationToken: ct);
        if (rows is null || rows.Length > PageSize)
            throw new ApiError(502, "GitHub did not return the expected repository listing.");
        return new RepositoryPage(rows.Where(Valid).DistinctBy(row => row.FullName, StringComparer.OrdinalIgnoreCase).Select(View).ToArray(),
            number < MaxPage && HasNext(list.Headers, number));
    }

    private static bool Valid(GitHubSource.RepositoryInfo? repository) => repository is not null &&
        GitHubSource.IsRepositoryName(repository.FullName) && repository.DefaultBranch is { Length: > 0 and <= 200 } branch &&
        branch.Trim() == branch && !branch.Any(char.IsControl);

    private static bool HasNext(HttpResponseHeaders headers, int current) => headers.TryGetValues("Link", out var links) &&
        links.SelectMany(value => value.Split(',')).Any(link =>
        {
            var sections = link.Trim().Split(';', StringSplitOptions.TrimEntries);
            if (!sections.Skip(1).Contains("rel=\"next\"", StringComparer.Ordinal) || sections[0] is not ['<', .., '>'] ||
                !Uri.TryCreate(sections[0][1..^1], UriKind.Absolute, out var next) || next.Scheme != "https" ||
                next.IdnHost != "api.github.com" || !next.IsDefaultPort || next.UserInfo.Length != 0 ||
                next.AbsolutePath != "/" + RepositoryList || next.Fragment.Length != 0)
                return false;
            var values = QueryHelpers.ParseQuery(next.Query);
            return values.TryGetValue("page", out var page) && page.Count == 1 &&
                page[0] == (current + 1).ToString(CultureInfo.InvariantCulture);
        });

    private static Repository View(GitHubSource.RepositoryInfo repository) => new(repository.FullName, repository.DefaultBranch);

    internal sealed record Repository(string FullName, string DefaultBranch);
    internal sealed record RepositoryPage(Repository[] Repositories, bool HasMore);
}
