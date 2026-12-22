## Proposal: explicit opt-in, with a visible first-start prompt

**Recommendation:** Ship the toolkit in the image, but don't write per-user CLI configuration until the user runs `devbox-toolkit install`. On first start, show a short hint that points to the existing dry-run command (`agent-toolkit/README.md:9-11`).

### Rationale

- **The image and per-user setup are separate layers.** Compose builds the image and starts the container without calling the installer (`docker-compose.yml:1-48`). The README already treats installation as a step after the devbox is running (`agent-toolkit/README.md:7-11`), and direct-checkout installation is also user-run (`agent-toolkit/README.md:28-44`).
- **Writes persist across rebuilds.** `/root` is a named volume (`docker-compose.yml:24`, `docker-compose.yml:47-48`). An automatic install would survive `make update`, so the user would inherit configuration they never chose.
- **The installer changes behaviour beyond the roles.** It inserts a block into global `AGENTS.md`, `CLAUDE.md` or `copilot-instructions.md`. It registers RTK `PreToolUse` hooks that rewrite commands. It also installs personal skills. These affect every CLI session, not only orchestration work. That warrants consent.
- **Some steps need user judgment anyway.**
  - The user must trust the Codex hook in `/hooks`.
  - Name collisions report a path and need a decision.
  - A non-root UID needs a chosen `--home`.
  - Backups "may contain sensitive settings."

  Automatic installation cannot make these decisions well.
- **Opt-in already has good recovery tools.** Dry-run, uninstall, a manifest and restoring backups are documented (`agent-toolkit/README.md:16-19`). Consent matches this design.

### Alternatives

1. **Auto-install on first start when the home is fresh**, meaning no manifest and no existing `~/.codex`, `~/.claude` or `~/.copilot`, with an opt-out variable. This is better for team images where everyone wants the same workflow and no personal configuration exists yet.
2. **Auto-install the launcher and skills only**, leaving out hooks and global instructions. This is lower impact, but it splits the toolkit into two states that are harder to explain and test.
3. **Do nothing on first start.** This is simplest, but users may never find the roles.

### Tradeoffs and risks

- **Opt-in costs discoverability and adds one step.** The hint reduces this.
- **Version drift.** After `make update`, users must re-run the install command (README line 14). The hint could flag a manifest that is older than the image.
- **Startup must not block readiness.** The hint must not affect the healthcheck (`docker-compose.yml:27-37`).
- **The existing container is highly privileged** (`docker-compose.yml:13-16`, `docker-compose.yml:23`). Any startup automation that edits user configuration would run with broad host access, which is another reason to avoid silent writes.

### Validation

1. **Fresh-volume start:** confirm no `devbox-*` agents, hooks or instruction blocks exist under the CLI directories. Confirm the hint appears and the container becomes healthy.
2. **Round trip:** run install dry-run, install, then uninstall dry-run and uninstall. Confirm pre-existing user settings are restored and later edits are preserved. Use the existing regression tests (README, final section).
3. **Non-root UID:** confirm the hint gives a correct `--home` example.
4. **Re-running the hint** after install, and after an image update, reports the state accurately and does not repeat itself unnecessarily.

### Next project-manager task

Write acceptance criteria for the first-start hint covering:
- its wording,
- where it appears (login banner or `devbox-toolkit status`),
- when it is shown (not installed, or installed but outdated after an image update),
- how to suppress it.

Have the council record the auto-install-on-fresh-home option as the documented alternative for team images. No implementation is authorized by this decision.