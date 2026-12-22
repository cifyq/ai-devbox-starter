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