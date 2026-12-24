# Studio control plane

Studio Server targets .NET 10 and PostgreSQL 15 or later. It serves the API and the compiled SPA when its `wwwroot` contains the UI build. On startup it applies the initial schema under a database advisory lock. The Studio deployment starts PostgreSQL and the runner separately.

| Setting | Purpose |
| --- | --- |
| `STUDIO_DATABASE` or `STUDIO_DATABASE_FILE` | Npgsql connection string for a dedicated Studio database |
| `STUDIO_ENCRYPTION_KEY` or `STUDIO_ENCRYPTION_KEY_FILE` | Base64 encoding of 32 random bytes for AES-GCM encryption of connection and webhook secrets |
| `STUDIO_RUNNER_TOKEN` or `STUDIO_RUNNER_TOKEN_FILE` | Shared private-runner credential of at least 32 characters |
| `STUDIO_RUNNER_URL` | Private runner origin. Defaults to `http://runner:8090` |
| `STUDIO_LOCAL_SOURCE_ROOT` | Read-only import root available at the same absolute path to Studio and the runner. Defaults to `/imports` |
| `STUDIO_GIT_HOSTS` | Comma-separated allowed Git hosts. Defaults to `github.com,dev.azure.com` |
| `STUDIO_HTTP_TARGETS` | Comma-separated origin allowlist for HTTP and custom connection endpoints. Configure the same values on the runner |
| `STUDIO_MCP_TARGETS` | Comma-separated origins for Streamable HTTP MCP. When unset, defaults to `https://learn.microsoft.com,https://api.githubcopilot.com`. An explicit value replaces those defaults, and an empty value clears this list. The `STUDIO_HTTP_TARGETS` origins also allow MCP. Configure the same values on the runner |
| `STUDIO_ALLOW_HTTP` | Allows plain HTTP for local development when set to `true`. Defaults to `false` |
| `STUDIO_TRUSTED_PROXY` | Comma-separated IP addresses of reverse proxies that connect directly to Studio. The proxy preserves the external `Host`, sets `X-Forwarded-Proto` to the external protocol, and sets `X-Forwarded-For` to the observed client IP so each client has its own authentication rate limit. Replace client-supplied forwarded headers |

Create the first administrator from the API host once. Copy the printed 24-hour invitation into Studio's invite acceptance form. Subsequent users get invitations from the administrator.

```bash
dotnet Studio.Server.dll bootstrap studio-admin
```

## Resource API

All project paths begin with `/api/projects/{projectId}`. JSON names use camel case. The API authenticates with the `studio.session` HTTP-only cookie. The client sends mutations from the same origin. Health is `GET /healthz`.

| Method and path | Request and result |
| --- | --- |
| `POST /api/auth/accept` | `{token,password}` accepts an invitation and returns the signed-in user |
| `POST /api/auth/login` | `{username,password}` starts a session and returns `{id,username,isAdmin}` |
| `GET /api/auth/me` · `POST /api/auth/logout` | Read the signed-in user or revoke the current session |
| `POST /api/users/invite` | Administrator supplies `{username}` and receives `{username,token}` |
| `GET /api/projects` · `GET /api/projects/{id}` | List or read authorized projects, including caller's `role` |
| `POST /api/projects` | Administrator submits `{name,source}` and becomes the project owner |
| `PUT …/source` | Administrator who owns the project approves a source `{kind,location,ref?}` |
| `GET …/members` · `POST …/members` · `DELETE …/members/{id}` | List project members. Owners set `{username,role}` or revoke another member's access |
| `GET …/connections` · `POST …/connections` · `DELETE …/connections/{id}` | List, add or revoke connections. Create accepts `{name,provider,scope,secret,endpoint?}` and returns metadata with the secret omitted |
| `GET …/github-source` | Read the current `{source,connectionId}`. The selected ID belongs to the caller’s saved choice for that exact URL and ref |
| `POST …/github-source/check` · `PUT …/github-source` | Submit the current `{source,connectionId}` to check GitHub repository and commit read access. Both return `{repository,revision}`. PUT also saves the verified connection for the caller. Use `null` to check public access and clear a saved choice after a successful PUT |
| `POST …/device-logins` | Start personal Codex or Copilot sign-in with `{name,provider}`. Reply has `{id,status,verificationUrl?,userCode?,connection?}` |
| `POST …/device-logins/{id}/poll` · `DELETE …/device-logins/{id}` | Check a sign-in attempt and save the personal connection when it completes, or cancel an unlinked attempt |
| `GET …/agent-profiles` · `GET …/agent-profiles/{id}` | List or read a project's saved coder and reviewer profiles |
| `POST …/agent-profiles` · `PUT …/agent-profiles/{id}` · `DELETE …/agent-profiles/{id}` | Owners manage `{name,role,agent,model?,instructions?,connectionId,skills?,mcpServers?}`. Updates require the current `revision` |
| `POST …/agent-profiles/discover` · `POST …/agent-profiles/{id}/test` | Owners can discover tools with `{url,connectionId?}` or test model and selected tools using `{revision}`. The isolated runner returns discovered or confirmed tool names |
| `GET …/flows` · `POST …/flows` · `GET …/flows/{id}` | List, create with `{name,graph,connectionIds?}`, or read a flow draft |
| `POST …/flows/generate` | Generate and save an unpublished draft using `{brief,connectionId,model?,sourceConnectionId?}`. It returns the same flow metadata as manual creation. |
| `PUT …/flows/{id}/draft` | Save `{graph,name?,revision,connectionIds?}`. A stale `revision` yields `409` |
| `POST …/flows/{id}/publish` | `{revision}` validates and publishes the draft. Repeating the same revision is idempotent |
| `GET …/flows/{id}/published` | Read the immutable published `{version,graph,connectionIds}` for invocation. Bindings are limited to the caller’s visible connections |
| `GET …/runs` · `GET …/runs/{id}` | List latest 100 run summaries or read a run's immutable graph, inputs, step evidence, approval records and visible bindings |
| `POST …/runs` | Owner-only. Starts the published version using `{flowId,input?,connectionIds?,expectedVersion?}`. A changed `expectedVersion` yields `409` |
| `POST …/runs/{id}/approve` | `{nodeId,approved,input?}` records the actor and decision for the exact pending step. A stale `nodeId` yields `409` |
| `POST …/runs/{id}/resume` | `{connectionIds?}` requeues a run that is waiting for a connection |
| `POST …/runs/{id}/restart` | `{requestId}` Owner-only. Creates a fresh run with the original flow version, source, input and bindings, linked by `parentRunId`. A repeated UUID for the same parent returns the existing child |
| `POST …/runs/{id}/cancel` | Cancels queued or paused work and requests cancellation of an active dispatch |
| `GET …/triggers` · `POST …/triggers` · `DELETE …/triggers/{id}` | List, create or revoke triggers. Owners register `{name,flowId,provider,secret}` and receive the hook `url` |
| `POST …/triggers/{id}/fire` | A project owner sends `{eventId,input}` to a task trigger |

An approved local source uses `kind: "local"` and a relative checkout path underneath the configured import root. An approved Git source uses `kind: "git"`, an HTTPS repository URL, and an optional `ref`. Administrators register sources. Project membership controls visibility independently of administrator status.

Owners manage shared connections and their published flow defaults. Members can manage their own personal connections and defaults, and edit flows. Only project owners publish flows and start runs (new run, restart and manual trigger fire); members can view runs and, as the requester of an existing run, approve, resume, retry steps and cancel it. Personal defaults override a shared default for their owner. `connectionIds` is an alias-to-UUID map. Node configurations use aliases in `connection`, `sourceConnection`, or values in `connections`. Dispatch reads only the UUID pinned to each alias. Missing or revoked credentials pause the run until an authorized user explicitly binds a replacement. HTTP bearer connections are bound to an allowlisted origin. Event hooks use project connections. An authenticated task started with `/fire` also has access to the initiating owner's personal connections. A run requester or project owner can act on a paused run.

The GitHub source check uses the official GitHub REST API to read repository metadata and resolve the requested commit. A saved connection applies to the signed-in member’s new manual runs of the same source, including existing published versions. An explicit node-level `sourceConnection` takes precedence. The runner uses this grant to fetch the checkout and keeps it separate from model and delivery connections. Restart keeps the original source and credential selection. Webhook and task-trigger runs use their explicit published bindings.

### Browser-linked Git repository grants

After linking GitHub or Azure DevOps, register a named `repository` resource via `POST …/integrations/resources`. Supply the browser connection ID, the discovered repository coordinates, and `config.purposes` containing `checkout`, `pull-request`, or both. Choose a project-scoped connection for unattended webhooks. A personal grant is available to its owner’s authenticated runs.

Select the grant with `PUT …/source` using `{kind:"git",repositoryGrantId,ref?}`, or use `repositoryGrantId` and an optional `repositoryRef` on a workflow trigger. Studio derives the source URL. A delivery step can select its own grant for the same repository or inherit an authorized publication grant when the step has no explicit connection alias. Existing token aliases and the read-only GitHub App checkout remain available.

Configure the GitHub browser app for expiring user tokens and install it on the selected repositories. Grant repository Contents read for checkout. Publication requires Contents write and Pull requests write. Configure Azure DevOps delegated `user_impersonation` in the Microsoft Entra app. The signed-in account needs repository read access for checkout and branch and pull-request permissions for publication. The repository provider applies its existing branch protections and review policies. [GitHub App permissions](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/choosing-permissions-for-a-github-app) · [Microsoft Entra Git authentication](https://learn.microsoft.com/en-us/azure/devops/repos/git/auth-overview?view=azure-devops)

GitHub deployment proposals require Contents, Pull requests and Workflows write permissions. Pipeline dispatch requires Actions write and, for private or internal repositories, Contents read or write to verify the Git ref. For public repositories Studio can verify the ref with public access. The linked account needs repository write access. Studio checks the GitHub App installation at registration and before submitting a proposal or dispatch. A fine-grained personal access token for the same repository needs the same permissions. GitHub checks the token when Studio performs the operation. [Git API permissions](https://docs.github.com/en/rest/git/refs?apiVersion=2026-03-10#get-a-reference) · [GitHub workflow dispatch permissions](https://docs.github.com/en/rest/actions/workflows?apiVersion=2026-03-10#create-a-workflow-dispatch-event)

Connection metadata uses `authMode` to identify API-key and device connections. A device sign-in returns a verification URL and a temporary code when the provider makes them available. Polls stay pending while the user authorizes the application. Studio creates the connection after the runner confirms sign-in. Only the creator can poll or cancel an attempt, and the connected account is available to that user's runs. Project profiles and unattended event hooks use project connections.

Deleting a connected personal account revokes access to future runs and queues removal of the runner’s saved session. Studio retries runner cleanup after transport failures. Sign-in attempts expire after 15 minutes.

## Workflows and dispatch

Published graphs contain `nodes` and `edges` and have one `trigger`. Each node has `{id,type,label,x,y,config}`. Each edge has `{source,target,when?}`, with `"true"` or `"false"` for condition and approval outcomes. Nodes include `trigger`, `transform`, `condition`, `approval`, `council`, `coder`, `test`, `reviewer`, `deliver`, `http`, and `agent`.

Coder and reviewer nodes can identify a saved profile with `config.profileId` and `config.profileRevision`. Publishing captures that revision's model, instructions, Markdown skills, MCP server and tool selections, and shared connection IDs. Published and running flows continue to use the captured profile until a new draft selects and publishes the desired revision. A revoked connection stops the affected node. Restore access by selecting a replacement connection in the profile and publishing a new version. Each MCP server uses `{name,url,connectionId?,tools}`. Optional MCP credentials must reference a shared MCP or HTTP connection bound to the same approval-listed origin.

A transform can supply a JSON `value` or select data using a dot-separated `path`. The optional `source` names an earlier connected node and selects its output. The original input is the default source. A condition adds `operator` (`equals`, `notEquals`, `exists`, or `truthy`) and a `value` for comparisons. An approval waits for a human. Rejection follows an explicit `"false"` edge if configured and otherwise cancels the run. Delivery requires an active path from the latest successful coder through a successful test and reviewer. A later coder invalidates the previous test and review sequence. The runner checks that the evidence applies to the exact checkout revision. The `approved-pr` mode also waits for a decision on the delivery itself. For HTTP, `bodyFrom: {source?,path?}` selects JSON from the run input or a succeeded ancestor. It takes the place of a fixed `body`. A missing selection fails the HTTP step before dispatch.

The engine binds published node identities to Microsoft Agent Framework executors. Its edges carry cached outcomes from PostgreSQL. The join waits for all incoming predecessors, then runs when an incoming route is active. The dispatcher claims one durable step at a time. A lost lease or transport failure marks the run `interrupted`. A user can inspect the result and explicitly restart. Active cancellation closes the dispatch request and records that external effects may still need checking.

Studio retains each run's Docker checkout and staging correction volumes for 30 days after its latest terminal status (`succeeded`, `failed`, `interrupted`, or `canceled`). Queued, running, and waiting runs retain their volumes for as long as they remain in those states. After the recovery window, same-run retries and status rechecks expire and Studio removes the volumes, including those created before this policy if the run record is present. The run history and recorded external receipts remain available. Use an eligible restart or start a fresh run to create a new checkout. Check any recorded external operation in its provider before starting work that would repeat it.

## Webhook delivery

Send JSON to `/api/hooks/{triggerId}`. External services need an HTTPS route reachable from their webhook providers. Studio preserves the raw event as run input. An authenticated delivery that is outside the configured event type gets `204`. A new accepted delivery gets `202` with `{runId,duplicate:false}`. A duplicate gets `200` with the same run ID. GitHub and Jira also deduplicate signed bodies with a changed delivery identifier.

| Provider | Authorization and delivery key | Event |
| --- | --- | --- |
| GitHub | `X-Hub-Signature-256` HMAC SHA-256 of the raw body, `X-GitHub-Delivery` | `issues` with `action: opened` |
| Jira Cloud | `X-Hub-Signature` HMAC SHA-256 of the raw body, `X-Atlassian-Webhook-Identifier` | `jira:issue_created` |
| Azure DevOps | Basic username `studio` and trigger secret as password, JSON `id` | `workitem.created` |
| Task and generic | `Authorization: Bearer <secret>`, `X-Studio-Event-Id` | JSON payload |

Provider documentation for webhook configuration and payloads. [GitHub events](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issues), [Jira Cloud webhooks](https://developer.atlassian.com/cloud/jira/platform/webhooks/), [Azure DevOps work item events](https://learn.microsoft.com/en-us/azure/devops/service-hooks/events?view=azure-devops#work-item-created).

## Verification

Build the locked project, then use a disposable empty PostgreSQL database. The test starts its own API process and HTTP runner fixture with ephemeral credentials.

```bash
dotnet restore studio/server/Studio.Server.csproj --locked-mode
dotnet build studio/server/Studio.Server.csproj --no-restore
STUDIO_TEST_DATABASE='Host=127.0.0.1;Database=studio_test;Username=postgres;Password=…' \
  python3 studio/server/tests/control_plane.py
```

Use a separate disposable database for `python3 studio/server/tests/github_source.py`. This suite needs OpenSSL to create a short-lived certificate for its local GitHub API fixture.

An empty project source uses `{"kind":"empty","location":""}`. Each run starts with a new isolated checkout. Open a run to find the source captured when it started.

Agents generate a draft with bounded, supported steps. Studio validates the plan through the same graph rules as manual publication. A chosen Git read connection is attached to source-dependent steps and stays out of the model planner request. A member’s selected connections remain personal defaults on that draft, including an explicitly chosen shared key.
