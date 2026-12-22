# Council decision 20261201T235811Z-b2f83ad4b9db

**Status** blocked

RunError: Manual packet for codex timed out after 180 seconds.

Participant calls charged: 2 of 6.

## Scope and evidence

- decisions/devbox-first-start-roles-retry-02/brief.md — brief.md — SHA-256 4388208a969aab516fad79cb2723c56fb1472c87975d330e1f60cf1206230d69
- docker-compose.yml — evidence/01-docker-compose.yml — SHA-256 b15813be2776e43530984e86b3ec909e78abd38533ac0afb29d21dd4299447cf
- agent-toolkit/README.md — evidence/02-README.md — SHA-256 4705ec596041ac376d93421c747fd269920a3aa32930813812068b7242e0bdfd

# Decision brief: first-start orchestration roles

## Question

When a user first starts the devbox, should orchestration roles and their
supporting CLI configuration be installed automatically, or should the user
explicitly enable them?

## Constraints

- Evaluate the first-start experience from the user's perspective.
- Treat the supplied files as the decision evidence; cite exact paths and lines.
- Distinguish the devbox image/startup from persistent per-user CLI setup.
- Consider consent, safety, discoverability, persistence, and ease of opting
  out or recovery.
- Do not modify application or implementation code. This council only records
  a recommendation.

## Repository snapshot

- Repository: `/workspace/ai-devbox-starter`
- Revision: `d8c1bec20cac503e4ecc329216725dd5340323ab`
- Branch: `main`; evidence files are clean at the time of this brief.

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

No candidate was frozen.

## Alternatives and tradeoffs

### codex

No completed proposal or review.

### claude

## Proposal: explicit opt-in, with a visible first-start prompt

**Recommendation:** Do not install roles, skills, hooks or instruction blocks automatically. On first start, the devbox should show a short notice with the dry-run and install commands. Installation stays a deliberate step by the user.

## Rationale

- **Per-user configuration persists across rebuilds.** `/root` is the named volume `ai_devbox_home` (`docker-compose.yml:24,47-48`). Any toolkit write survives rebuilds and container recreation. An automatic install would make a lasting change to the user's personal CLI setup, not just to the image.
- **The install changes global CLI behaviour.** It writes:
  - a delimited block in global `AGENTS.md`, `CLAUDE.md` or `copilot-instructions.md`;
  - role profiles and skills;
  - RTK `PreToolUse` hooks that rewrite Bash commands (`agent-toolkit/README.md`, "Source and generated files" and "RTK inside Docker").

  These affect every repository the user opens, not only this project. That calls for informed consent.
- **The current design already assumes explicit install.** `agent-toolkit/README.md:3-19` and `:28-44` document dry-run, install, update and uninstall as user-run steps. Council participants are also selected explicitly (`:114`).
- **A fresh home is not ready for a meaningful install.** Model catalog checks need a signed-in CLI. Codex hooks still need manual trust in `/hooks`. Numeric-UID users need `--home`. An automatic install would often run against the wrong home or produce half-configured results.
- **Opting out stays clean.** If install ran on every start, it would re-apply after a user ran `uninstall` unless a sentinel tracked that choice. That adds state and makes recovery unclear.
- **Safety context.** The container is privileged and mounts the Docker socket (`docker-compose.yml:13-16,23`). Quietly adding command-rewriting hooks in that environment is the riskier default.

## Alternatives

1. **Auto-install on first start, once, guarded by a sentinel.**
   - Gain: best discoverability and zero setup.
   - Cost: modifies personal config without consent; collides with existing user settings; mis-targets UID or custom-home setups; needs sentinel and opt-out logic.
   - Better when: the devbox is a managed team image with a fresh, dedicated home and documented policy.
2. **Opt-in via environment flag**, e.g. `DEVBOX_TOOLKIT_AUTOINSTALL=all` in `.devbox/credentials.env` or Compose.
   - Fits teams that want automation and still records consent.
   - A reasonable extension of the recommendation, but not the default.
3. **Status quo with no notice.**
   - Safe, but the toolkit is hard to discover.

## Tradeoffs and risks

- **Users may never find the toolkit.** Mitigation: the notice, plus a pointer in the devbox README.
- **The notice itself must not write to the user's CLI configuration.** Any "notice already shown" marker should live outside the CLI config directories, or the notice should simply be shown each time.
- **A mismatch between image and installed config after `make update`.** The notice should also appear when the manifest version is older than the image toolkit.

## Validation

- **Fresh volume:** start the devbox and confirm that `~/.codex`, `~/.claude`, `~/.copilot`, `~/.agents/skills` and `~/.local/share/devbox-agent-toolkit/` are unchanged by startup. Confirm the notice appears.
- **Dry-run:** confirm the dry-run in the notice runs as the intended user and reports the planned writes.
- **Install, then uninstall:** confirm uninstall restores the earlier values, and that restarting the container does not re-install.
- **Numeric UID:** with `--home`, confirm the notice gives the correct command.
- **Regression tests:** run the existing suite (`agent-toolkit/tests`).

## Next project-manager task

Write a short specification, without changing any code, for the first-start notice. It should cover:

- the trigger condition;
- the exact wording and commands, including dry-run first;
- the version-drift message;
- where any "notice shown" state lives;
- whether to add the opt-in environment flag (Alternative 2), with acceptance criteria taken from the validation list above.

## Votes and remaining objections

### codex (manual)

No verified vote.

### claude (automatic)

No verified vote.

## Validation

Recorded hashes identify the exact decision inputs. Each completed participant turn has its packet and response under packets/ and replies/. Automatic transport diagnostics are under calls/. Project implementation and acceptance checks belong to the subsequent PM task.

## Next PM task

Resolve the recorded blocker before explicitly starting a fresh budgeted council.
