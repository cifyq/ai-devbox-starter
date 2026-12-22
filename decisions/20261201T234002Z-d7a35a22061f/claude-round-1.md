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