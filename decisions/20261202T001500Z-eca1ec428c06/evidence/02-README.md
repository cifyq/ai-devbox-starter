# Devbox agent toolkit

Start Codex, Claude Code or GitHub Copilot CLI in any repository inside the devbox. The main session coordinates five available roles. A small user instruction points to the development workflow on demand. The toolkit also installs `devbox-context-budget` and `agent-council`. Any terminal-capable devbox agent can coordinate a council through `devbox-council`.

## Install or update

From the starter checkout, with its devbox running on the new image:

```sh
docker compose exec ai-devbox devbox-toolkit install --cli all --dry-run
docker compose exec ai-devbox devbox-toolkit install --cli all
```

Choose `--cli codex`, `--cli claude` or `--cli copilot` for one client. The legacy `--cli both` and omitted selector still target Codex and Claude. Use `--cli all` to include Copilot. Start a fresh CLI session. For updates, rebuild the image with `make update`, then repeat the install command. The manifest distinguishes maintained files from user edits. Run the preview as the intended container user so it can report inaccessible destinations. The actual install also tests whether it can preserve the ownership and permissions of existing files. To remove only toolkit configuration:

```sh
docker compose exec ai-devbox devbox-toolkit uninstall --cli all --dry-run
docker compose exec ai-devbox devbox-toolkit uninstall --cli all
```

To install directly from a mounted checkout, start in the repository root **inside Ubuntu**. Provision missing system dependencies as root:

```sh
apt-get update && apt-get install -y python3-tomlkit python3-yaml
./scripts/install-rtk.sh
```

As the intended CLI user, put the council launcher on your path and then install the configuration:

```sh
mkdir -p "$HOME/.local/bin"
launcher="$HOME/.local/bin/devbox-council"
source_cli="$(pwd -P)/agent-toolkit/council_cli.py"
export PATH="$HOME/.local/bin:$PATH"
(
  set -e
  test "$launcher" -ef "$source_cli" || ln -sT -- "$source_cli" "$launcher"
  devbox-council guide
  ./agent-toolkit/install.py install --cli all --dry-run
  ./agent-toolkit/install.py install --cli all
)
```

Keep this checkout mounted at the same path. The symlink picks up updates there. If the link command reports an existing file, inspect it and resolve the name before continuing. Ensure `$HOME/.local/bin` is on the PATH of future CLI sessions, including non-login shells. To remove the checkout launcher after uninstalling the toolkit, remove that symlink from `$HOME/.local/bin`.

Compose's default user is root, with a named volume mounted at `/root`. For a numeric UID, give that user a writable persistent home, set `HOME` for both installation and the CLI process, and run the installer as that UID. For example, given an existing user-owned volume mounted at `/home/dev`:

```sh
docker compose exec --user 1001:1001 -e HOME=/home/dev ai-devbox devbox-toolkit install --home /home/dev --cli all
```

The UID and path above are examples. `--home` ignores the caller's CLI directory overrides. For custom locations, use `--codex-dir '/path with spaces/codex'`, `--claude-dir '/path with spaces/claude'` or `--copilot-dir '/path with spaces/copilot'` and start the respective CLI with the matching `CODEX_HOME`, `CLAUDE_CONFIG_DIR` or `COPILOT_HOME`. When an explicitly selected directory differs from the one in the manifest, the installer reports both paths and prints the command for removing the old installation. It checks both `$HOME/.agents/skills` and `$CODEX_HOME/skills` for conflicting Codex skills. Persist custom directories outside the home separately.

## Start a feature

> Coordinate a feature to export filtered orders as CSV. First inspect this repository's instructions and establish the acceptance criteria and baseline. Use the devbox workflow, delegate independent work where useful, and record decisions and evidence under tasks/export-orders/. Ask before installing any proposed skill. Deliver the reviewed snapshot and the actual final checks.

Use the project's existing feature records when available. The coordinator owns the repository-local brief, design, status, findings and checkpoint. Only shared instructions and blank templates are installed globally. A coder can request verification, the reviewer returns a verdict, and the coordinator records it.

In a new Copilot session, open `/agent` to see the five roles. For example, ask “Coordinate this feature. Have devbox-researcher inspect the repository and devbox-reviewer review the integrated change.” To work directly with a single role, start `copilot --agent devbox-reviewer`.

## Source and generated files

| Source | Installation |
| --- | --- |
| `roles/*.md` | Each role's first paragraph is its description and the rest its instructions. Codex receives `$CODEX_HOME/agents/devbox-*.toml`. Claude receives `$CLAUDE_CONFIG_DIR/agents/devbox-*.md`. Copilot receives `$COPILOT_HOME/agents/devbox-*.agent.md` with repository instructions enabled for delegated tasks. |
| `adapters/{codex,claude,copilot}/models.toml` | Role models and coordinator preferences. Edit a mapping and reinstall. For your own persistent copy, pass `--models-dir <directory>` containing a `<cli>/models.toml` for each selected client. |
| `workflows/feature-development.md`, `templates/feature/` | Copied below each selected CLI's config directory in `devbox-toolkit/`. The coordinator pointer is a delimited block in global `AGENTS.md` (a nonempty `AGENTS.override.md` takes priority) or in the personal `CLAUDE.md` or `copilot-instructions.md`. |
| `skills/devbox-context-budget/SKILL.md` | Codex discovers it in `$HOME/.agents/skills/`, Claude and Copilot in their own config directory’s `skills/`. Invoke as `$devbox-context-budget` in Codex or `/devbox-context-budget` in Claude or Copilot. |
| `skills/agent-council/SKILL.md` | The same installer destinations expose `$agent-council` in Codex and `/agent-council` in Claude or Copilot. Clients that discover personal skills in `~/.agents/skills/` can load this copy. `devbox-council guide` prints the same instructions for every CLI. |
| `adapters/__init__.py` | Generates native agent profiles and declares CLI-specific settings. Add a supported adapter here when its discovery and configuration have been verified. |

Personal CLI directories default to `~/.codex`, `~/.claude` and `~/.copilot`. User and project instructions still apply. Existing unrelated agents, settings and hooks are preserved. Release files use the `devbox-` namespace. Before writing, the installer checks the names of Codex roles, including roles referenced by `config_file`, and personal Claude commands that already provide `/devbox-context-budget`. A collision reports the path and a resolution. Save a customized generated role under a new filename **and role name** before restoring or uninstalling it. [Codex role configuration](https://developers.openai.com/codex/config-reference/) · [Claude skill and command precedence](https://code.claude.com/docs/en/skills#resolve-skills-that-share-a-name)

Each adapter's manifest records generated file hashes and the specific settings, hook and instruction block it owns under `$HOME/.local/share/devbox-agent-toolkit/`. The installer checks destination permissions before publishing changes. A private backup records original bytes, ownership, mode and POSIX access ACLs. Uninstall restores earlier managed values, preserves later user edits and reports which files or settings it kept. Private backups remain available there after uninstall. Backups may contain sensitive settings.

The installer syncs the journal and its directories before applying changes, then syncs changes on each destination filesystem before clearing the journal pointer. Recovery requires filesystems that honor file and directory `fsync`. Updates to existing configuration and council reports use Linux atomic file exchange. If the filesystem lacks this operation, the update fails. When simultaneous saves leave multiple versions, the conflict message identifies the recovery file. Rerun the installer after an interruption to resume the transaction. If a recorded destination directory has become a symlink, recovery pauses with the journal intact. Restore the original directory at the reported path and rerun the command. If a previous installer deleted a file before recording its access ACL and recovery needs to restore it, follow the diagnostic to restore the original file and permissions from your own backup.

## Joint decisions between agent CLIs

From any of the nine CLIs, ask the main session to read `devbox-council guide` and coordinate a decision. For example, “Convene Gemini and Kimi to decide whether CSV exports should use a background job. Use the latency measurements in `tests/export-results.md`. Record both votes before reporting an agreement.” The native skill is also available after toolkit installation. [Copilot personal skills](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference) · [Qwen personal skills](https://qwenlm.github.io/qwen-code-docs/en/users/features/skills/) · [Kimi personal skills](https://www.kimi.com/code/docs/en/kimi-code-cli/customization/skills)

In the project directory, run `devbox-council list` to check which participants are installed and which can run automatically. IDs are `codex`, `claude`, `cursor`, `copilot`, `gemini`, `qwen`, `kimi`, `opencode` and `kilo`. An unreadable personal agent profile can mark an individual CLI as manual. Explicit manual selection checks the installed CLI version and help without loading the profile for automatic dispatch. The coordinator can be any of them. Each selected CLI needs its own configured login and provider. Only the brief and selected evidence are supplied as project input. Calls go to each selected provider and use its account quota.

The image includes automatic transports for Codex, Claude, Copilot, Gemini, Qwen, OpenCode and Kilo. `list` checks the installed versions, required flags and transport setup in a disposable directory. The council repeats preparation before charging each turn. Codex prepares a private CLI home with the selected model, provider and supported login. It excludes personal instruction files and checks the effective MCP server list before reserving a turn. If the adapter cannot preserve the login or verify isolation, `list` reports `--manual codex`.

Google external-account credentials that invoke an executable require manual exchange for a selected Vertex login. The command and its token cache can depend on the directory where the native client starts.

Run `list` from the directory where you would start the participant. Codex, Claude, Copilot, Qwen, OpenCode and Kilo check the project settings their native clients can discover there. When a project configuration or Qwen dotenv could change the provider, account or model in an isolated turn, select `--manual` for that participant and relay the packet using the intended profile. The CLI and its companion executables can be on a project-relative `PATH`, including `./node_modules/.bin`. For Node-based clients, an exported `NODE_EXTRA_CA_CERTS` path resolves from the directory where you start the council, including during availability checks. [Claude project settings](https://code.claude.com/docs/en/settings)

Claude checks local and remote managed settings and its plugin inventory before receiving the packet. Exported mTLS client certificate and key paths resolve from the launch directory. Use absolute paths in personal Claude settings or select `--manual claude`. Exported Vertex credential paths and the Bedrock variables `AWS_CONFIG_FILE`, `AWS_SHARED_CREDENTIALS_FILE` and `AWS_WEB_IDENTITY_TOKEN_FILE` retain their meaning in the temporary directory. If Claude’s personal settings supply a relative Vertex or AWS credential path, use an absolute path there or select `--manual claude`. A file-backed Vertex external account needs an absolute subject-token path, including when the shell selects the credential file. Use `--manual claude` for a personal `apiKeyHelper` or an active AWS backend with `awsCredentialExport` or `awsAuthRefresh`. These commands can read credentials relative to the launch directory. A selected AWS profile that relies on a relative web identity token inside its INI file or a credential helper also requires manual exchange. If the installation cannot establish that managed hooks are inactive, select `--manual claude` and verify the restrictions before relaying evidence. [Claude managed settings](https://code.claude.com/docs/en/managed-settings) · [Claude hook precedence](https://code.claude.com/docs/en/hooks) · [Claude Bedrock authentication](https://code.claude.com/docs/en/amazon-bedrock) · [AWS shared file locations](https://docs.aws.amazon.com/sdkref/latest/guide/file-location.html)

Gemini checks managed settings and the effective authentication method before reserving a call, including when the provider is configured entirely in the shell. The isolated turn reads supported authentication and endpoint settings from the home dotenv, respects shell precedence, and resolves exported relative Google credential paths from the coordinator’s directory. An enabled local Gemma model router requires `--manual gemini` to retain its classifier. File-backed Google external accounts need an absolute subject-token path when Vertex or Code Assist can select them, including through service account impersonation. Personal prompt-file and trace-output overrides are disabled for these turns. An unsupported authentication setup is reported as requiring `--manual gemini`. When trust changes the selected dotenv, including when an untrusted workspace loads no file, `list` reports manual mode. The same applies when project settings could select a different provider or account. Personal Gemini settings may contain JSON comments. File-backed OAuth refreshes carry over to the next turn, including after a failed command. When the selected login uses encrypted credential storage and a legacy OAuth file still needs migration, complete the migration with Gemini in its personal home or use `--manual gemini`. If another login changes the saved credentials during refresh, the diagnostic gives the location of the private recovery file. [Gemini environment configuration](https://geminicli.com/docs/reference/configuration/) · [Gemini policies](https://geminicli.com/docs/reference/policy-engine/)

Copilot reads the packet on standard input and uses a temporary session store, so its council turns stay out of interactive history. On Linux, a provider already configured for bring-your-own-key offline mode (`COPILOT_OFFLINE=true`) can run automatically when the adapter can verify the local policy and preserve the selected profile. A repository that selects `model` or `modelProviderId` in `.github/copilot/settings.json` or `settings.local.json` requires `--manual copilot` so the packet goes to the intended provider. An account using GitHub-managed authentication or a profile with unverifiable managed policy requires `--manual copilot`. Check the restrictions in that session before sharing the packet. [Copilot programmatic input](https://docs.github.com/en/copilot/how-tos/copilot-cli/automate-copilot-cli/run-cli-programmatically) · [Copilot configuration](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference) · [Copilot managed hooks](https://docs.github.com/en/copilot/reference/hooks-reference)

Qwen uses a temporary profile and logging directory for council turns. Its isolated working directory prevents a dotenv in a scratch parent directory from overriding the selected credentials. It disables prompt telemetry and API request logging, and its log cleanup runs in the temporary directory. A user settings migration can run on the private copy. For automatic Vertex turns, each selected file-backed external account needs an absolute subject-token path, including when the SDK discovers the default credentials file in the home directory. In Qwen, use an absolute credential path in a home dotenv, or export the path from the project shell. If the effective credential path comes from a relative dotenv or settings entry, `list` reports `--manual qwen`. Use `--manual qwen` for file-backed Qwen OAuth or subscription logins, or when the native CLI would rewrite system settings. [Qwen logging settings](https://qwenlm.github.io/qwen-code-docs/en/users/configuration/settings/)

OpenCode and Kilo run with a temporary native session database, cache and state directory. The transport checks the native storage paths and clears configured instruction-file lists before sending the packet. Managed configurations that prevent this verification require manual exchange. Provider eligibility respects the CLI’s enabled and disabled provider settings. An external plugin can choose the provider or credentials. Profiles that depend on such plugins require manual relay in their native session. The Bedrock check follows the selected model’s SDK, including per-model overrides. The built-in Bedrock provider can use the selected AWS profile’s shared configuration and credentials. A standalone Bedrock SDK alias with only a shared AWS profile requires manual exchange. Its automatic mode needs credentials supported by that SDK, such as explicit access keys or a bearer token. For Vertex, an exported credential path retains its meaning relative to the launching directory. The uppercase variable takes precedence over its lowercase spelling. When the Google SDK discovers a credential file in the user's home, the isolated home exposes it at the same location. This preserves native provider selection when several providers are available. If automatic dispatch cannot preserve a selected login, use the manual mode reported by `devbox-council list`. The council record under `decisions/` remains available after the temporary session is removed. [OpenCode storage](https://opencode.ai/docs/cli/providers/) · [AWS shared profile paths](https://docs.aws.amazon.com/sdkref/latest/guide/file-location.html)

Kimi Code 2.8.1 accepts its headless prompt as a command-line argument. Select `--manual kimi` and paste each packet into a fresh interactive session configured for the selected provider. Use an isolated Kimi home, an empty `--skills-dir`, and an `--agent-file` declaring `tools: []` and `subagents: []`. Check the restrictions before sharing the packet. [Kimi CLI](https://moonshotai.github.io/kimi-code/en/reference/kimi-command)

Cursor can coordinate directly. To include Cursor as a voting participant, select `--manual cursor`. Its CLI supports read-only Ask mode, but currently offers no verified per-run switch that covers inherited hooks, plugins and subagents. Use a fresh, restricted Cursor session in an empty workspace with `agent --mode ask --sandbox enabled`; verify the account's enabled integrations and subagent restrictions before relaying a packet. If these controls are unavailable, record the run as blocked. [Cursor CLI modes](https://cursor.com/docs/cli/using) · [Cursor CLI maintainer discussion](https://forum.cursor.com/t/cursor-cli-a-locked-down-headless-mode-file-tools-only-no-hooks-mcp-plugins-enforced-tool-allowlist/173496/14)

```sh
devbox-council start --participants codex,claude --brief brief.md --evidence tests/export-results.md
read -r -p 'Run directory printed by start: ' run
devbox-council review "$run"
# Read the independent proposals and cross-reviews, then write the candidate file.
devbox-council vote "$run" --candidate proposed-decision.md
devbox-council status "$run"
```

For a participant listed as manual, add its name to `--manual` at the start. For each round, `packet RUN NAME` prints the exact prompt for a fresh session in that CLI. Submit its actual output with `reply RUN NAME --file response.md`. If the file is unreadable or changes while being read, finish saving it and retry the same reply before the original deadline. The issued packet and its call reservation remain valid. Use `block RUN --reason TEXT` if it cannot participate. An automatic call has a 180-second timeout. A manual reply's deadline starts when its packet is issued. Automatic and manual participants can sit on the same council.

Before charging an automatic turn, the coordinator rechecks the CLI version and required capabilities against the run record. A changed version blocks the run. Probes and turns use a private temporary directory outside the project, even when the shell sets a project-local `TMPDIR`. Terminating the coordinator with Ctrl+C, SIGHUP or SIGTERM stops active participant process groups. After an interrupted dispatch, `devbox-council status RUN` records the interruption and preserves the charged call.

The default pair gets six participant invocations across three rounds. For three participants use `--participants codex,claude,kimi --manual kimi --max-calls 9` with the user's authorization. For all nine, set `--participants all --max-calls 27` and pass the comma-separated IDs of **every** participant reported as manual to `--manual`. Each prompt requests at most 500 words. Provider retries, token usage and billing follow the individual CLI. Automatic calls retain up to 8 MiB each for stdout and stderr. If either stream exceeds its limit, the council stops the participant process group, keeps the captured diagnostics and blocks the run. Another cycle needs an explicit new budget.

Use focused excerpts for the brief, evidence, candidate and participant responses. Each input is limited to 64 KiB of UTF-8. Each participant’s complete packet, including instructions and JSON escaping, is limited to 256 KiB. If a file or combination exceeds its budget, the diagnostic identifies the input to shorten.

A missing or unreadable candidate file leaves the completed rounds intact. Correct the path and repeat the vote command. If a concurrent edit to `decision.md` interrupts candidate publication, move the edited report aside and retry with the same candidate text. The previous rounds and their call reservations carry forward. Every participant returns the exact candidate ID from that packet, which includes the run ID and the frozen candidate’s SHA-256. Votes already issued by older versions with only a generic candidate ID cannot authorize a new agreement. When all votes accept with no blockers, the coordinator reads the actual reasons and runs `devbox-council finalize RUN --verdict agreed --reason '…'` for unconditional agreement or chooses `needs_user_decision` for a qualified acceptance. A dissenting vote is retained. Project records, individual responses, source hashes, the final `decision.md`, and separate automatic call diagnostics live under `decisions/<id>/`. Review them before sharing or committing. The decision grants no implementation permission.

## Models and concurrency

The Codex mappings use Astra for coordination, design and review, and Sol for research, coding and refactoring. Coordination and research use medium reasoning, the remaining roles use high. Codex CLI 0.172.0 advertised both GPT-6.2 IDs and both efforts in this container's model catalog. If a target catalog exists, installation checks the selections against it. A fresh home has no account catalog until the CLI signs in. Project settings, provider access and managed policies can affect effective models. The installer configures no fallback provider or model. [Codex subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents) · [Codex configuration schema](https://developers.openai.com/codex/config-schema.json) · [Personal skills](https://learn.chatgpt.com/docs/build-skills)

Claude uses the documented `opus` alias for the coordinator, architect and reviewer and `sonnet` for the other roles. Both aliases answered a small request with the installed Claude Code 2.1.330 and this account. Alias resolution and access depend on the provider and account. [Claude models](https://code.claude.com/docs/en/model-config) · [Personal subagents](https://code.claude.com/docs/en/sub-agents) · [Personal skills](https://code.claude.com/docs/en/skills)

Copilot’s five roles inherit the model selected in the current session. To pin one role, choose an explicit session model and set the role’s `model` in the Copilot mapping. The generated profile requires that model at dispatch. In Auto mode, Copilot uses the session’s resolved model for subagents. The installer leaves the user's Copilot settings and hooks in place. The coordinator schedules at most five active workers. Copilot also supports a personal `subagents.maxConcurrency` setting on plans with usage-based billing. Users can set it to five or a lower limit. [GitHub Copilot CLI configuration](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference) · [Custom agent profiles](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference#custom-agents-reference)

The coordinator schedules up to three coders and at most five total subagents. Codex enforces `agents.max_concurrent_threads_per_session = 5` for open spawned threads, excluding the coordinator. The installer recognizes the existing legacy `max_threads` spelling. Claude's native `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS=5` setting caps ordinary Agent tool spawns in supported versions (2.1.217+). In Claude, ultracode is exempt, resumes and manual forks can exceed the cap, and workflow agents and team sessions have separate limits. In those cases the coordinator must enforce the ceiling by scheduling. Neither client grants file isolation merely because a worker exists. [Codex concurrency](https://learn.chatgpt.com/docs/agent-configuration/subagents) · [Claude concurrent subagent limit](https://code.claude.com/docs/en/sub-agents#concurrent-subagent-limit)

## RTK inside Docker

The image installs the official Linux RTK **OSS 1.2.1** Debian package selected by the container's `dpkg --print-architecture` (`arm64` or `amd64`). The install script checks the pinned SHA-256 from the release and the package architecture. Verification trusts the release publisher and its published digests. The binary lives at `/usr/bin/rtk`. The package supplies terminal filters and native hooks. Setup installs no API proxy, paid service or telemetry opt-in. [Pinned release and checksums](https://github.com/rtk-ai/rtk/releases/tag/v1.2.1)

The installer registers `/usr/bin/rtk hook codex` in Codex `hooks.json` and `/usr/bin/rtk hook claude` in Claude `settings.json` for Bash `PreToolUse`. Reinstalling updates an unchanged toolkit-owned hook in place. The installer reuses a user's existing synchronous RTK hook covering every Bash command, including an inline Codex registration. It reports conflicts for partial or asynchronous registrations. In a fresh Codex session, open `/hooks`, inspect `/usr/bin/rtk hook codex` and trust the updated definition to activate it. [Codex hook trust](https://developers.openai.com/codex/hooks/) · [Claude hook commands](https://code.claude.com/docs/en/hooks#exec-form-and-shell-form)

RTK rewrites supported commands. For an unfiltered diagnostic, use `rtk proxy <command> ...` and check its exit status. `rtk gain` reads local history. The default Linux database at `~/.local/share/rtk/history.db` survives with the Compose home volume. Without home persistence, mount that user's RTK data directory if statistics should survive recreation. [RTK Codex hook](https://github.com/rtk-ai/rtk/blob/v1.2.1/hooks/codex/README.md) · [Supported agents](https://www.rtk-ai.app/docs/getting-started/supported-agents/) · [RTK telemetry](https://www.rtk-ai.app/docs/resources/telemetry/)

Run installer regression tests inside Ubuntu with `/usr/bin/python3 -B -m unittest discover -v -s agent-toolkit/tests`. They create temporary homes, including paths with spaces.
