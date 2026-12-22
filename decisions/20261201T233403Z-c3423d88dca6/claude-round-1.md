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