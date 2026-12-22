# Decision brief: first-start orchestration roles

## Question

When a user first starts the devbox, should orchestration roles and their
supporting CLI configuration be installed automatically, or should the user
explicitly enable them?

## Constraints

- Evaluate the first-start experience from the user's perspective.
- Use only the supplied files as evidence; cite exact paths and lines.
- Distinguish the devbox image/startup from persistent per-user CLI setup.
- Consider consent, safety, discoverability, persistence, and ease of opting
  out or recovery.
- Do not modify application or implementation code. This council only records
  a recommendation.

## Repository snapshot

- Repository: `/workspace/ai-devbox-starter`
- Revision: `198796e39bf4f656faa68fb8f2881803731f2554` (`main`); both evidence
  files are clean at this revision.

## Evidence

- `docker-compose.yml:1-48`: Compose service, including the persistent `/root`
  home volume (`:24`, `:47-48`), workspace and Docker socket mounts,
  `restart: unless-stopped` (`:45`) and the readiness healthcheck (`:27-37`).
  The file itself does not invoke the toolkit installer.
- `agent-toolkit/README.md:3`: the main session coordinates five roles; the
  toolkit now targets Codex, Claude Code and GitHub Copilot CLI.
- `agent-toolkit/README.md:5-19`: explicit `devbox-toolkit install` /
  `uninstall` with `--dry-run` and a `--cli` selector, run after the devbox is
  up.
- `agent-toolkit/README.md:28-52`: direct-checkout install and non-root UID /
  custom home handling are explicit user-run steps.
- `agent-toolkit/README.md:62-75`: what the installer writes (global
  instruction blocks, roles, skills, settings, hooks, manifests, private
  backups) and how uninstall restores it.
- `agent-toolkit/README.md:134-138`: RTK `PreToolUse` hooks registered by the
  installer; Codex hook trust remains a manual step.

## Assumptions

- No entrypoint or Dockerfile step is supplied; assume nothing beyond what the
  two files show about whether startup runs the installer.
- The decision concerns the default behavior for a fresh `ai_devbox_home`
  volume.

## Acceptance criteria

Recommend one option, explain tradeoffs and when the alternative would be
better, list follow-up validation, and stay within 500 words.
