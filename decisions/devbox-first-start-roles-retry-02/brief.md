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
