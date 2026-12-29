"""Argument lists, environment and output decoding for one agent-mode CLI session (codex or claude)."""

import json
import re

import services as service_catalog

# Every flag below was checked against codex-cli 0.180.0 and Claude Code 2.1.358 --help. The -c keys and the
# --settings keys are values rather than flags, so only a live provider session proves they are honoured.
CLAUDE_TOOLS = "Bash,Read,Edit,Write,Glob,Grep,TodoWrite"
CLAUDE_DENIED = "WebFetch,WebSearch,Task"
CLAUDE_SETTINGS = {"disableAllHooks": True, "disableClaudeAiConnectors": True, "fallbackModel": [], "switchModelsOnFlag": False}
# The council's verified list (council_primary._CODEX_FEATURES) minus the tool hosts, plus browser_use_external and
# the stable features below that reach outside the checkout (tool suggestions, app-server daemon, in-app browser,
# remote plugins, memory import, workspace dependencies, MCP elicitation). The council list also disables shell_tool,
# unified_exec, shell_snapshot, code_mode, code_mode_only, code_mode_host and view_image; in codex 0.180 that leaves no
# tool host ("code-mode host is disabled" on every exec), so shell_tool, unified_exec and code_mode_host stay on
# (code_mode and code_mode_only stay at their default off). Not every feature is disabled: system_proxy_fallback
# (proxy handling) and sleep_tool stay on, and the model-facing tool set is what bounds the agent; the e2e case
# real-codex-tools proves it is exactly exec_command, write_stdin, apply_patch and tool_search.
# Names come from `codex features list` of 0.180.0; features it removed are omitted because only existing names are
# safe under --strict-config. Rerun the list when the codex version in the image changes.
CODEX_DISABLED_FEATURES = (
    "shell_snapshot", "multi_agent", "multi_agent_v2", "multi_agent_v2_dynamic_tools", "agent_message_board",
    "agent_message_board_mcp", "apps", "plugins", "hooks", "memories", "browser_use", "browser_use_external",
    "computer_use", "artifact", "request_permissions_tool", "image_generation", "view_image", "goals",
    "skill_mcp_dependency_install", "step_model_switching",
    "tool_suggest", "daemon_auto_start", "daemon_updates", "in_app_browser", "browser_use_full_cdp_access",
    "remote_plugin", "external_agent_memory_import", "workspace_dependencies", "tool_call_mcp_elicitation",
)
# web_search and agents.enabled are `exec --web-search <MODE>` and `exec --no-subagents` since 0.180 (the -c keys
# print deprecation warnings), so they are exec flags in codex_argv rather than -c settings.
CODEX_EXEC_FLAGS = ("--web-search", "disabled", "--no-subagents")
CODEX_SETTINGS = ('approval_policy="never"', "analytics.enabled=false",
                  "project_doc_max_bytes=0", "skills.include_instructions=false", "skills.bundled.enabled=false",
                  'shell_environment_policy.inherit="core"', "shell_environment_policy.ignore_default_excludes=false")
PROXY_PORT = 3128
PROXY_ALIAS = "egress"
PROXY_URL = f"http://{PROXY_ALIAS}:{PROXY_PORT}"
# The only variables an agent process receives, besides the credential variables the CLI setup adds.
BASE_ENVIRONMENT = {
    "PATH": "/opt/dotnet:/usr/local/cargo/bin:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "NO_COLOR": "1", "TERM": "dumb",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
}
# The job image's .NET SDK lives in /opt/dotnet, like in prompt-mode verification (roles.ENVIRONMENT); the other
# toolchains (node, npm, python3, cargo) are on the PATH above. NuGet packages restore through the proxy when the
# runner allows the nuget registry (STUDIO_PACKAGE_REGISTRIES, hosts in packages.py); otherwise only the model host is
# reachable and packages that are not in the SDK itself cannot be restored.
DOTNET_ENVIRONMENT = {"DOTNET_ROOT": "/opt/dotnet", "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1",
                      "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
                      "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "1",
                      # No lingering build servers after a dotnet build.
                      "MSBUILDDISABLENODEREUSE": "1", "DOTNET_CLI_USE_MSBUILD_SERVER": "0", "UseSharedCompilation": "false",
                      # The rustup toolchains are installed here; cargo itself keeps its state under the agent HOME.
                      "RUSTUP_HOME": "/usr/local/rustup"}
CREDENTIAL_VARIABLES = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "CODEX_HOME")
REPORT_BYTES = 64 * 1024
TAIL_BYTES = 16 * 1024


def _text(limit):
    return {"type": "string", "maxLength": limit}


def _nullable(limit):
    return {"type": ["string", "null"], "maxLength": limit}


# Strict structured-output schema: every property required, nulls for absent values.
REPORT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "unsupported", "notImplemented", "noCodeChange", "referenceBranch", "testsRun"],
    "properties": {
        "summary": _text(2000),
        "unsupported": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False, "required": ["operation", "report"],
            "properties": {"operation": _text(300), "report": _text(2000)}}},
        "notImplemented": _nullable(2000), "noCodeChange": _nullable(2000), "referenceBranch": _nullable(64),
        "testsRun": {"type": "array", "maxItems": 10, "items": {
            "type": "object", "additionalProperties": False, "required": ["command", "exitCode"],
            "properties": {"command": _text(300), "exitCode": {"type": "integer"}}}},
    },
}


def codex_guards():
    """Top-level overrides for agent mode (feature disables and settings); MCP servers are disabled on top of these."""
    guards = [arg for feature in CODEX_DISABLED_FEATURES for arg in ("--disable", feature)]
    for setting in CODEX_SETTINGS:
        guards.extend(("-c", setting))
    return guards


def codex_argv(checkout, schema, last_message, guards=()):
    """guards are the verified isolation overrides of codex_guards plus the disabled MCP servers."""
    argv = ["codex", *guards, "exec", *CODEX_EXEC_FLAGS, "--json", "--ephemeral", "--strict-config", "--ignore-rules", "--cd", str(checkout),
            "--sandbox", "danger-full-access"]
    argv.extend(("--output-schema", str(schema), "--output-last-message", str(last_message), "-"))
    return argv


def claude_argv(budget):
    return ["claude", "--print", "--output-format", "stream-json", "--verbose", "--safe-mode", "--strict-mcp-config",
            "--tools", CLAUDE_TOOLS, "--allowedTools", CLAUDE_TOOLS, "--disallowedTools", CLAUDE_DENIED,
            "--permission-mode", "dontAsk", "--permission-prompts", "none", "--no-session-persistence",
            "--disable-slash-commands", "--no-chrome", "--max-budget-usd", f"{budget:g}",
            "--settings", json.dumps(CLAUDE_SETTINGS, separators=(",", ":"))]


def environment(inherited, home, proxy=PROXY_URL, services=None, service_kinds=()):
    """The agent's complete environment: fixed values, proxy, and only the credential variables the CLI setup set.

    services is the validated connection environment of the started services; service_kinds the enabled kinds."""
    env = dict(BASE_ENVIRONMENT, **DOTNET_ENVIRONMENT, HOME=str(home), TMPDIR=str(home / "tmp"),
               XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
               DOTNET_CLI_HOME=str(home), CARGO_HOME=str(home / ".cargo"), NUGET_PACKAGES=str(home / ".nuget" / "packages"))
    for name in CREDENTIAL_VARIABLES:
        if inherited.get(name):
            env[name] = inherited[name]
    names = []
    if services:
        env.update(service_catalog.validate_environment(services))
        names = service_catalog.environment_names(services)
    if service_kinds:
        env["STUDIO_SERVICE_KINDS"] = ",".join(service_kinds)
    if proxy:
        # Clients that honour the proxy reach the services directly.
        direct = ",".join(["localhost", "127.0.0.1", *names])
        env.update(HTTPS_PROXY=proxy, https_proxy=proxy, NO_PROXY=direct, no_proxy=direct)
    return env


def _events(raw):
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _count(value):
    return value if type(value) is int and value >= 0 else None


def decode_codex(raw, last_message):
    """(final message text, usage) from the JSON event stream and the --output-last-message file content."""
    usage = {"turns": 0, "costUsd": None, "inputTokens": None, "outputTokens": None}
    final = None
    for event in _events(raw):
        kind = event.get("type")
        item = event.get("item")
        if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            final = item.get("text") if isinstance(item.get("text"), str) else final
        if kind == "turn.completed":
            usage["turns"] += 1
            counts = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            for key, name in (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens")):
                value = _count(counts.get(name))
                if value is not None:
                    usage[key] = (usage[key] or 0) + value
    return (last_message or final), usage


def decode_claude(raw):
    usage = {"turns": None, "costUsd": None, "inputTokens": None, "outputTokens": None}
    result = next((event for event in reversed(list(_events(raw))) if event.get("type") == "result"), None)
    if result is None:
        try:
            decoded = json.loads(raw)
            result = decoded if isinstance(decoded, dict) else None
        except ValueError:
            result = None
    if result is None:
        return None, usage
    usage["turns"] = _count(result.get("num_turns"))
    cost = result.get("total_cost_usd")
    usage["costUsd"] = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None
    counts = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    usage["inputTokens"] = _count(counts.get("input_tokens"))
    usage["outputTokens"] = _count(counts.get("output_tokens"))
    text = result.get("result")
    return (text if isinstance(text, str) and result.get("is_error") is not True else None), usage


def report_text(text):
    """The final message when it is within the report bound; the report itself is validated by the trusted importer."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    text = fenced.group(1) if fenced else text
    return text if text and len(text.encode()) <= REPORT_BYTES else None
