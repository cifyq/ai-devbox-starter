#!/usr/bin/env bash
set -Eeuo pipefail

cd /
# A slow or unstable network can drop a large download; let npm retry it.
export NPM_CONFIG_FETCH_RETRIES="${NPM_CONFIG_FETCH_RETRIES:-5}"
export NPM_CONFIG_FETCH_RETRY_MINTIMEOUT="${NPM_CONFIG_FETCH_RETRY_MINTIMEOUT:-20000}"
export NPM_CONFIG_FETCH_RETRY_MAXTIMEOUT="${NPM_CONFIG_FETCH_RETRY_MAXTIMEOUT:-120000}"
export NPM_CONFIG_FETCH_TIMEOUT="${NPM_CONFIG_FETCH_TIMEOUT:-600000}"
agents=(
    @openai/codex
    @anthropic-ai/claude-code
    @github/copilot
    @google/gemini-cli
    @qwen-code/qwen-code
    @moonshot-ai/kimi-code
    opencode-ai
    @kilocode/cli
)
image_prefix=/usr/local
global_root="$(npm root --global --prefix "${image_prefix}")"
updates=()
for agent in "${agents[@]}"; do
    if [[ -f "${global_root}/${agent}/package.json" ]]; then
        installed="$(jq -er .version "${global_root}/${agent}/package.json")"
        latest="$(npm view "${agent}@latest" version --prefer-online)"
        [[ "${installed}" != "${latest}" ]] || continue
        updates+=("${agent}@${latest}")
    else
        updates+=("${agent}@latest")
    fi
done
install_with_retry() {
    local attempt
    for attempt in 1 2 3; do
        echo "Installing $1 (attempt ${attempt}/3)"
        if npm install --global --prefix "${image_prefix}" \
            --allow-scripts=@anthropic-ai/claude-code,@kilocode/cli,@moonshot-ai/kimi-code,opencode-ai,@github/keytar,node-pty \
            "$1"; then
            return 0
        fi
        sleep $((attempt * 15))
    done
    echo "Could not install $1 after 3 attempts." >&2
    return 1
}
if (( ${#updates[@]} )); then
    # One package at a time, so a dropped download repeats only that package.
    for update in "${updates[@]}"; do
        install_with_retry "${update}"
    done
else
    echo "All npm agent CLIs are current."
fi
