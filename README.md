# AI Devbox Starter

An unrestricted Docker development workspace with current AI agent CLIs and
full-stack toolchains. It supports both `amd64` and `arm64`.

Run `devbox-toolkit roles` in the container to see the five global role profiles
for all nine CLIs below. To view one client, use `devbox-toolkit roles --cli kimi`,
for example. Codex, Claude Code and GitHub Copilot CLI also accept
`!devbox-toolkit roles` in chat. In Copilot, `/agent` lets you select a role.
[.NET hava tahmini API’sinin tasarımını Codex ve Claude’a sor](examples/copilot-council/README.md) · [Görev dağıtma ve doğrulama örneği](examples/workflow/README.md)

## Included tools

The [global agent toolkit](agent-toolkit/README.md) installs five shared roles
and personal coordinator instructions for the nine agent CLIs. An implementation
request directs the main session to delegate to its coder and use a separate
reviewer, even for a single file. A decision-only request ends with the council result.
The image includes the RTK OSS command filter and `devbox-council` for joint
decisions among the nine agent CLIs. After startup, run
`docker compose exec ai-devbox devbox-toolkit install --cli all` to configure
the current container user's persistent home, then open a fresh CLI session.

Run `devbox-council list` in the project where you want to hold the discussion
to see which participants can answer automatically with their current
profile. Copilot can coordinate a Codex–Claude discussion even when its own
voting mode is manual. Each participant's proposal, cross-review and vote are
quoted under their name in the final report.

### AI agents

- OpenAI Codex CLI (`codex`)
- Claude Code (`claude`)
- Cursor Agent (`agent` or `cursor-agent`)
- GitHub Copilot CLI (`copilot`)
- Gemini CLI (`gemini`)
- [Qwen Code](https://github.com/QwenLM/qwen-code) (`qwen`)
- [Kimi Code CLI](https://moonshotai.github.io/kimi-code/en/guides/getting-started) (`kimi`)
- OpenCode (`opencode`)
- Kilo Code (`kilo`)

### Resume your last interactive session

Open a terminal with `docker exec -it ai-devbox bash`, `docker exec -it ai-devbox zsh`
or `make shell`. Each interactive Bash and Zsh session shows a table of the
installed agents with their CLI names and resume shortcuts. Run `devbox-agents`
to show it again. The table checks for executables without launching the agents.
The interactive `bash` launcher reads your `~/.bashrc` before showing the table,
so CLI paths and prompt hooks configured there take effect. When invoking
`/bin/bash` directly, the table uses the PATH available in the system startup file.

| Shortcut | Command |
| --- | --- |
| `cdxyl` | `codex resume --dangerously-bypass-approvals-and-sandbox --last` |
| `ccyl` | `IS_SANDBOX=1 claude --continue --dangerously-skip-permissions` |
| `curyl` | `cursor-agent --continue --force` (also available as `agent`) |
| `copilotyl` | `copilot --continue --allow-all` |
| `gemyl` | `gemini --resume latest --approval-mode yolo` |
| `qwenyl` | `qwen --continue --approval-mode yolo` |
| `kimiyl` | `kimi --continue --auto` |
| `ocyl` | `opencode --continue --auto` |
| `kiloyl` | `kilo --continue --auto` |

Run the shortcut from the project directory. Each forwards additional arguments
and uses the CLI's own last-session selection. Copilot can select a session from
another directory if the current one has none. The shortcuts prefer the
image-provided executable under `/usr/local/bin`, then search your `PATH`.

Codex disables sandboxing and approval prompts. Claude skips permission checks.
`ccyl` sets `IS_SANDBOX=1` for the Claude process so it can run as the container's
default root user. Docker still grants the devbox host access through the mounted
socket. Use `claude --continue` for normal permission checks.
Cursor, Copilot, OpenCode and Kilo honor explicit denials. Kimi's `--auto`
still waits for plan approval in Plan mode. Council participants use separate
fresh sessions with their own tool restrictions.
[Codex CLI](https://developers.openai.com/codex/cli/reference/) · [Claude CLI](https://code.claude.com/docs/en/cli-reference) · [Copilot CLI](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference) · [Kimi CLI](https://moonshotai.github.io/kimi-code/en/reference/kimi-command)

### Development stack

- Latest Node.js LTS and npm, plus pnpm and Yarn via Corepack. `pn` runs
  `pnpm` and `pnx` runs `pnpx` with the project's selected pnpm version.
- Latest stable CPython managed by `uv`, matching `pip` and `pip3`, plus Ubuntu's system Python and pipx
- Latest stable Rust, Cargo, rustfmt, and Clippy through rustup
- Stable Git from the Git Core PPA, Git LFS, GitHub CLI (`gh`), and Azure CLI (`az`) with the Azure DevOps extension installed system-wide.
  Run `az devops --help` in the container. `make versions` reports the active extension version.
  If your home volume already has a personal copy, Azure CLI uses it first. Check its path with `az extension show --name azure-devops --query path -o tsv`. [Azure DevOps CLI](https://learn.microsoft.com/en-us/azure/devops/cli/)
- Docker CLI, Buildx, Compose, and the current stable .NET SDK. Projects
  targeting .NET 10 can use its latest SDK or the latest 10.0.1xx patch.
- LTTng tools and Babeltrace 2 for [native .NET 10 tracing](#native-net-10-tracing)
- Playwright, full Chromium, and Chromium Headless Shell
- Common utilities including ripgrep, fd, jq, tmux, zsh, shellcheck, CMake,
  Ninja, compilers, SSH, and network diagnostics

## Quick start

Use Docker Compose 2.30 or later. Start the service directly from a new checkout.

```bash
docker compose up --wait
docker compose exec ai-devbox bash
```

The same command starts [Devbox Studio](studio/README.md) at
`http://localhost:8080`. Studio provides an invitation-only browser workspace
for project workflows, team approvals, and run evidence. Bootstrap its first
administrator with `docker compose exec studio dotnet Studio.Server.dll bootstrap admin`.
For a terminal-only session, use `docker compose up --wait ai-devbox`.

`docker compose up` uses the Compose project name as the container hostname by
default. If the project name contains underscores or exceeds 63 characters,
set a DNS-compatible hostname in the project's `.env`, for example
`DEVBOX_HOSTNAME=devbox-a`. An exported `DEVBOX_HOSTNAME` takes precedence.

For a checkout with an existing `.devbox/identity.yaml`, run `make init` once
before recreating the container. If `.env` has no `DEVBOX_HOSTNAME` entry,
`make init` saves the legacy hostname there without restarting the container.

`--wait` returns when the devbox has prepared its home for exec sessions.
By default, each `docker compose up` builds from the current Ubuntu 24.04 base
without cached layers and resolves package versions again, even while the service
is running. This requires internet access and can take several minutes per run.
When the image changes, Compose recreates the container. Keep your work in
`/workspace` and your settings in the persistent home volume.

```bash
make init        # migrate a legacy hostname, if present
make up          # migrate if needed, build and start
make shell       # open a shell
make versions    # print installed versions
make update      # clean, no-cache rebuild of everything
```

### Build proxy

The build fetches Ubuntu packages over HTTPS and verifies repository signatures.
If APT reports `401` or `407` from a proxy, check that Docker's build proxy has
access to `archive.ubuntu.com` and `security.ubuntu.com` on amd64 or
`ports.ubuntu.com` on arm64. An authenticated proxy needs credentials configured
locally for Docker. If your proxy inspects HTTPS, use a build environment that
trusts your organization's CA. See
[Docker CLI proxy configuration](https://docs.docker.com/engine/cli/proxy/),
[Docker Desktop proxy settings](https://docs.docker.com/desktop/settings-and-maintenance/settings/#proxies),
and [Docker's CA certificate guide](https://docs.docker.com/engine/network/ca-certs/).

## Update policy

Latest stable releases are intentionally used rather than pins:

- The image build installs releases from the configured stable channels.
  Node follows the newest LTS major, Git follows the Git Core PPA, and .NET
  follows Microsoft's stable SDK release index. Ubuntu packages follow the
  versions available for Ubuntu 24.04.
- Installation and build checks finish before Compose starts the privileged
  service. Startup prepares the local Rust settings and Corepack cache, then
  launches the requested command. Existing `AUTO_UPDATE_AGENT_CLIS` and
  `AUTO_UPDATE_SYSTEM_TOOLS` settings can be removed.
- The image includes Yarn and pnpm for offline use. Startup seeds Corepack's
  `node/corepack` directory under `XDG_CACHE_HOME` when set. The next choice
  is `LOCALAPPDATA`, followed by the user's `.cache` directory.
  Yarn and pnpm each follow the image default until you choose a different
  default for that manager. When a project selects a different `packageManager`
  version, Corepack downloads it there on first use. An explicit `COREPACK_HOME`
  selects your own cache. If the default user cache contains a damaged
  `lastKnownGood.json`, startup saves the original bytes beside it, reports the
  backup path, and restores the image selections. After seeding, the devbox checks
  that the selected Yarn, pnpm and pnpx launchers are available offline. It also
  checks read-only caches and verifies that a selected native pnpm executable
  matches the container’s architecture. In a writable `COREPACK_HOME`, an installed
  Yarn selection must include its launcher and, for Yarn Classic, its CLI bundle.
  With networking enabled, first use requires writable download and installation
  directories and an integrity policy that permits the download. For example,
  with `COREPACK_ON_UNVERIFIED_DOWNLOAD=strict-error`, an uncached selection
  needs a pinned integrity hash. A cached release with no `bin` override uses
  Corepack’s launcher mapping for its release line. If the registry will
  choose the version, startup also checks the
  cached releases it could select. A native pnpm wrapper awaiting its binary
  needs a working downloader.
  With `COREPACK_ENABLE_NETWORK=0`, readiness checks the versions selected by
  `lastKnownGood.json`, including any missing selections supplied by Corepack’s
  built-in defaults when `COREPACK_DEFAULT_TO_LATEST=0`. Yarn, pnpm, pnpx and
  any native pnpm binary they require must already be installed. Use absolute
  cache paths for detached sessions so every process can resolve the launchers.
  An incomplete offline cache makes the startup command use the bundled copy. Detached readiness then
  remains pending because a separate `docker exec` inherits the container’s
  original cache settings. Point `COREPACK_HOME` at `/opt/corepack` for offline
  use with the image defaults, or provide a complete user cache. With Corepack's
  custom URL opt-in enabled, a cached URL selection can also be used offline
  when its required launchers are present.
- `./scripts/rebuild.sh` performs a fully fresh `--pull --no-cache` rebuild.

To reuse image layers between builds, set this in the project's `.env` file.

```dotenv
DEVBOX_FRESH_BUILD=false
```

Compose tags the image with its project name. Once this checkout has built its
image, run `docker compose up --wait --no-build --pull never` to start it offline.
Use the same project name for both commands. Checkouts with the same project
name can share the default hostname. Use distinct project names, such as
`devbox-a` and `devbox-b`, to keep their images and home volumes separate.
Both use the container name `ai-devbox` and host ports 3000, 3001 and 5173 (bound to `127.0.0.1`).
To switch, run `docker compose -p devbox-a down` in the first checkout before
running `docker compose -p devbox-b up --wait` in the second. The first
project's named home volume survives `down`.

For an explicit refresh of only the agents in a running container, use
`docker compose exec ai-devbox update-agent-clis`. This runs installers with
the service's permissions and applies to the current container. Use `make update`
to bake updates into the image.

### Python CLI tools

Inside the devbox, use `--managed-python` when installing a tool so uv keeps
both the tool and its interpreter in the persistent home volume. This example
installs Pygments.

```bash
uv tool install --managed-python pygments
```

If a tool stops launching after a rebuild changes the image's Python minor
version, rerun its original install command with `--force --managed-python`.
Keep the original package name, version constraint and any `--with` options.
This example restores a pinned version of pyfiglet.

```bash
uv tool install --force --managed-python 'pyfiglet==1.0.4'
```

### Rust toolchains

The initial `devbox-stable` toolchain uses the stable compiler, rustfmt and
Clippy bundled in each image. Projects declaring `channel = "stable"` can use
those components offline. The first startup with a writable Rust home initializes
a private `stable` installation from the image if that host toolchain is missing. On
filesystems without copy-on-write cloning, this takes the space of one toolchain.
Later starts preserve its components and targets. Use `rustup update stable`
to update this installation. Rustup keeps user-installed toolchains, the default
selection and directory overrides in the persistent `~/.rustup`.
When using `docker run --user`, set `HOME` or `RUSTUP_HOME` to a writable
directory to initialize Rust for that user.
With a writable `HOME`, commands installed by `cargo install` and
`uv tool install` are available on the devbox shell's `PATH`.
An additional shell opened with plain `docker exec` inherits the image's
static `PATH`. In that shell, run
`export PATH="$PATH:$HOME/.local/bin:$HOME/.cargo/bin"` for user-installed commands.
To manage your own stable components or targets, run `rustup default stable`.
When moving from an older devbox with settings under `/usr/local/rustup`,
use `rustup override list` in the old container to record any directory
overrides you want to reapply after the first rebuild.

## Native .NET 10 tracing

Inside either launch configuration, create the userspace channel before
enabling events. Two 16 KiB sub-buffers per CPU use 2 MiB of channel data
buffers on a 64-CPU host, leaving room in Docker's default 64 MiB `/dev/shm`.
The following session records completed garbage collections. Replace
`./MyApp.dll` with your .NET 10 application and run a workload that triggers
a garbage collection. On arm64, enabling the .NET 10 provider's
`ExceptionThrown_V1` event can terminate the traced process.

```bash
lttng create devbox-clr
lttng enable-channel --userspace clr --subbuf-size=16K --num-subbuf=2
lttng enable-event --userspace --channel=clr 'DotNETRuntime:GCEnd_V1'
lttng start
DOTNET_EnableEventLog=1 dotnet ./MyApp.dll
lttng stop
lttng view
lttng destroy
```

## Authentication

To pass credentials into the devbox, create the optional
`.devbox/credentials.env` file with private permissions from the repository root.

```bash
(
  umask 077
  mkdir -p .devbox || exit
  if [[ ! -e .devbox/credentials.env && ! -L .devbox/credentials.env ]]; then
    set -o noclobber
    : > .devbox/credentials.env
  fi
)
```

Add unquoted, literal `KEY=value` lines. See `.env.example` for supported key
names. If upgrading, move the keys you want to forward from your old `.env`
into this file. Omit unused names entirely so agents such as Gemini can read
their saved logins. Use `KIMI_API_KEY` for Kimi and `QWENCLOUD_API_KEY` for
a Qwen provider configured to read it.

Run the command for your agent inside the devbox. For Codex, open the URL
printed by the CLI in your host browser and enter the one-time code.

```bash
codex login --device-auth
claude
agent login
gh auth login
az login
gemini
qwen
kimi
```

`/root` uses the project's persistent `ai_devbox_home` volume, so logins and
CLI settings survive image rebuilds. Gemini's file-backed keychain uses the
hostname. When moving or restoring a Gemini installation, reuse the original
home volume or its backup and keep the original hostname. Run
`docker inspect --format '{{.Config.Hostname}}' ai-devbox` to find it while
the container exists. Set `DEVBOX_HOSTNAME` in `.env` to that value if the
project name changes. If a hostname change prevents Gemini from reading saved
credentials, move `~/.gemini/gemini-credentials.json` to a backup and save the
key again.
Additional Python interpreters and tools installed with
uv use `/root/.local/share/uv`, with launchers in `/root/.local/bin`. Cargo
uses `/root/.cargo` for credentials, user configuration, and user-installed
binaries. The Cursor executable lives under `/opt/cursor` so that volume
cannot mask it.

## Workspace and ports

- `./workspace` is mounted at `/workspace`.
- Ports `3000`, `3001`, and `5173` are published on the host loopback (`127.0.0.1`) only.
- The Docker socket is mounted, allowing nested Docker CLI workflows against
  the host daemon.

## Security note

The container runs as privileged, disables the default AppArmor and seccomp
profiles, and mounts `/var/run/docker.sock`. This provides effectively
unrestricted host-level access. Only run trusted projects and tools. Remove
`privileged`, `security_opt`, and the Docker socket mount when unnecessary.
