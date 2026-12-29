# syntax=docker/dockerfile:1
FROM alpine:3.24 AS bootstrap-certs

FROM ubuntu:24.04 AS ubuntu-apt-base
# Use the official Alpine CA bundle until Ubuntu's ca-certificates is installed.
COPY --from=bootstrap-certs /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
RUN sed -i '/^URIs:/s#http://#https://#g' /etc/apt/sources.list.d/ubuntu.sources \
    && echo 'APT::Update::Error-Mode "any";' > /etc/apt/apt.conf.d/99-devbox-update

# Microsoft's portable CoreCLR uses the LTTng-UST 2.12 ABI. Build its two
# runtime libraries against Noble, alongside Noble's packaged tracing tools.
FROM ubuntu-apt-base AS lttng-ust-compat
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential bzip2 ca-certificates curl libnuma-dev liburcu-dev
WORKDIR /tmp
RUN set -eu; \
    curl -fsSLO https://lttng.org/files/lttng-ust/lttng-ust-2.12.10.tar.bz2; \
    echo 'aa802851c6d08c653ac1dd7da8f552baaa5d87e9b03c2d6a8b7a04322e53dc47  lttng-ust-2.12.10.tar.bz2' | sha256sum -c -; \
    tar -xjf lttng-ust-2.12.10.tar.bz2; \
    cd lttng-ust-2.12.10; \
    ./configure --disable-examples --disable-man-pages; \
    make -j"$(nproc)"; \
    make install-strip DESTDIR=/tmp/install; \
    mkdir /compat; \
    cp -L /tmp/install/usr/local/lib/liblttng-ust.so.0 \
          /tmp/install/usr/local/lib/liblttng-ust-tracepoint.so.0 /compat/

FROM ubuntu-apt-base AS devbox-base

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Europe/Istanbul \
    DOTNET_ROOT=/opt/dotnet \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    PUPPETEER_SKIP_DOWNLOAD=true \
    PUPPETEER_EXECUTABLE_PATH=/usr/local/bin/chromium \
    RUSTUP_PERMIT_COPY_RENAME=1 \
    COREPACK_DEFAULT_TO_LATEST=0 \
    PKG_CONFIG_PATH=/opt/uv/default/lib/pkgconfig \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    AZURE_CORE_COLLECT_TELEMETRY=false \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    PATH=/opt/dotnet:/usr/local/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/root/.local/bin:/root/.cargo/bin:/root/.opencode/bin:/root/.dotnet/tools

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Add the official GitHub CLI and Microsoft Azure CLI repositories, then
# install the latest packages available for Ubuntu 24.04 on amd64 or arm64.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl gpg jq lsb-release; \
    mkdir -p /etc/apt/keyrings; \
    git_key=F911AB184317630C59970973E363C90F8F1B6217; \
    curl -fsSL "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0x${git_key}" \
        | gpg --dearmor -o /etc/apt/keyrings/git-core.gpg; \
    echo "deb [signed-by=/etc/apt/keyrings/git-core.gpg,${git_key}] https://ppa.launchpadcontent.net/git-core/ppa/ubuntu noble main" \
        > /etc/apt/sources.list.d/git-core.list; \
    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /etc/apt/keyrings/githubcli-archive-keyring.gpg; \
    chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list; \
    curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
        | gpg --dearmor -o /etc/apt/keyrings/microsoft.gpg; \
    chmod go+r /etc/apt/keyrings/microsoft.gpg; \
    azure_codename="$(. /etc/os-release && echo "${VERSION_CODENAME}")"; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/microsoft.gpg] https://packages.microsoft.com/repos/azure-cli/ ${azure_codename} main" \
        > /etc/apt/sources.list.d/azure-cli.list; \
    apt-get update; \
    apt-get upgrade -y; \
    apt-get install -y --no-install-recommends \
        apt-transport-https \
        azure-cli \
        babeltrace2 \
        bash-completion \
        build-essential \
        ca-certificates \
        cmake \
        curl \
        dnsutils \
        docker-buildx \
        docker-compose-v2 \
        docker.io \
        libicu74 \
        liblttng-ust1t64 \
        libssl3t64 \
        libgssapi-krb5-2 \
        fd-find \
        gh \
        git \
        git-lfs \
        gpg \
        iproute2 \
        jq \
        less \
        lsof \
        lttng-tools \
        make \
        nano \
        netcat-openbsd \
        ninja-build \
        openssh-client \
        pipx \
        pkg-config \
        procps \
        python3-dev \
        python3-pip \
        python3-venv \
        ripgrep \
        rsync \
        shellcheck \
        sudo \
        tini \
        tmux \
        unzip \
        vim \
        wget \
        xz-utils \
        zip \
        zsh; \
    ln -sf /usr/bin/fdfind /usr/local/bin/fd; \
    git lfs install --system; \
    git config --system init.defaultBranch main; \
    rm -rf /var/lib/apt/lists/*

COPY --from=lttng-ust-compat /compat/ /usr/local/lib/
RUN ldconfig

COPY scripts/update-node-lts.sh /usr/local/bin/update-node-lts
COPY --chmod=0755 scripts/update-dotnet.sh /usr/local/bin/update-dotnet
RUN chmod 0755 /usr/local/bin/update-node-lts && update-node-lts && update-dotnet

# Seed the default package managers outside the persistent home. Corepack also
# resolves the version declared by packageManager when running in a project.
RUN npm install --global npm@latest && npm install --global corepack@latest \
    && corepack enable pnpm yarn \
    && ln -s pnpm /usr/local/bin/pn \
    && ln -s pnpx /usr/local/bin/pnx \
    && export COREPACK_HOME=/opt/corepack \
    && corepack install --global pnpm@latest yarn@stable \
    && pnpm --version

COPY --chmod=0755 scripts/update-npm-agents.sh /usr/local/bin/update-npm-agents
RUN update-npm-agents \
    && npm install --global playwright@latest \
    && npm cache clean --force

# Cursor Agent stores release files under HOME. /opt is used so the persistent
# /root volume cannot hide the executable installed in the image.
COPY --chmod=0755 scripts/provision-cursor.sh /usr/local/libexec/devbox/provision-cursor
RUN set -eux; \
    cursor_installer="$(mktemp)"; \
    curl -fsSL https://cursor.com/install -o "${cursor_installer}"; \
    SHELL=/bin/bash /usr/local/libexec/devbox/provision-cursor bash "${cursor_installer}"; \
    rm -f "${cursor_installer}"; \
    ln -s /opt/cursor/.local/bin/agent /usr/local/bin/agent; \
    ln -s /opt/cursor/.local/bin/cursor-agent /usr/local/bin/cursor-agent

# rustup and uv are installed from their official installers. uv then installs
# the latest stable managed Python and exposes python/python3 in /usr/local/bin.
COPY --chmod=0755 scripts/update-python.sh /usr/local/bin/update-python
RUN set -eux; \
    rustup_installer="$(mktemp)"; \
    curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs -o "${rustup_installer}"; \
    export RUSTUP_HOME=/usr/local/rustup; \
    CARGO_HOME=/usr/local/cargo bash "${rustup_installer}" -y --no-modify-path --profile minimal --default-toolchain stable; \
    rm -f "${rustup_installer}"; \
    rustup component add --toolchain stable rustfmt clippy; \
    bundled_rust="$(rustc --print sysroot)"; \
    export RUSTUP_HOME=/usr/local/share/devbox/rustup-seed; \
    rustup set auto-self-update disable; \
    rustup set profile minimal; \
    rustup toolchain link devbox-stable "$bundled_rust"; \
    ln -s "$bundled_rust" "$RUSTUP_HOME/toolchains/${bundled_rust##*/}"; \
    mkdir -p /etc/rustup; \
    echo 'default_toolchain = "devbox-stable"' > /etc/rustup/settings.toml; \
    unset RUSTUP_HOME; \
    uv_installer="$(mktemp)"; \
    curl -LsSf https://astral.sh/uv/install.sh -o "${uv_installer}"; \
    env UV_UNMANAGED_INSTALL=/usr/local/bin sh "${uv_installer}"; \
    rm -f "${uv_installer}"; \
    update-python; \
    printf '%s\n' '#!/bin/sh' 'exec python -m pip "$@"' > /usr/local/bin/pip; \
    chmod 0755 /usr/local/bin/pip; \
    ln -s pip /usr/local/bin/pip3

# Ubuntu's chromium package is a Snap transition package and has no usable
# browser binary in a container. Playwright supplies full Chromium and its
# headless shell outside /root for both amd64 and arm64.
RUN playwright install --with-deps chromium \
    && chromium_path="$(node -p 'require(process.argv[1]).chromium.executablePath()' "$(npm root --global)/playwright")" \
    && test -x "${chromium_path}" \
    && ln -s "${chromium_path}" /usr/local/bin/chromium \
    && chmod -R a+rX "${PLAYWRIGHT_BROWSERS_PATH}" \
    && chromium --version \
    && rm -rf /var/lib/apt/lists/*

# Keep Azure DevOps available when a persistent home is mounted over /root.
RUN --mount=type=tmpfs,target=/root \
    az extension add --name azure-devops --system --allow-preview false --yes

COPY --chmod=0755 scripts/devbox-entrypoint.sh /usr/local/bin/devbox-entrypoint
COPY --chmod=0644 scripts/merge-corepack-defaults.py scripts/check-pnpm-downloader.mjs /usr/local/lib/devbox/
RUN --network=none /usr/bin/python3 -I /usr/local/lib/devbox/merge-corepack-defaults.py --record-builtins \
    > /usr/local/lib/devbox/corepack-builtin-defaults.json
COPY scripts/update-agent-clis.sh /usr/local/bin/update-agent-clis
COPY scripts/devbox-versions.sh /usr/local/bin/devbox-versions
RUN chmod 0755 \
        /usr/local/lib/devbox \
        /usr/local/bin/update-agent-clis \
        /usr/local/bin/devbox-versions \
    && test ! -d /root/.rustup/toolchains \
    && test -z "$(find /opt/cursor \( ! -uid 0 -o ! -gid 0 -o \( ! -type l -perm /022 \) \) -print -quit)"

# Fail the image build if a promised tool or Playwright's default headless
# launch path is not callable. Exercise a restored Rust link and a numeric UID
# with no writable home. Discard per-user state created by the probes.
RUN --mount=type=tmpfs,target=/root \
    mkdir -p "$HOME/.rustup/toolchains" \
    && ln -s /missing/previous-sysroot "$HOME/.rustup/toolchains/devbox-stable" \
    && devbox-entrypoint true \
    && setpriv --reuid=65532 --regid=65532 --clear-groups \
        env HOME=/nonexistent devbox-entrypoint node --version \
    && node -e 'if (!process.release.lts) process.exit(1)' \
    && npm --version \
    && git --version \
    && git lfs version \
    && gh --version \
    && az version \
    && AZURE_EXTENSION_USE_DYNAMIC_INSTALL=no az devops project list --help >/dev/null \
    && python --version \
    && python3 --version \
    && pip_version="$(pip --version)" \
    && module_version="$(python -m pip --version)" \
    && test -n "${pip_version}" && test "${pip_version}" = "${module_version}" \
    && ext_suffix="$(python3-config --extension-suffix)" \
    && test "${ext_suffix}" = "$(python3 -c 'import sysconfig; print(sysconfig.get_config_var("EXT_SUFFIX"))')" \
    && uv --version \
    && pipx --version \
    && rustc --version \
    && cargo --version \
    && rustup --version \
    && babeltrace2 --version \
    && dotnet --version \
    && docker --version \
    && docker buildx version \
    && docker compose version \
    && codex --version \
    && claude --version \
    && agent --version \
    && cursor-agent --version \
    && copilot --version \
    && gemini --version \
    && qwen --version \
    && kimi --version \
    && opencode --version \
    && kilo --version \
    && pnpm --version \
    && pn --version \
    && pnx --help >/dev/null \
    && yarn --version \
    && playwright --version \
    && chromium --version \
    && playwright screenshot --browser=chromium \
        'data:text/html,<title>playwright-smoke</title><h1>ready</h1>' \
        /tmp/playwright-smoke.png \
    && test -s /tmp/playwright-smoke.png \
    && rm -f /tmp/playwright-smoke.png

# Check project SDK selection, offline tool defaults, uv paths, and native Python embedding.
RUN --network=none --mount=type=tmpfs,target=/tmp --mount=type=tmpfs,target=/root --mount=type=tmpfs,target=/run/devbox <<'BASH'
set -eu
cd /tmp
printf '%s\n' '{"sdk":{"version":"10.0.100"}}' > global.json
sdk=$(dotnet --version)
[[ "$sdk" =~ ^10\.0\.1[0-9]{2}$ ]]
for provider in "$DOTNET_ROOT"/shared/Microsoft.NETCore.App/10.*/libcoreclrtraceptprovider.so; do
    python3 -c 'import ctypes, sys; ctypes.CDLL(sys.argv[1])' "$provider"
done

install -d -o 65532 -g 65532 /tmp/devbox-user /run/devbox
setpriv --reuid=65532 --regid=65532 --clear-groups env HOME=/tmp/devbox-user bash -ec '
    cache="$HOME/.cache/node/corepack"
    mkdir -p "$cache"
    jq "{pnpm}" /opt/corepack/lastKnownGood.json > "$cache/lastKnownGood.json"
'
printf '%s\n' '[toolchain]' 'channel = "stable"' > rust-toolchain.toml
setpriv --reuid=65532 --regid=65532 --clear-groups \
    env HOME=/tmp/devbox-user COREPACK_ENABLE_NETWORK=0 devbox-entrypoint bash -ec '
    pnpm --version
    test "$(yarn --version)" = "$(jq -r .yarn /opt/corepack/lastKnownGood.json)"
    cargo --version
    test "$(rustc --version)" = "$(rustc +devbox-stable --version)"
    test -w "$HOME/.cache/node/corepack/v1"
    test -d /run/devbox/ready
    [[ ":$PATH:" == *":$HOME/.cargo/bin:"* && ":$PATH:" == *":$HOME/.local/bin:"* ]]
'

# Hydration can succeed while a restored cache selects an absent custom pnpm.
rmdir /run/devbox/ready
setpriv --reuid=65532 --regid=65532 --clear-groups \
    env HOME=/tmp/devbox-user COREPACK_ENABLE_NETWORK=0 bash -e <<'RESTORED'
cache="$HOME/.cache/node/corepack"
jq -n '{pnpm: "0.0.0-devbox-absent"}' > "$cache/lastKnownGood.json"
devbox-entrypoint sh -ec 'test "$COREPACK_HOME" = /opt/corepack && pnpm --version'
test ! -e /run/devbox/ready
test "$(jq -r .pnpm "$cache/lastKnownGood.json")" = 0.0.0-devbox-absent
test "$(yarn --version)" = "$(jq -r .yarn /opt/corepack/lastKnownGood.json)"
if pnpm --version >/dev/null 2>&1; then exit 1; fi
RESTORED

# A separate process must find the cache seeded at Corepack's LOCALAPPDATA path.
setpriv --reuid=65532 --regid=65532 --clear-groups \
    env HOME=/tmp/devbox-user LOCALAPPDATA='/tmp/devbox-user/Local App Data' COREPACK_ENABLE_NETWORK=0 bash -ec '
    home_cache="$HOME/.cache/node/corepack"
    cache="$LOCALAPPDATA/node/corepack"
    mkdir -p "$LOCALAPPDATA/node"
    mv -T -- "$home_cache" "$cache"
    printf "{" > "$cache/lastKnownGood.json"
    devbox-entrypoint true
    test -d /run/devbox/ready
    test "$(cat "$cache"/lastKnownGood.json.corrupt-*)" = "{"
    pnpm --version
    yarn --version
    test ! -e "$home_cache"
    mv -T -- "$cache" "$home_cache"
    rmdir /run/devbox/ready
'

# An explicit writable cache containing only selections cannot run them offline.
setpriv --reuid=65532 --regid=65532 --clear-groups \
    env HOME=/tmp/devbox-user COREPACK_HOME=/tmp/devbox-user/override COREPACK_ENABLE_NETWORK=0 bash -e <<'OFFLINE_OVERRIDE'
mkdir "$COREPACK_HOME"
cp /opt/corepack/lastKnownGood.json "$COREPACK_HOME/"
devbox-entrypoint sh -ec 'test "$COREPACK_HOME" = /opt/corepack && pnpm --version'
test ! -e /run/devbox/ready
if pnpm --version >/dev/null 2>&1; then exit 1; fi
OFFLINE_OVERRIDE

# A readable settings file without the selected packages only works for the
# launched process via the bundled fallback. Direct exec cannot inherit it.
cache=/tmp/readonly/node/corepack
install -d "$cache"
cp /opt/corepack/lastKnownGood.json "$cache/"
offline_user() {
    setpriv --reuid=65532 --regid=65532 --clear-groups \
        env HOME=/tmp/devbox-user XDG_CACHE_HOME=/tmp/readonly COREPACK_ENABLE_NETWORK=0 "$@"
}
check_readonly_fallback() {
    offline_user devbox-entrypoint bash -ec '
        test "$COREPACK_HOME" = /opt/corepack
        test ! -e /run/devbox/ready
        yarn --version
        pnpm --version
        pnx --help >/dev/null
    '
}
check_readonly_fallback

# A writable cache root can contain a v1 directory owned by another UID.
install -d "$cache/v1"
chown 65532:65532 "$cache"
check_readonly_fallback
rmdir "$cache/v1"
mv /tmp/devbox-user/.cache/node/corepack/v1 "$cache/v1"
chown root:root "$cache/v1"
touch -d @1 "$cache/v1"  # rsync cannot set the directory time, even when all launchers work.
offline_user devbox-entrypoint bash -ec 'test -z "${COREPACK_HOME+x}" && test -d /run/devbox/ready'
offline_user pnpx --help >/dev/null
rmdir /run/devbox/ready

chown root:root "$cache"
pnpm_version=$(jq -r .pnpm /opt/corepack/lastKnownGood.json)
cached_pnpm="$cache/v1/pnpm/${pnpm_version%%+*}"
pnpx_launcher="$cached_pnpm/$(jq -r .bin.pnpx "$cached_pnpm/.corepack")"
mv "$pnpx_launcher" /tmp/withheld-pnpx
check_readonly_fallback
mv /tmp/withheld-pnpx "$pnpx_launcher"
bundled_pnpm=/opt/corepack/v1/pnpm/${pnpm_version%%+*}
if [ -f "$bundled_pnpm/native-binary.mjs" ]; then
    for required in native-binary.mjs package.json pnpm-native; do
        mv "$cached_pnpm/$required" /tmp/withheld-pnpm-file
        check_readonly_fallback
        mv /tmp/withheld-pnpm-file "$cached_pnpm/$required"
    done
fi

[[ "$(uv python dir)" == "$HOME/"* ]]
[[ "$(uv tool dir)" == "$HOME/"* ]]
tool_bin=$(uv tool dir --bin)
[[ "$tool_bin" == "$HOME/"* && ":$PATH:" == *":$tool_bin:"* ]]

python_minor=$(python3 -c 'import sysconfig; print(sysconfig.get_python_version())')
test "$(pkg-config --modversion python3)" = "$python_minor"
cat > embed.c <<'C'
#include <Python.h>
int main(void) {
    Py_Initialize();
    return Py_FinalizeEx() < 0;
}
C
cc $(pkg-config --cflags python3) embed.c -o embed $(python3-config --embed --ldflags)
./embed
BASH

# Install the Linux OSS filter in the image. Per-user configuration is an
# explicit installation into the mounted home, never a network startup step.
COPY --chmod=0755 scripts/install-rtk.sh /usr/local/libexec/devbox/install-rtk
RUN apt-get update && apt-get install -y --no-install-recommends python3-tomlkit python3-yaml \
    && rm -rf /var/lib/apt/lists/* && /usr/local/libexec/devbox/install-rtk
COPY agent-toolkit/ /usr/local/share/devbox-agent-toolkit/
COPY --chmod=0755 scripts/devbox-agents.py /usr/local/bin/devbox-agents
COPY --chmod=0755 scripts/devbox-bash.sh /usr/local/bin/bash
COPY --chmod=0644 scripts/devbox-bashrc.sh /usr/local/libexec/devbox/bashrc
COPY --chmod=0644 scripts/devbox-agent-banner.sh /usr/local/libexec/devbox/agent-banner.sh
# Preserve the checkout layout for tests that locate the root Makefile.
RUN --mount=type=bind,source=scripts,target=/tmp/devbox-build-tests/scripts,readonly \
    --mount=type=bind,source=Makefile,target=/tmp/devbox-build-tests/Makefile,readonly \
    set -eu; \
    shortcuts=$(devbox-agents --list-shortcuts); \
    for shortcut in $shortcuts; do ln -s devbox-agents "/usr/local/bin/$shortcut"; done; \
    for rc in /etc/bash.bashrc /etc/zsh/zshrc; do \
        printf '\n. /usr/local/libexec/devbox/agent-banner.sh\n' >> "$rc"; \
    done; \
    /usr/bin/python3 -B -m unittest discover -s /tmp/devbox-build-tests/scripts/tests
RUN chmod -R a+rX /usr/local/share/devbox-agent-toolkit \
    && chmod 0755 /usr/local/share/devbox-agent-toolkit/{install,council_cli,workflow_cli}.py \
    && ln -s /usr/local/share/devbox-agent-toolkit/install.py /usr/local/bin/devbox-toolkit \
    && ln -s /usr/local/share/devbox-agent-toolkit/council_cli.py /usr/local/bin/devbox-council \
    && ln -s /usr/local/share/devbox-agent-toolkit/workflow_cli.py /usr/local/bin/devbox-workflow \
    && devbox-council guide >/dev/null \
    && devbox-workflow guide >/dev/null \
    && /usr/bin/python3 -B -m unittest discover -s /usr/local/share/devbox-agent-toolkit/tests

WORKDIR /workspace

EXPOSE 3000 3001 5173

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/devbox-entrypoint"]
CMD ["/usr/local/bin/bash"]

FROM devbox-base AS studio-job
USER root
WORKDIR /opt/studio
# .NET P/Invoke for "sqlite3" needs the unversioned name for Ubuntu's runtime library.
RUN sqlite_soname="$(dpkg-query -L "libsqlite3-0:$(dpkg --print-architecture)" | grep '/libsqlite3\.so\.0$')" \
    && test -f "$sqlite_soname" \
    && if [ ! -e "${sqlite_soname%.0}" ]; then ln -s libsqlite3.so.0 "${sqlite_soname%.0}"; fi

COPY studio/runner/common.py studio/runner/contracts.py studio/runner/project_context.py studio/runner/connectors.py studio/runner/job.py studio/runner/mcp.py studio/runner/native.py studio/runner/agent_job.py studio/runner/agent_cli.py studio/runner/agent_trace.py studio/runner/egress.py studio/runner/verification_cli.py studio/runner/plans.py studio/runner/repository.py studio/runner/roles.py studio/runner/account_login.py studio/runner/verification.py studio/runner/merge_delivery.py studio/runner/packages.py studio/runner/services.py ./
COPY studio/runner/staging.py studio/runner/staging-browser.cjs ./
COPY --chmod=0555 studio/runner/askpass ./askpass
RUN groupadd -g 10001 studio && useradd -u 10001 -g 10001 -d /tmp/home -M studio \
    && install -d -m 0750 -o 10001 -g 10001 /state /packages /run/studio-account \
    && install -m 0444 -o 10001 -g 10001 /dev/null /state/.studio-volume \
    && install -m 0444 -o 10001 -g 10001 /dev/null /packages/.studio-volume \
    && install -m 0444 -o 10001 -g 10001 /dev/null /run/studio-account/.studio-volume

ENV HOME=/tmp/home
USER 10001:10001
ENTRYPOINT ["/usr/bin/python3", "-IB", "/opt/studio/job.py"]
CMD []

# End-to-end target only: the studio-job image with scripted stand-ins for the model CLIs (never published).
FROM studio-job AS studio-job-fake
USER root
RUN rm -f /usr/local/bin/codex /usr/local/bin/claude
COPY --chmod=0755 studio/e2e/fake_agent.py /usr/local/bin/codex
COPY --chmod=0755 studio/e2e/fake_agent.py /usr/local/bin/claude
USER 10001:10001

FROM devbox-base AS ai-devbox
