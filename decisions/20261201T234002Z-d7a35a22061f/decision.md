# Council decision 20261201T234002Z-d7a35a22061f

**Status** blocked

RunError: Project input changed: agent-toolkit/README.md. Start a fresh council with updated evidence.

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

**Recommendation:** Keep the image and container startup free of any per-user CLI configuration writes. Roles, skills, hooks and instruction blocks should be installed only when the user runs `devbox-toolkit install`. Improve discoverability by having first start print a one-time, read-only notice that shows the dry-run and install commands.

### Rationale

- **The image and the user's home are separate layers.** `docker-compose.yml:24,47-48` mounts a persistent named volume at `/root`. The installer writes into that volume: `~/.codex`, `~/.claude`, global `AGENTS.md`/`CLAUDE.md` blocks, and manifests and backups under `~/.local/share/devbox-agent-toolkit/` (README "Source and generated files" and manifest paragraphs). An automatic install at startup would turn an image rebuild into a change to persistent user state. That change would also run again on every restart (`restart: unless-stopped`, `docker-compose.yml:45`).
- **Consent and safety.** The install adds a Bash `PreToolUse` hook (README "RTK inside Docker"). It changes model and concurrency settings and global instructions. It also creates backups that "may contain sensitive settings." The container runs privileged with the Docker socket mounted (`docker-compose.yml:13-16,23`), so anything that changes what agents do by default deserves an explicit decision. Codex already requires the user to trust the hook in `/hooks`, so a silent install would leave a half-activated state.
- **The documented design is already opt-in.** The README documents dry-run, install, update and uninstall as user-run steps (`agent-toolkit/README.md:3-18,28-44`). Council participants are selected explicitly, and calls consume provider quota (`:112,120` and the council section). An automatic install would contradict this model.
- **The installer depends on context known only at run time.** The right UID, `--home`, custom `CODEX_HOME`/`CLAUDE_CONFIG_DIR`, and collision resolution are all things the user decides. Startup code cannot infer them safely.
- **Recovery is clearer.** Opt-in keeps the uninstall and restore semantics meaningful: there is an original state the user knowingly departed from.

### Alternatives

1. **Automatic install on first start.** This is best for a single-purpose, single-user devbox where the toolkit is the whole point and the home volume is fresh. The cost is surprise edits, hook activation without review, and wrong-user installs.
2. **Opt-in through an environment flag**, such as `DEVBOX_AUTO_TOOLKIT=claude|codex|both` in `.devbox/credentials.env` or Compose `environment`. The flag would run the install idempotently at startup, only for an empty manifest. This is a reasonable middle ground for teams that provision many devboxes. It is still consent, just declared ahead of time.
3. **Status quo with no hint.** This is safe but less discoverable.

### Tradeoffs and risks

- Opt-in adds a step, and users may never find the roles. The first-start notice addresses this.
- The notice must not write into `/root` other than a "shown" marker. Alternatively it can be stateless, for example a message printed at shell login when no manifest exists.
- If alternative 2 is adopted later, a failing install must not block the healthcheck (`docker-compose.yml:27-37`). The flag should also be ignored when a manifest already exists, so a rebuild doesn't override uninstall or user edits.

### Validation

- On a fresh `ai_devbox_home` volume, confirm that start and restart leave `~/.codex`, `~/.claude` and `~/.local/share/devbox-agent-toolkit/` untouched.
- Confirm the notice appears, and stops appearing once a manifest exists.
- Run dry-run, install, uninstall and reinstall, and confirm the backups and restore work (the existing `unittest` suite plus a container-level smoke test).
- Run the same check as a non-root UID with `--home`.

### Next project-manager task

Draft a short design note, without implementing it, for the read-only first-start notice: where it is emitted, what condition triggers it, and its exact text. Also list the acceptance tests above. Record alternative 2 as a deferred option with its preconditions.

## Votes and remaining objections

### codex (manual)

No verified vote.

### claude (automatic)

No verified vote.

## Validation

Recorded hashes identify the exact decision inputs. Each completed participant turn has its packet and response under packets/ and replies/. Automatic transport diagnostics are under calls/. Project implementation and acceptance checks belong to the subsequent PM task.

## Next PM task

Resolve the recorded blocker before explicitly starting a fresh budgeted council.
