"""Argument lists, environment and output decoding for one agent-mode CLI session (codex or claude)."""

import json
import re

# Every flag below was checked against codex-cli 0.177.4 and Claude Code 2.1.346 --help. The -c keys and the
# --settings keys are values rather than flags, so only a live provider session proves they are honoured.
CLAUDE_TOOLS = "Bash,Read,Edit,Write,Glob,Grep,TodoWrite"
CLAUDE_DENIED = "WebFetch,WebSearch,Task"
CLAUDE_SETTINGS = {"disableAllHooks": True, "disableClaudeAiConnectors": True, "fallbackModel": [], "switchModelsOnFlag": False}
CODEX_SETTINGS = ('approval_policy="never"', 'web_search="disabled"', "agents.enabled=false", "analytics.enabled=false",
                  "project_doc_max_bytes=0", "skills.include_instructions=false", "skills.bundled.enabled=false",
                  'shell_environment_policy.inherit="core"', "shell_environment_policy.ignore_default_excludes=false")
PROXY_PORT = 3128
PROXY_ALIAS = "egress"
PROXY_URL = f"http://{PROXY_ALIAS}:{PROXY_PORT}"
# The only variables an agent process receives, besides the credential variables the CLI setup adds.
BASE_ENVIRONMENT = {
    "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "NO_COLOR": "1", "TERM": "dumb",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
}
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


def codex_argv(checkout, schema, last_message, guards=()):
    """guards are the verified isolation overrides of council_primary._codex_isolation (feature disables, MCP off)."""
    argv = ["codex", *guards, "exec", "--json", "--ephemeral", "--strict-config", "--ignore-rules", "--cd", str(checkout),
            "--sandbox", "danger-full-access"]
    for setting in CODEX_SETTINGS:
        argv.extend(("-c", setting))
    argv.extend(("--output-schema", str(schema), "--output-last-message", str(last_message), "-"))
    return argv


def claude_argv(budget):
    return ["claude", "--print", "--output-format", "json", "--safe-mode", "--strict-mcp-config",
            "--tools", CLAUDE_TOOLS, "--allowedTools", CLAUDE_TOOLS, "--disallowedTools", CLAUDE_DENIED,
            "--permission-mode", "dontAsk", "--permission-prompts", "none", "--no-session-persistence",
            "--disable-slash-commands", "--no-chrome", "--max-budget-usd", f"{budget:g}",
            "--settings", json.dumps(CLAUDE_SETTINGS, separators=(",", ":"))]


def environment(inherited, home, proxy=PROXY_URL):
    """The agent's complete environment: fixed values, proxy, and only the credential variables the CLI setup set."""
    env = dict(BASE_ENVIRONMENT, HOME=str(home), TMPDIR=str(home / "tmp"), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_CACHE_HOME=str(home / ".cache"))
    for name in CREDENTIAL_VARIABLES:
        if inherited.get(name):
            env[name] = inherited[name]
    if proxy:
        env.update(HTTPS_PROXY=proxy, https_proxy=proxy, NO_PROXY="localhost,127.0.0.1", no_proxy="localhost,127.0.0.1")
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
