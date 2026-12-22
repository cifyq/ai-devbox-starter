# Council decision 20261201T233403Z-c3423d88dca6

**Status** blocked

RunError: Manual packet for codex timed out after 180 seconds.

Participant calls charged: 2 of 6.

## Scope and evidence

- decisions/devbox-first-start-roles/brief.md — brief.md — SHA-256 279c383b11dbc6f2c3b7f1c38a383c1abc39f68daa7369bf9cff322e27f7fe02
- docker-compose.yml — evidence/01-docker-compose.yml — SHA-256 b15813be2776e43530984e86b3ec909e78abd38533ac0afb29d21dd4299447cf
- agent-toolkit/README.md — evidence/02-README.md — SHA-256 c20d6351ac0150fb5a54c978ada0b607b180be3d3bcf0e6b5c7a4db9bee33b9e

# Decision brief: first-start orchestration roles

## Question

When a user first starts the devbox, should orchestration roles and their
supporting CLI configuration be installed automatically, or should the user
explicitly enable them?

## Constraints

- Evaluate the first-start experience from the user's perspective.
- Treat the supplied files as the decision evidence; cite exact paths and lines.
- Distinguish the devbox image/startup from the persistent per-user CLI setup.
- Consider user consent, safety, discoverability, persistence, and ease of
  opting out or recovery.
- Do not modify application or implementation code. This council only records
  a recommendation.

## Repository snapshot

- Repository: `/workspace/ai-devbox-starter`
- Revision: `4eec662c121251db596a25554bde48cd6c2f4387`
- Branch: `main`, clean at the time of this brief

## Evidence

- `docker-compose.yml:1-48`: the Compose service definition, including the
  persistent `/root` home volume, workspace and Docker socket mounts, and
  startup/healthcheck configuration. It does not itself invoke the toolkit
  installer.
- `agent-toolkit/README.md:3-18`: describes the five roles and supporting
  skills, then documents explicit install, dry-run, update, and uninstall
  commands after the devbox is running.
- `agent-toolkit/README.md:28-44`: direct-checkout installation is also an
  explicit user-run process.
- `agent-toolkit/README.md:112,120`: manual participants are selected
  explicitly, and decision records are stored under `decisions/`.

## Assumptions and acceptance criteria

Assume the role setup writes to persistent Codex/Claude user configuration and
may include shared instructions, skills, hooks, and role definitions, as
described by the toolkit. Recommend one option, explain the tradeoffs and
conditions under which the alternative may be better, and identify any
follow-up validation needed. Limit each response to 500 words.


## Candidate option and rationale

No candidate was frozen.

## Alternatives and tradeoffs

### codex

No completed proposal or review.

### claude

## Proposal: explicit opt-in, with a first-start hint

The image and startup should make the toolkit available but not apply it. The persistent per-user role and CLI configuration should only be written when the user runs `devbox-toolkit install` (preferably after `--dry-run`). To make the feature discoverable, startup should print a short, non-mutating notice with the dry-run and install commands. This keeps today's documented flow (`agent-toolkit/README.md:3-18`, `28-44`) and fixes its main weakness, which is that users may not know the roles exist.

## Rationale

- **Persistence makes this hard to undo.** `/root` is a named volume (`docker-compose.yml:24`, `47-48`). Anything written there outlives container recreation and image rebuilds. An automatic install at first start becomes a lasting change to the user's home that they never chose.
- **The writes are global and change behavior.**
  - The installer edits global `AGENTS.md`/`CLAUDE.md` blocks.
  - It adds `devbox-*` agents and skills.
  - It registers an RTK `PreToolUse` hook that rewrites Bash commands in every session, in every repository (`agent-toolkit/README.md`, "Source and generated files" and "RTK inside Docker").
  - This changes agent behavior well beyond the devbox workflow, so it needs informed consent.
- **Sensitive side effects.** Private backups "may contain sensitive settings" and remain after uninstall (README, manifest paragraph). Users should know these are created.
- **The right user is ambiguous.** Compose runs as root by default. Non-root users need `--user`, `HOME` and `--home` (README, numeric UID paragraph). An automatic startup hook would likely configure the wrong home for those users.
- **Full automation isn't possible anyway.** Codex hooks still need manual trust via `/hooks`, so an "automatic" path would still leave a manual step.
- **Startup stability.** With `restart: unless-stopped` (`docker-compose.yml:45`) and a readiness healthcheck (`:27-37`), a startup installer would run on every restart. A failure there (fsync, atomic exchange, a symlinked destination, or name collisions) could delay or block readiness.
- **Consistency.** Council participants are also selected explicitly (`README.md:112`), so opt-in matches the toolkit's own conventions.

## Alternatives

1. **Automatic install on first start.** Easiest for newcomers, but weak on consent, user identity, global side effects and startup failure modes. Rejected.
2. **Opt-in environment flag, e.g. `DEVBOX_INSTALL_ROLES=claude|codex|both`, unset by default.** Consent is recorded in config, which suits teams that rebuild often. A reasonable later extension, provided it is idempotent, runs as the target user, and doesn't gate the healthcheck.
3. **Silent opt-in with no hint.** This is the status quo, and discoverability is poor.

**When automatic install would be better:** a single-purpose, team-managed devbox where the image owner has already decided the workflow, homes are disposable, and a single known user runs it. Even then, the flag in option 2 is preferable to unconditional installation.

## Risks of the recommendation

- Users may miss the hint and never enable the roles.
- Divergence between documentation and practice.

Both can be mitigated by a concise first-start message and a README "first start" section.

## Validation needed

1. Confirm that the Dockerfile and entrypoint don't invoke the installer. Only the Compose file shows this today (brief, evidence note).
2. On a fresh `ai_devbox_home` volume, confirm that `~/.codex`, `~/.claude` and `~/.local/share/devbox-agent-toolkit/` remain untouched after start and restart.
3. Confirm the hint is shown once (or on demand), changes nothing, and doesn't affect healthcheck timing.
4. Run install and then uninstall on a fresh volume, and confirm prior state is restored, including for a non-root UID.

## Next project-manager task

Record the opt-in decision under `decisions/devbox-first-start-roles/`. Then open a scoped follow-up, with no implementation authorized here, covering:
- the Dockerfile/entrypoint audit,
- the wording and trigger for the first-start hint,
- whether to evaluate the opt-in flag in option 2.

## Votes and remaining objections

### codex (manual)

No verified vote.

### claude (automatic)

No verified vote.

## Validation

Recorded hashes identify the exact decision inputs. Each completed participant turn has its packet and response under packets/ and replies/. Automatic transport diagnostics are under calls/. Project implementation and acceptance checks belong to the subsequent PM task.

## Next PM task

Resolve the recorded blocker before explicitly starting a fresh budgeted council.
