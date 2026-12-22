# Candidate decision: first-start orchestration roles

## Decision

Require explicit user opt-in before installing orchestration roles or writing
their persistent per-user CLI configuration. Do not make devbox readiness
depend on toolkit installation. Provide a concise, nonblocking first-start
hint that explains the roles and points to a per-client `--dry-run` command;
make `--cli all` an explicit choice. The hint itself must not write user
configuration.

## Scope and rationale

This decides the default first-start behavior, not whether the toolkit is
available in the image. Compose mounts a named persistent volume at `/root`
(`docker-compose.yml:21-24,47-48`), while the toolkit README documents
installation, dry-run, and uninstall as user-run commands after startup
(`agent-toolkit/README.md:7-19`). The toolkit describes global instructions,
skills, hooks, and configuration with recovery implications
(`agent-toolkit/README.md:65-80`); users should choose which CLI and home to
change. A nonblocking hint addresses discoverability without silently changing
that persistent state.

Do not treat an empty home or absent CLI directory as user consent. A
team-managed devbox may choose and provision a standard setup when its owner
has already selected the target clients and user/home. That is an explicit
team provisioning decision, not the general first-start default.

## Rejected alternatives and tradeoffs

- **Unconditional auto-install:** rejected because it writes persistent
  per-user configuration without user choice and may target the wrong client
  or home. It would reduce setup steps and improve immediate discoverability.
- **Auto-install only on a fresh home:** rejected as a default because
  directory absence does not establish consent or the intended identity/home.
- **No first-start guidance:** rejected because users may not discover the
  available roles. The hint adds a small amount of startup messaging.

## Required validation before implementation

1. Inspect `.devbox/identity.yaml`, the Dockerfile and startup/entrypoint path;
   the supplied Compose file alone cannot prove that no other startup path
   installs configuration.
2. With fresh and populated persistent homes, verify that skipping setup and
   recreating the container does not change CLI configuration and does not
   delay readiness. Verify that the hint performs no writes.
3. Test the hint with a newcomer: locate the per-client preview, identify the
   target CLI/home, and find the documented uninstall preview without coaching.
4. Exercise preview, install, a later user edit, uninstall and restart for
   root and non-root users. Confirm the preview is read-only, later edits are
   preserved/reported as documented, and removal persists.
5. After opt-in, verify the selected roles and instructions in a fresh CLI
   session. Include the documented agent-toolkit regression tests.

## Unresolved implementation details

The hint's exact text, location, display/suppression conditions, and whether it
should signal an outdated install after an image update remain to be designed.
This decision authorizes no implementation.
