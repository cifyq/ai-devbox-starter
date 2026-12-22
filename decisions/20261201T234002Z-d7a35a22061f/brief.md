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
