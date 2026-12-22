# Council decision 20261202T000456Z-ca8a85322c54

**Status** blocked

RunError: Invalid JSON vote from claude: Expecting value: line 1 column 1 (char 0)

Participant calls charged: 6 of 6.

## Scope and evidence

- decisions/first-start-roles-current/brief.md — brief.md — SHA-256 a4df9cca33acc0881a16898a4286059c05b1054ef4f4e9bc5f4ae539145b2f73
- docker-compose.yml — evidence/01-docker-compose.yml — SHA-256 b15813be2776e43530984e86b3ec909e78abd38533ac0afb29d21dd4299447cf
- agent-toolkit/README.md — evidence/02-README.md — SHA-256 4705ec596041ac376d93421c747fd269920a3aa32930813812068b7242e0bdfd
- decisions/20261202T000456Z-ca8a85322c54/candidate-v1.md — candidate-v1.md — SHA-256 9ba9b247decf477052503a60b406bd9d67cddd706764cf8354de8d42e960e932

# Decision brief: first-start orchestration roles

## Question

When a user first starts the devbox, should orchestration roles and their
supporting CLI configuration be installed automatically, or should the user
explicitly enable them?

## Constraints

- Evaluate the first-start experience from the user's perspective.
- Use the supplied repository files as evidence and cite exact paths/lines.
- Distinguish devbox image/startup from persistent per-user CLI setup.
- Consider consent, safety, discoverability, persistence, and ease of opting
  out or recovery.
- Do not modify application or implementation code; this council only records
  a recommendation.

## Repository snapshot

- Repository: `/workspace/ai-devbox-starter`
- Revision: `d8c1bec20cac503e4ecc329216725dd5340323ab`
- Branch: `main`; evidence files are clean.

## Evidence

- `docker-compose.yml:1-48`: the Compose service definition, including the
  persistent `/root` home volume, workspace and Docker socket mounts, and
  startup/healthcheck configuration. It does not itself invoke the toolkit
  installer.
- `agent-toolkit/README.md:3-19`: describes the roles and supporting skills,
  then documents explicit install, dry-run, update, and uninstall commands
  after the devbox is running.
- `agent-toolkit/README.md:28-44`: direct-checkout installation is also an
  explicit user-run process.
- `agent-toolkit/README.md:114,122`: manual participants are selected
  explicitly, and decision records are stored under `decisions/`.

## Assumptions and acceptance criteria

Assume role setup writes to persistent CLI user configuration and may include
shared instructions, skills, hooks, and role definitions as described in the
toolkit README. Recommend one option, explain tradeoffs and when the alternative
may be better, and identify follow-up validation. Limit each response to 500
words.


## Candidate option and rationale

# Candidate decision: first-start orchestration roles

## Decision

Require explicit user opt-in before installing orchestration roles or writing
their persistent per-user CLI configuration. Do not make devbox readiness
depend on toolkit installation. Provide a concise, nonblocking first-start
hint that explains the roles and points to a per-client `--dry-run` command;
make `--cli all` an explicit choice. The hint itself must not write user
configuration.

## Scope and rationale

This decides the default first-start behavior, not whether the toolkit is
available in the image. Compose mounts a named persistent volume at `/root`
(`docker-compose.yml:21-24,47-48`), while the toolkit README documents
installation, dry-run, and uninstall as user-run commands after startup
(`agent-toolkit/README.md:7-19`). The toolkit describes global instructions,
skills, hooks, and configuration with recovery implications
(`agent-toolkit/README.md:65-80`); users should choose which CLI and home to
change. A nonblocking hint addresses discoverability without silently changing
that persistent state.

Do not treat an empty home or absent CLI directory as user consent. A
team-managed devbox may choose and provision a standard setup when its owner
has already selected the target clients and user/home. That is an explicit
team provisioning decision, not the general first-start default.

## Rejected alternatives and tradeoffs

- **Unconditional auto-install:** rejected because it writes persistent
  per-user configuration without user choice and may target the wrong client
  or home. It would reduce setup steps and improve immediate discoverability.
- **Auto-install only on a fresh home:** rejected as a default because
  directory absence does not establish consent or the intended identity/home.
- **No first-start guidance:** rejected because users may not discover the
  available roles. The hint adds a small amount of startup messaging.

## Required validation before implementation

1. Inspect `.devbox/identity.yaml`, the Dockerfile and startup/entrypoint path;
   the supplied Compose file alone cannot prove that no other startup path
   installs configuration.
2. With fresh and populated persistent homes, verify that skipping setup and
   recreating the container does not change CLI configuration and does not
   delay readiness. Verify that the hint performs no writes.
3. Test the hint with a newcomer: locate the per-client preview, identify the
   target CLI/home, and find the documented uninstall preview without coaching.
4. Exercise preview, install, a later user edit, uninstall and restart for
   root and non-root users. Confirm the preview is read-only, later edits are
   preserved/reported as documented, and removal persists.
5. After opt-in, verify the selected roles and instructions in a fresh CLI
   session. Include the documented agent-toolkit regression tests.

## Unresolved implementation details

The hint's exact text, location, display/suppression conditions, and whether it
should signal an outdated install after an image update remain to be designed.
This decision authorizes no implementation.


## Alternatives and tradeoffs

### codex

**Recommend explicit opt-in for persistent CLI configuration.** Both proposals support a nonblocking first-start hint. Show a preview for one named client, such as `docker compose exec ai-devbox devbox-toolkit install --cli codex --dry-run`, and explain that removing `--dry-run` applies the changes for the intended user. Offer `--cli all` as a deliberate choice. This costs the user an extra step, but lets them see which profile they will change before opening a fresh CLI session. (`agent-toolkit/README.md:7-19`)

**Revise the team-image exception.** Claude suggests using a fresh home as an automatic-install trigger. An empty default directory establishes neither user consent nor the intended destination. A numeric UID can use a separate persistent home, and each CLI can use a custom configuration directory. Automatic provisioning makes sense when a team has already selected the toolkit, clients and target user for a dedicated devbox. That prior choice gives the team immediate role availability without relying on a directory heuristic. (`agent-toolkit/README.md:46-54`)

**Tighten two evidence claims.** Compose mounts a persistent `/root` and checks a readiness marker. It contains no direct installer invocation, but it extends another service and references a Dockerfile. The excerpt alone cannot establish what every startup path executes. Also, uninstall can preserve later edits and retain private backups containing sensitive settings. Describe those recovery outcomes explicitly so users know what may remain. (`docker-compose.yml:3-10,21-37`; `agent-toolkit/README.md:75-80`)

**Resolve discoverability through validation.** Neither proposal shows where newcomers actually look after starting the devbox. Claude’s suggested `devbox-toolkit status` and outdated-manifest detection have no established interface in the supplied evidence. Use the documented preview and uninstall commands in a first-start guidance mockup. Ask a newcomer to find the preview, identify the target client and home, then locate removal instructions without coaching. (`agent-toolkit/README.md:7-19,46-54`)

**Next PM task.** Commission that walkthrough and a configuration comparison using fresh and populated persistent homes, including a non-root UID. Verify that skipping setup permits readiness, preview leaves configuration intact, and opting in exposes the selected roles in a fresh session. Recreate the container with the same volume to check persistence. Then uninstall after a user edit, check what was preserved and reported, and restart to confirm removal persists. Record the results before seeking implementation approval. (`docker-compose.yml:21-37`; `agent-toolkit/README.md:13-19,46-54,75-80`)

### claude

# Round 2 review: first-start orchestration roles

## Agreement

Both proposals recommend **explicit opt-in**. Both say the devbox should become ready without writing per-user CLI configuration, and both offer pre-provisioned team images as the case where auto-install makes sense. I support that recommendation. The strongest supplied evidence is that `/root` is a persistent named volume (`docker-compose.yml:24,47-48`). An install would also add global instruction blocks, skills and RTK `PreToolUse` hooks that affect every session (`agent-toolkit/README.md:66-70`, RTK section). Several steps need user judgment: Codex hook trust, name collisions, and choosing the home for a non-root user (`agent-toolkit/README.md:46-52,73`).

## Disagreements

1. **Default scope of the suggested command.** Codex suggests previewing one client (`--cli codex --dry-run`) and treating `--cli all` as a deliberate choice. Claude points to the existing `--cli all` preview (`README.md:10`). Showing per-client preview first is better for consent, since each client has different auth and hook implications.
2. **Next PM task.** Codex proposes a validation walkthrough. Claude proposes acceptance criteria for a hint. These depend on each other: write the criteria first, then use the walkthrough to check them.
3. **Fresh-home auto-install alternative (Claude).** Detecting a "fresh home" by the absence of `~/.codex`, `~/.claude` or `~/.copilot` is unreliable. The image or a CLI login may create those directories. The alternative also cannot activate the Codex hook without the user's trust step. Either drop it or record these limits.

## Missing evidence

- **`.devbox/identity.yaml` (service `installation`)** is pulled in through `extends` (`docker-compose.yml:3-5`) but was not supplied. It could set `user`, `command`, `entrypoint` or extra volumes. The brief's claim that Compose "does not itself invoke the toolkit installer" is verified only for `docker-compose.yml`.
- **Dockerfile and entrypoint.** We cannot confirm what writes `/run/devbox/ready`. We also cannot confirm that the image does not pre-seed CLI configuration under `/root`.
- **A hint mechanism.** Claude's `devbox-toolkit status` command and login banner are not documented anywhere. They should be labeled as proposed, not existing.
- **Citation precision.** Claude cites `README.md:16-19` for the manifest and backups. Those are described around `README.md:75`. Lines 16-19 cover only uninstall.

## Concrete revisions to the candidate

- Say clearly that a hint, if adopted, is image-level output and writes nothing to the home volume. A suppression flag would itself be persistent state and needs an explicit location.
- Show per-client dry-run first, then `--cli all`, then the uninstall preview (`README.md:17`).
- Show the non-root `--home` form only when the session is not running as root.
- Record a staleness signal (manifest older than the image after `make update`) as desirable but unspecified.
- State that this decision grants no implementation permission (`README.md:122` area).

## Recommendation

Adopt **explicit per-CLI opt-in with a nonblocking discovery hint**. Keep team provisioning as the documented alternative. It should apply only when the team has fixed the clients, the UID/home, and hook trust in advance.

## Validation

1. Inspect `identity.yaml`, the Dockerfile and the entrypoint to confirm that nothing writes under `/root` CLI directories on start.
2. On a fresh volume, confirm there are no `devbox-*` agents, hooks or instruction blocks, and that the container is healthy within `start_period`.
3. On a populated volume, recreate the container and diff the CLI directories before and after. They should be unchanged.
4. Run the full round trip: dry-run (no changes), install, a user edit, uninstall (edit preserved), then restart (removal respected). Run `agent-toolkit/tests` as well.
5. Check the non-root UID path end to end.

## Next PM task

Collect and review the missing startup evidence (`identity.yaml`, Dockerfile, entrypoint). Then write acceptance criteria for the hint covering wording, location, show and suppress conditions, and the requirement that it makes no writes. Attach the walkthrough above as the acceptance test plan.

## Votes and remaining objections

### codex (automatic)

{
  "participant": "codex",
  "candidate_id": "20261202T000456Z-ca8a85322c54/candidate-v1@sha256:9ba9b247decf477052503a60b406bd9d67cddd706764cf8354de8d42e960e932",
  "verdict": "accept",
  "reason": "Explicit opt-in gives users control over changes that survive container recreation. Compose persists `/root`, and the toolkit documents per-client selection, preview and uninstall (docker-compose.yml:21-24,47-48 and agent-toolkit/README.md:7-19). The nonblocking hint helps newcomers discover the roles while keeping setup optional. Prior selection of clients and the target home gives teams a sound basis for automatic provisioning. The proposed validation covers startup paths omitted from the evidence, discovery by a newcomer, and recovery after a user edit.",
  "blocking_objections": []
}


Participant response: replies/3-codex.txt

### claude (automatic)

No verified vote.

Participant response: replies/3-claude.txt

## Validation

Recorded hashes identify the exact decision inputs. Each completed participant turn has its packet and response under packets/ and replies/. Automatic transport diagnostics are under calls/. Project implementation and acceptance checks belong to the subsequent PM task.

## Next PM task

Resolve the recorded blocker before explicitly starting a fresh budgeted council.

Interrupted or failed participant turn: 3-claude. Inspect calls/3-claude/ for any captured stdout and stderr.
