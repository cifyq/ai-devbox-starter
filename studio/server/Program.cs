using System.Threading.RateLimiting;
using Microsoft.AspNetCore.RateLimiting;
using Microsoft.AspNetCore.HttpOverrides;
using Npgsql;
using Studio.Server;

if (args is ["bootstrap", var username])
{
    var settings = new Settings();
    await using var store = new Store(settings);
    try
    {
        await store.Initialize(CancellationToken.None);
        var token = await new Accounts(store, settings).Bootstrap(username, CancellationToken.None);
        Console.WriteLine(token);
        return 0;
    }
    catch (ApiError error)
    {
        Console.Error.WriteLine(error.Message);
        return 1;
    }
}

var builder = WebApplication.CreateBuilder(args);
// The hosting request-start and request-finish logs can include GitHub callback query credentials.
builder.Logging.AddFilter("Microsoft.AspNetCore.Hosting.Diagnostics", LogLevel.Warning);
builder.WebHost.ConfigureKestrel(options => options.Limits.MaxRequestBodySize = 1024 * 1024);
builder.Services.AddSingleton<Settings>();
builder.Services.AddSingleton<Store>();
builder.Services.AddSingleton<Accounts>();
builder.Services.AddSingleton<RunQueue>();
builder.Services.AddSingleton<RepositoryGrants>();
builder.Services.AddSingleton<ActionOperations>();
builder.Services.AddSingleton<Subflows>();
builder.Services.AddHostedService<RunWorker>();
builder.Services.AddHostedService<RunVolumeCleanup>();
builder.Services.AddHostedService<TaskOriginRecovery>();
builder.Services.AddSingleton<DeviceLogins>();
builder.Services.AddHostedService(services => services.GetRequiredService<DeviceLogins>());
GitHubSource.Configure(builder.Services);
ExternalActions.Configure(builder.Services);
IntegrationOAuth.Configure(builder.Services);
builder.Services.AddHttpClient("runner", client =>
{
    client.Timeout = Timeout.InfiniteTimeSpan;
    client.MaxResponseContentBufferSize = 4 * 1024 * 1024;
})
    .ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler
    {
        ConnectTimeout = TimeSpan.FromSeconds(10),
        AllowAutoRedirect = false,
        UseCookies = false
    });
builder.Services.AddRateLimiter(options =>
{
    options.RejectionStatusCode = StatusCodes.Status429TooManyRequests;
    options.AddConcurrencyLimiter("auth", limiter => limiter.PermitLimit = 4);
    options.AddConcurrencyLimiter("profile-probe", limiter => limiter.PermitLimit = 4);
    options.AddConcurrencyLimiter("device-login", limiter => limiter.PermitLimit = 12);
    options.AddConcurrencyLimiter("flow-generation", limiter => limiter.PermitLimit = 2);
    options.AddConcurrencyLimiter(GitHubSource.ClientName, limiter => limiter.PermitLimit = 4);
    options.AddConcurrencyLimiter(IntegrationOAuth.ClientName, limiter => limiter.PermitLimit = 8);
    options.GlobalLimiter = PartitionedRateLimiter.Create<HttpContext, string>(context =>
        context.Request.Path.StartsWithSegments("/api/auth") && HttpMethods.IsPost(context.Request.Method)
            ? RateLimitPartition.GetFixedWindowLimiter(context.Connection.RemoteIpAddress?.ToString() ?? "unknown",
                _ => new FixedWindowRateLimiterOptions { PermitLimit = 20, Window = TimeSpan.FromMinutes(1) })
            : RateLimitPartition.GetNoLimiter("other"));
    options.OnRejected = async (context, ct) =>
        await context.HttpContext.Response.WriteAsJsonAsync(new { error = context.HttpContext.Request.Path.StartsWithSegments("/api/auth")
            ? "Too many authentication requests. Try again shortly."
            : "Too many connection requests are active. Try again shortly." }, ct);
});
builder.Services.AddOptions<ForwardedHeadersOptions>().Configure<Settings>((options, settings) =>
{
    if (settings.TrustedProxies.Count == 0)
        return;
    options.ForwardedHeaders = ForwardedHeaders.XForwardedFor | ForwardedHeaders.XForwardedProto;
    options.KnownIPNetworks.Clear();
    options.KnownProxies.Clear();
    foreach (var address in settings.TrustedProxies)
        options.KnownProxies.Add(address);
});

var app = builder.Build();
var configuredSettings = app.Services.GetRequiredService<Settings>();
configuredSettings.CheckServer();
await app.Services.GetRequiredService<Store>().Initialize(app.Lifetime.ApplicationStopping);

if (configuredSettings.TrustedProxies.Count > 0)
    app.UseForwardedHeaders();
app.Use(async (ctx, next) =>
{
    try
    {
        if (ctx.Request.Path.StartsWithSegments("/github-app") || ctx.Request.Path.StartsWithSegments("/github-connect"))
        {
            ctx.Response.Headers.CacheControl = "no-store";
            ctx.Response.Headers["Referrer-Policy"] = "no-referrer";
        }
        if (ctx.Request.Path.StartsWithSegments("/api"))
        {
            ctx.Response.Headers.CacheControl = "no-store";
            if (!HttpMethods.IsGet(ctx.Request.Method) && !HttpMethods.IsHead(ctx.Request.Method) &&
                !ctx.Request.Path.StartsWithSegments("/api/hooks"))
            {
                if (!ctx.Request.IsHttps && !configuredSettings.AllowHttp)
                    throw ApiError.Forbidden("Connect to Studio using HTTPS.");
                var origin = ctx.Request.Headers.Origin;
                var site = ctx.Request.Headers["Sec-Fetch-Site"];
                if (site == "cross-site" || origin.Count > 0 && !MatchesOrigin(origin.ToString(), ctx.Request))
                    throw ApiError.Forbidden("Studio accepts browser changes from its own origin.");
            }
        }
        await next(ctx);
    }
    catch (ApiError error) when (!ctx.Response.HasStarted)
    {
        ctx.Response.StatusCode = error.Status;
        await ctx.Response.WriteAsJsonAsync(new { error = error.Message });
    }
    catch (BadHttpRequestException error) when (!ctx.Response.HasStarted)
    {
        ctx.Response.StatusCode = error.StatusCode;
        await ctx.Response.WriteAsJsonAsync(new { error = "Invalid request body." });
    }
    catch (PostgresException error) when (error.SqlState == PostgresErrorCodes.UniqueViolation && !ctx.Response.HasStarted)
    {
        ctx.Response.StatusCode = StatusCodes.Status409Conflict;
        await ctx.Response.WriteAsJsonAsync(new { error = "A resource with that name or revision already exists." });
    }
});
app.UseRateLimiter();
if (Directory.Exists(app.Environment.WebRootPath))
{
    app.UseDefaultFiles();
    app.UseStaticFiles();
}
app.MapGet("/healthz", () => Results.Ok(new { status = "ok" }));
var anonymous = app.MapGroup("/api");
var authenticated = app.MapGroup("/api").AddEndpointFilter(async (invocation, next) =>
{
    var ctx = invocation.HttpContext;
    var accounts = ctx.RequestServices.GetRequiredService<Accounts>();
    ctx.Items[typeof(User)] = await accounts.Authenticate(ctx) ?? throw ApiError.Unauthorized();
    return await next(invocation);
});
Accounts.Map(anonymous, authenticated);
Projects.Map(authenticated);
ProjectContext.Map(authenticated);
DeviceLogins.Map(authenticated);
AgentProfiles.Map(authenticated);
ExternalResources.Map(authenticated);
IntegrationOAuth.Map(anonymous, authenticated);
IntegrationDiscovery.Map(authenticated);
Flows.Map(authenticated);
Runs.Map(authenticated);
ActionOperations.Map(authenticated);
Triggers.Map(anonymous, authenticated);
app.MapFallback(async (HttpContext ctx) =>
{
    if (ctx.Request.Path.StartsWithSegments("/api"))
    {
        ctx.Response.StatusCode = StatusCodes.Status404NotFound;
        await ctx.Response.WriteAsJsonAsync(new { error = "This API endpoint does not exist." });
        return;
    }
    var index = Path.Combine(app.Environment.WebRootPath ?? "wwwroot", "index.html");
    if ((!HttpMethods.IsGet(ctx.Request.Method) && !HttpMethods.IsHead(ctx.Request.Method)) || !File.Exists(index))
    {
        ctx.Response.StatusCode = StatusCodes.Status404NotFound;
        return;
    }
    ctx.Response.ContentType = "text/html; charset=utf-8";
    await ctx.Response.SendFileAsync(index);
});
await app.RunAsync();
return 0;

static bool MatchesOrigin(string value, HttpRequest request)
{
    if (!Uri.TryCreate(value, UriKind.Absolute, out var origin) || origin.UserInfo.Length != 0 || origin.PathAndQuery != "/" || origin.Fragment.Length != 0 ||
        !Uri.TryCreate($"{request.Scheme}://{request.Host}", UriKind.Absolute, out var expected))
        return false;
    return Uri.Compare(origin, expected, UriComponents.SchemeAndServer, UriFormat.SafeUnescaped, StringComparison.OrdinalIgnoreCase) == 0;
}
