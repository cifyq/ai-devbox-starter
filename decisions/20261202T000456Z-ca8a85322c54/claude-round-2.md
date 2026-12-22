# Round 2 review: first-start orchestration roles

## Agreement

Both proposals recommend **explicit opt-in**. Both say the devbox should become ready without writing per-user CLI configuration, and both offer pre-provisioned team images as the case where auto-install makes sense. I support that recommendation. The strongest supplied evidence is that `/root` is a persistent named volume (`docker-compose.yml:24,47-48`). An install would also add global instruction blocks, skills and RTK `PreToolUse` hooks that affect every session (`agent-toolkit/README.md:66-70`, RTK section). Several steps need user judgment: Codex hook trust, name collisions, and choosing the home for a non-root user (`agent-toolkit/README.md:46-52,73`).

## Disagreements

1. **Default scope of the suggested command.** Codex suggests previewing one client (`--cli codex --dry-run`) and treating `--cli all` as a deliberate choice. Claude points to the existing `--cli all` preview (`README.md:10`). Showing per-client preview first is better for consent, since each client has different auth and hook implications.
2. **Next PM task.** Codex proposes a validation walkthrough. Claude proposes acceptance criteria for a hint. These depend on each other: write the criteria first, then use the walkthrough to check them.
3. **Fresh-home auto-install alternative (Claude).** Detecting a "fresh home" by the absence of `~/.codex`, `~/.claude` or `~/.copilot` is unreliable. The image or a CLI login may create those directories. The alternative also cannot activate the Codex hook without the user's trust step. Either drop it or record these limits.

## Missing evidence

- **`.devbox/identity.yaml` (service `installation`)** is pulled in through `extends` (`docker-compose.yml:3-5`) but was not supplied. It could set `user`, `command`, `entrypoint` or extra volumes. The brief's claim that Compose "does not itself invoke the toolkit installer" is verified only for `docker-compose.yml`.
- **Dockerfile and entrypoint.** We cannot confirm what writes `/run/devbox/ready`. We also cannot confirm that the image does not pre-seed CLI configuration under `/root`.
- **A hint mechanism.** Claude's `devbox-toolkit status` command and login banner are not documented anywhere. They should be labeled as proposed, not existing.
- **Citation precision.** Claude cites `README.md:16-19` for the manifest and backups. Those are described around `README.md:75`. Lines 16-19 cover only uninstall.

## Concrete revisions to the candidate

- Say clearly that a hint, if adopted, is image-level output and writes nothing to the home volume. A suppression flag would itself be persistent state and needs an explicit location.
- Show per-client dry-run first, then `--cli all`, then the uninstall preview (`README.md:17`).
- Show the non-root `--home` form only when the session is not running as root.
- Record a staleness signal (manifest older than the image after `make update`) as desirable but unspecified.
- State that this decision grants no implementation permission (`README.md:122` area).

## Recommendation

Adopt **explicit per-CLI opt-in with a nonblocking discovery hint**. Keep team provisioning as the documented alternative. It should apply only when the team has fixed the clients, the UID/home, and hook trust in advance.

## Validation

1. Inspect `identity.yaml`, the Dockerfile and the entrypoint to confirm that nothing writes under `/root` CLI directories on start.
2. On a fresh volume, confirm there are no `devbox-*` agents, hooks or instruction blocks, and that the container is healthy within `start_period`.
3. On a populated volume, recreate the container and diff the CLI directories before and after. They should be unchanged.
4. Run the full round trip: dry-run (no changes), install, a user edit, uninstall (edit preserved), then restart (removal respected). Run `agent-toolkit/tests` as well.
5. Check the non-root UID path end to end.

## Next PM task

Collect and review the missing startup evidence (`identity.yaml`, Dockerfile, entrypoint). Then write acceptance criteria for the hint covering wording, location, show and suppress conditions, and the requirement that it makes no writes. Attach the walkthrough above as the acceptance test plan.