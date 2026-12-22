using System.Net;
using System.Text;
using System.Text.Json;
using Npgsql;
using Studio.Server;

internal static class GitHubWebhookProviderFixtures
{
    private const string Repo = "/repos/acme/service";
    private const string Hooks = Repo + "/hooks";
    private const string List = Hooks + "?per_page=100&page=";
    private const string Secret = "fixture-generated-secret";
    private const string Token = "ghu_provider_fixture";
    private const string PublicRepository = """{"full_name":"Acme/Service","private":false}""";
    private static readonly Uri Callback = new("https://studio.public-domain.com/api/hooks/121d93b1-d7be-416f-92b7-abe9cd827405");

    internal static async Task Run()
    {
        await CreatesExactHook();
        await RepairsDisabledAndDeletedHook();
        await RecoversLostResponse();
        await RecoversConcurrentCreate();
        await RejectsConflictingHooks();
        await RejectsMalformedBrowserToken();
        await RejectsProviderFailures();
        Console.WriteLine("GitHub webhook provider fixtures passed.");
    }

    internal static async Task SelectConnections(Store store)
    {
        await using var db = await store.Open(default);
        await using var tx = await db.BeginTransactionAsync(default);
        var project = Guid.NewGuid();
        var actor = Guid.NewGuid();
        var other = Guid.NewGuid();
        await db.Execute("""
            INSERT INTO studio_projects(id,name,source) VALUES(@p0,'Webhook fixture','{"kind":"empty"}');
            INSERT INTO studio_users(id,username,password_hash,is_admin)
            VALUES(@p1,@p1::text,'fixture',false),(@p2,@p2::text,'fixture',false);
            INSERT INTO studio_members(project_id,user_id,role) VALUES(@p0,@p1,'owner'),(@p0,@p2,'member');
            INSERT INTO studio_oauth_apps(provider,revision,client_id,client_secret,redirect_uri,github_slug)
            VALUES('github',@p3,'fixture-client',''::bytea,'https://studio.public-domain.com','fixture')
            ON CONFLICT(provider) DO NOTHING;
            INSERT INTO studio_connections(id,project_id,name,provider,secret)
            VALUES(@p4,@p0,'Key fixture','github',''::bytea);
            """, default, project, actor, other, Guid.NewGuid(), Guid.NewGuid());

        var foreign = await Connection(db, project, other);
        var foreignGrant = await Grant(db, project, foreign, other, "Acme/Service");
        Check((await Select()).BlockedReason is not null, "another member’s personal token and standalone keys cannot be used");
        Check((await Select(foreignGrant)).BlockedReason is not null, "a pinned personal grant stays private");

        var personal = await Connection(db, project, actor);
        Check((await Select()).Selection?.Candidate.ConnectionId == personal, "owner can use their browser link");
        Check((await Select(Guid.NewGuid())).BlockedReason is not null, "a missing pinned grant must block without fallback");
        Check((await GitHubWebhookProvider.Check(db, project, null, "acme/service", null, default)).BlockedReason is not null,
            "shared selection must never pick a personal link");
        var shared = await Connection(db, project, null);
        var sharedGrant = await Grant(db, project, shared, null, "Acme/Other");
        Check((await Select(sharedGrant)).BlockedReason is not null, "a mismatched pinned grant must block without fallback");
        Check((await Select()).Selection?.Candidate.ConnectionId == personal, "an unpinned grant for another repository has no precedence");
        var sharedExact = await Grant(db, project, shared, null, "Acme/Service");
        var preferred = await Select();
        Check(preferred.Selection?.Candidate.ConnectionId == shared, "an exact shared grant outranks browser fallback");
        Check(GitHubWebhookProvider.SameConnection(preferred, await Select()), "the same exact authorization remains stable");

        var another = await Connection(db, project, null);
        await Grant(db, project, another, null, "acme/service");
        Check((await Select()).Selection is null, "an ambiguous shared grant refuses arbitrary selection");
        Check((await Select(sharedExact)).Selection?.Candidate.ConnectionId == shared, "an explicit grant disambiguates the connection");
        await db.Execute("UPDATE studio_oauth_grants SET reauthorize=true WHERE connection_id=@p0", default, shared);
        Check((await Select(sharedExact)).BlockedReason is not null, "a revoked pinned link must not fall through to other accounts");
        Check(!GitHubWebhookProvider.SameConnection(preferred, await Select()), "a new account selection is distinguishable");
        await tx.RollbackAsync(default);

        Task<GitHubWebhookProvider.Eligibility> Select(Guid? grant = null) =>
            GitHubWebhookProvider.Check(db, project, actor, "Acme/Service", grant, default);
    }

    private static async Task<Guid> Connection(NpgsqlConnection db, Guid project, Guid? owner)
    {
        var id = Guid.NewGuid();
        await db.Execute("""
            INSERT INTO studio_connections(id,project_id,owner_id,name,provider,secret,auth_mode)
            VALUES(@p0,@p1,@p2::uuid,@p0::text,'github',''::bytea,'oauth');
            INSERT INTO studio_oauth_grants(connection_id,app_revision,access_token,refresh_token,expires_at)
            SELECT @p0,revision,''::bytea,''::bytea,now()+interval '1 hour' FROM studio_oauth_apps WHERE provider='github';
            """, default, id, project, owner);
        return id;
    }

    private static async Task<Guid> Grant(NpgsqlConnection db, Guid project, Guid connection, Guid? owner, string repository)
    {
        var id = Guid.NewGuid();
        await db.Execute("""
            INSERT INTO studio_external_resources(id,project_id,owner_id,connection_id,name,kind,provider,config)
            VALUES(@p0,@p1,@p2::uuid,@p3,@p0::text,'repository','github',
                jsonb_build_object('repository',@p4::text,'purposes',jsonb_build_array('checkout')));
            """, default, id, project, owner, connection, repository);
        return id;
    }

    private static async Task CreatesExactHook()
    {
        using var provider = new Transport();
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, """{"full_name":"Acme/Service","private":true}""");
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[]");
        provider.Reply(HttpMethod.Post, Hooks, HttpStatusCode.Created, Hook(13), verify: VerifyBody);
        await Ensure(provider, hasProjectCheckout: true);
        provider.Complete();
    }

    private static async Task RepairsDisabledAndDeletedHook()
    {
        using var provider = new Transport();
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[" + Hook(13, needsRepair: true) + "]");
        provider.Reply(HttpMethod.Patch, Hooks + "/13", HttpStatusCode.OK, Hook(13), verify: VerifyBody);
        await Ensure(provider);

        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[]");
        provider.Reply(HttpMethod.Post, Hooks, HttpStatusCode.Created, Hook(14), verify: VerifyBody);
        await Ensure(provider);
        provider.Complete();
    }

    private static async Task RecoversLostResponse()
    {
        using var provider = new Transport();
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[]");
        provider.Enqueue(HttpMethod.Post, Hooks, async request =>
        {
            await VerifyBody(request);
            throw new HttpRequestException($"Lost response for {Token} and {Secret}");
        });
        await Fails(provider, 502);

        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[" + Hook(11, other: true) + "]",
            link: "<https://unrelated.public-domain.com/other>; rel=\"next\"");
        provider.Reply(HttpMethod.Get, List + "2", HttpStatusCode.OK, "[" + Hook(13, needsRepair: true) + "]");
        provider.Reply(HttpMethod.Patch, Hooks + "/13", HttpStatusCode.OK, Hook(13), verify: VerifyBody);
        await Ensure(provider);
        provider.Complete();
    }

    private static async Task RecoversConcurrentCreate()
    {
        using var provider = new Transport();
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[]");
        provider.Reply(HttpMethod.Post, Hooks, HttpStatusCode.UnprocessableEntity, "{}", verify: VerifyBody);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[" + Hook(13) + "]");
        provider.Reply(HttpMethod.Patch, Hooks + "/13", HttpStatusCode.OK, Hook(13), verify: VerifyBody);
        await Ensure(provider);
        provider.Complete();
    }

    private static async Task RejectsConflictingHooks()
    {
        using var provider = new Transport();
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[" + Hook(13) + "," + Hook(14) + "]");
        await Fails(provider, 409);
        provider.Complete();
    }

    private static async Task RejectsMalformedBrowserToken()
    {
        using var provider = new Transport();
        var eligibility = new GitHubWebhookProvider.Eligibility(Selection: provider.Authorization);
        try
        {
            await GitHubWebhookProvider.AcquireToken(eligibility, new Tokens(provider.Authorization, Secret), default);
            throw new InvalidOperationException("Expected a malformed stored browser credential to be rejected.");
        }
        catch (ApiError error) when (error.Status == 403)
        {
            Check(!error.Message.Contains(Secret, StringComparison.Ordinal), "rejected browser credentials must stay redacted");
        }
        provider.Complete();
    }

    private static async Task RejectsProviderFailures()
    {
        using var provider = new Transport();
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.MovedPermanently, "{}");
        await Fails(provider, 412);
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, """{"full_name":"acme/foreign","private":false}""");
        await Fails(provider, 502);
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, """{"full_name":"acme/service","private":true}""");
        await Fails(provider, 412);
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.Forbidden, $$"""{"message":"{{Token}} {{Secret}}"}""");
        var permission = await Fails(provider, 403);
        Check(permission.Contains("Webhooks", StringComparison.Ordinal), "missing permissions should have actionable guidance");
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.TooManyRequests, "{}");
        await Fails(provider, 429);
        provider.Reply(HttpMethod.Get, Repo, HttpStatusCode.OK, PublicRepository);
        provider.Reply(HttpMethod.Get, List + "1", HttpStatusCode.OK, "[]");
        provider.Reply(HttpMethod.Post, Hooks, HttpStatusCode.Created, Hook(13, needsRepair: true), verify: VerifyBody);
        await Fails(provider, 502);
        provider.Complete();
    }

    private static async Task VerifyBody(HttpRequestMessage request)
    {
        using var doc = JsonDocument.Parse(await request.Content!.ReadAsStringAsync());
        var body = doc.RootElement;
        Check(body.GetProperty("active").GetBoolean(), "webhook must be active");
        Check(body.GetProperty("events").EnumerateArray().Select(value => value.GetString()).SequenceEqual(["issues"]),
            "subscribe only to issues");
        var config = body.GetProperty("config");
        Check(config.GetProperty("url").GetString() == Callback.AbsoluteUri &&
              config.GetProperty("content_type").GetString() == "json" &&
              config.GetProperty("insecure_ssl").GetString() == "0" &&
              config.GetProperty("secret").GetString() == Secret,
            "use the exact callback, require TLS, and supply the pending secret");
        if (request.Method == HttpMethod.Post)
            Check(body.GetProperty("name").GetString() == "web", "create a repository webhook");
    }

    private static string Hook(long id, bool other = false, bool needsRepair = false) => JsonSerializer.Serialize(new
    {
        id,
        name = "web",
        active = !needsRepair,
        events = new[] { needsRepair ? "push" : "issues" },
        config = new
        {
            url = other ? Callback.AbsoluteUri + "a" : Callback.AbsoluteUri,
            content_type = needsRepair ? "form" : "json",
            insecure_ssl = needsRepair ? "1" : "0",
            secret = "********"
        }
    });

    private static async Task Ensure(Transport provider, bool hasProjectCheckout = false)
    {
        var eligibility = new GitHubWebhookProvider.Eligibility(Selection: provider.Authorization);
        var token = await GitHubWebhookProvider.AcquireToken(eligibility, new Tokens(provider.Authorization), default);
        await GitHubWebhookProvider.Ensure(eligibility, Callback, Secret, hasProjectCheckout, token, provider, default);
    }

    private static async Task<string> Fails(Transport provider, int status)
    {
        try
        {
            await Ensure(provider);
            throw new InvalidOperationException($"Expected failure {status}.");
        }
        catch (ApiError error) when (error.Status == status)
        {
            Check(!error.Message.Contains(Token, StringComparison.Ordinal) && !error.Message.Contains(Secret, StringComparison.Ordinal),
                "provider failures must redact the token and secret");
            return error.Message;
        }
    }

    private static void Check(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }

    private sealed class Tokens(GitHubWebhookProvider.Authorization auth, string token = Token) : IExternalTokenSource
    {
        public Task<string?> AccessToken(Guid projectId, Guid connectionId, Guid? actorId, CancellationToken ct)
        {
            Check(projectId == auth.ProjectId && connectionId == auth.Candidate.ConnectionId && actorId == auth.ActorId,
                "only use the selected project, browser connection, and requesting actor");
            return Task.FromResult<string?>(token);
        }
    }

    private sealed class Transport : HttpMessageHandler, IHttpClientFactory
    {
        private readonly Queue<Step> steps = new();
        internal GitHubWebhookProvider.Authorization Authorization { get; } =
            new(Guid.NewGuid(), Guid.NewGuid(), "acme/service", Guid.NewGuid(),
                new GitHubWebhookProvider.Candidate(Guid.NewGuid(), Guid.NewGuid(), 0));

        public HttpClient CreateClient(string name)
        {
            Check(name == GitHubSource.ClientName, "reuse the fixed GitHub API client");
            return new HttpClient(this, disposeHandler: false);
        }

        internal void Reply(HttpMethod method, string path, HttpStatusCode status, string body, string? link = null,
            Func<HttpRequestMessage, Task>? verify = null) => Enqueue(method, path, async request =>
        {
            if (verify is not null)
                await verify(request);
            var response = new HttpResponseMessage(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") };
            if (link is not null)
                response.Headers.Add("Link", link);
            return response;
        });

        internal void Enqueue(HttpMethod method, string path, Func<HttpRequestMessage, Task<HttpResponseMessage>> send) =>
            steps.Enqueue(new Step(method, path, send));

        internal void Complete() => Check(steps.Count == 0, "all expected GitHub requests must occur");

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            Check(steps.TryDequeue(out var step), "received an unexpected GitHub request");
            Check(request.Method == step!.Method && request.RequestUri?.AbsoluteUri == "https://api.github.com" + step.Path,
                "all requests must target the exact repository through GitHub");
            Check(request.Headers.Authorization is { Scheme: "Bearer", Parameter: Token }, "use the selected bearer token");
            return step.Send(request);
        }

        private sealed record Step(HttpMethod Method, string Path, Func<HttpRequestMessage, Task<HttpResponseMessage>> Send);
    }
}
