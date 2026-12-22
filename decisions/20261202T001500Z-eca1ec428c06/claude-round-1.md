## Proposal: keep the toolkit opt-in, and make it discoverable at first start

**Recommendation:** On a fresh `ai_devbox_home` volume, the devbox image and startup should **not** install roles, skills, hooks or instruction blocks. The user runs `devbox-toolkit install --cli <choice>` after a `--dry-run` (`agent-toolkit/README.md:5-19`). Add a non-mutating first-start hint (a readiness message or MOTD) that shows the dry-run and install commands.

## Rationale

- **Persistent, user-scoped writes.** The installer writes global `AGENTS.md`/`CLAUDE.md`/`copilot-instructions.md` blocks, agents, skills, settings, hooks, manifests and private backups (`agent-toolkit/README.md:62-75`). These land in `/root`, which is a named volume (`docker-compose.yml:24`, `:47-48`). They outlive rebuilds and would shape every later CLI session without the user agreeing to it.
- **Behavior-changing hooks.** RTK `PreToolUse` hooks rewrite Bash commands (`README.md:134-138`). Installing these silently changes how agents execute commands. Codex hook trust is manual anyway, so auto-install would leave a half-activated state for Codex.
- **Sensitive data.** The README warns that backups "may contain sensitive settings" (`README.md:62-75`). Creating them without consent is undesirable.
- **Wrong-target risk.** The correct home, UID and CLI set depend on the user (`README.md:28-52`, `--cli` selector at `:5-19`). An automatic startup run as root can't know that a user intends a non-root UID or custom `CLAUDE_CONFIG_DIR`.
- **Repeated startup.** With `restart: unless-stopped` (`docker-compose.yml:45`) and a 2-minute readiness window (`:27-37`), an install on startup would re-run on every boot. It could then conflict with later user edits or uninstalls, and it adds latency and failure modes to the readiness gate.
- **Separation of concerns.** The image provides binaries (RTK, `devbox-toolkit`). Per-user CLI configuration remains a user action. This matches the current Compose file, which does not invoke the installer.

## Alternatives

1. **Auto-install on first start.** This is better for managed fleets or onboarding templates where an admin has already chosen the CLIs and accepted the hooks.
2. **Env-gated auto-install** (e.g. an opt-in variable in `.devbox/credentials.env`-style config). This is a reasonable middle ground for teams. It should default to off, run once per volume (using a sentinel in the manifest directory), honor `--cli`, and never block readiness.

## Tradeoffs and risks

- Opt-in costs discoverability: new users may never learn the roles exist. The first-start hint mitigates this.
- An extra manual step slows first use slightly.
- The hint must not depend on network access or provider login, and must not write into CLI config directories.

## Validation

1. Inspect the Dockerfile and entrypoint (not supplied here) to confirm nothing calls `devbox-toolkit install` or `install.py`.
2. Start on a fresh volume and assert that no `devbox-*` agents, toolkit instruction blocks, RTK hook entries or `~/.local/share/devbox-agent-toolkit/` manifests exist.
3. Confirm the hint appears once, is read-only, and does not delay the healthcheck.
4. Run the install round-trip on a fresh home: `--dry-run`, install, uninstall, and verify the original state is restored. The existing unittest suite covers part of this.
5. If alternative 2 is adopted later, test the sentinel's idempotence across restarts and after a user-initiated uninstall.

## Next project-manager task

Record "opt-in by default" as the decision. Then open a follow-up task to specify the first-start discoverability hint: its wording, where it appears, and the acceptance tests in validation steps 1–3. This task needs no installer changes and comes with no implementation authorization beyond that.