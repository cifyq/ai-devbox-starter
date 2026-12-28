"""Container C: turn the untrusted capture of an agent session into a bounded, redacted display trace.

The capture comes from container B, which ran a model-driven CLI, so every value in it is hostile until validated
here. build() never raises: it returns the trace or None. The trace is display-only evidence and never feeds prompts.
"""

import json
import re
import unicodedata

from common import redact

VERSION = 1
MAX_ENTRIES = 6600
MAX_STDERR_LINE = 8 * 1024
MAX_T = 86_400_000
MAX_EVENTS, HEAD_EVENTS = 300, 100
MAX_BYTES = 64 * 1024
MAX_IDS = 500
CORRELATION_MS = 250
SEVERITIES = ("info", "warning", "error")
STATUSES = ("completed", "failed", "declined", "incomplete", "unknown")
NAME = re.compile(r"[^A-Za-z0-9_./:-]")
LOG_LINE = re.compile(r"^\S+Z\s+(ERROR|WARN)\s+([\w:]+):\s?(.*)$")
PLAIN_LOG = re.compile(r"^(Warning|WARNING|Error|ERROR):\s*(.*)$")
EXIT_LINE = re.compile(r"^Exit code (\d+)")
FILE_KINDS = {"add": "add", "update": "update", "delete": "delete"}


class Text:
    """Redacts, cleans and bounds every string that reaches the trace, and counts the fields it had to cut."""

    def __init__(self, secrets, needles):
        self.secrets = [item for item in secrets if isinstance(item, str) and item]
        self.needles = [item for item in needles if isinstance(item, (bytes, bytearray)) and item]
        self.cut = 0

    def __call__(self, value, limit, *, tail=False):
        if not isinstance(value, str):
            return ""
        text = redact(value, self.secrets)
        # Control characters go; a lone surrogate (from a JSON \ud800 escape) becomes U+FFFD so the trace stays encodable.
        text = "".join("\ufffd" if unicodedata.category(char) == "Cs" else char for char in text
                       if char in "\t\n" or unicodedata.category(char) != "Cc")
        if len(text) > limit:
            self.cut += 1
            text = text[-limit:] if tail else text[:limit]
        raw = text.encode("utf-8", "replace")
        if any(needle in raw for needle in self.needles):
            return "[withheld]"
        return text


def count(value):
    return value if type(value) is int and 0 <= value < 10**12 else 0


def integer(value):
    return value if type(value) is int and -(10**12) < value < 10**12 else None


def duration(value):
    return value if type(value) is int and 0 <= value < 10**9 else None


def status_of(value, default="completed"):
    if not isinstance(value, str):
        return default
    value = value.lower()
    if value in ("completed", "complete", "success", "succeeded", "ok"):
        return "completed"
    if value in ("failed", "failure", "error", "errored"):
        return "failed"
    if value in ("declined", "denied", "rejected"):
        return "declined"
    if value in ("in_progress", "running", "incomplete", "pending"):
        return "incomplete"
    return "unknown"


def name_of(value):
    cleaned = NAME.sub("", value)[:100] if isinstance(value, str) else ""
    return cleaned or "unknown"


def encoded(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        return ""


def entries_of(capture):
    """Validated (t, arrival, stream, payload) tuples in time order; bad entries are skipped."""
    raw = capture.get("entries") if isinstance(capture, dict) else None
    if not isinstance(raw, list):
        return []
    found = []
    for index, entry in enumerate(raw[:MAX_ENTRIES]):
        if not isinstance(entry, dict):
            continue
        stream, event, line = entry.get("s"), entry.get("j"), entry.get("x")
        if stream == "o" and isinstance(event, dict):
            payload = event
        elif stream == "e" and isinstance(line, str) and len(line) <= MAX_STDERR_LINE:
            payload = line
        else:
            continue
        t = entry.get("t")
        found.append([t if type(t) is int and 0 <= t <= MAX_T else None, index, stream, payload])
    return merge_order(found)


def merge_order(found):
    """Stable merge by t then arrival. A null t takes the previous valid t so it stays near its neighbours."""
    carried = 0
    keyed = []
    for t, index, stream, payload in found:
        carried = t if t is not None else carried
        keyed.append((carried, index, t, stream, payload))
    keyed.sort(key=lambda item: (item[0], item[1]))
    return [(t, stream, payload) for _, _, t, stream, payload in keyed]


class Trace:
    def __init__(self, cli, text):
        self.cli, self.text = cli, text
        self.events = []
        self.model = None
        self.cost = None
        self.turns_reported = None
        self.omitted = 0

    def add(self, kind, t, severity="info", **fields):
        event = {"kind": kind, "t": t, "severity": severity if severity in SEVERITIES else "info", **fields}
        self.events.append(event)
        return event

    def turn(self, t, index, status, usage, **fields):
        usage = usage if isinstance(usage, dict) else {}
        return self.add("turn", t, "error" if status == "failed" else "info", index=index, status=status,
                        inputTokens=count(usage.get("inputTokens")), cachedInputTokens=count(usage.get("cachedInputTokens")),
                        outputTokens=count(usage.get("outputTokens")), reasoningTokens=count(usage.get("reasoningTokens")),
                        **fields)

    def command(self, t, command, exit_code, status, millis, output, severity=None):
        failed = status == "failed" or (exit_code not in (0, None))
        event = self.add("command", t, severity or ("error" if failed else "warning" if status == "declined" else "info"),
                         command=self.text(command, 1000), exitCode=exit_code, status=status, durationMs=millis)
        if failed and isinstance(output, str) and output:
            event["output"] = self.text(output, 2000, tail=True)
        return event

    def file(self, t, action, paths, pattern=None, severity="info"):
        event = self.add("file", t, severity, action=action,
                         paths=[self.text(path, 300) for path in paths[:20] if isinstance(path, str)])
        if pattern:
            event["pattern"] = self.text(pattern, 300)
        return event

    def tool(self, t, name, tool_input, status, millis, error=None, severity=None):
        # The name is model-controlled text: redact before and after the character filter, and check the needles.
        label = self.text(self.text(name, 300) if isinstance(name, str) else "", 300)
        label = self.text(name_of(label), 100)
        event = self.add("tool", t, severity or ("error" if status == "failed" or error else "info"),
                         name=name_of(label), status=status)
        if tool_input:
            event["input"] = self.text(tool_input, 500)
        if millis is not None:
            event["durationMs"] = millis
        if error:
            event["error"] = self.text(error, 1000)
        return event


def error_text(value):
    if isinstance(value, dict):
        value = value.get("message")
    return value if isinstance(value, str) else None


def file_action(changes):
    kinds = {FILE_KINDS.get(change.get("kind"), "change") for change in changes if isinstance(change, dict)}
    return kinds.pop() if len(kinds) == 1 else "change"


def codex_item(trace, item, t, started):
    """One completed codex item (shapes observed in codex 0.180 plus the older typed items)."""
    kind = item.get("type")
    text = trace.text
    millis = duration(item.get("duration_ms"))
    if millis is None and started is not None and t is not None and t >= started:
        millis = t - started
    status = status_of(item.get("status"))
    if kind == "agent_message":
        phase = item.get("phase") if item.get("phase") in ("commentary", "final_answer") else None
        event = trace.add("message", t, text=text(item.get("text"), 300 if phase == "final_answer" else 1000))
        if phase:
            event["phase"] = phase
    elif kind == "reasoning":
        trace.add("reasoning", t, text=text(item.get("text"), 500))
    elif kind == "command_execution":
        trace.command(t, item.get("command"), integer(item.get("exit_code")), status, millis, item.get("aggregated_output"))
    elif kind == "file_change":
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        paths = [change.get("path") for change in changes if isinstance(change, dict)]
        trace.file(t, file_action(changes), paths, severity="error" if status == "failed" else "info")
    elif kind == "mcp_tool_call":
        problem = error_text(item.get("error"))
        trace.tool(t, f"{item.get('server', '')}/{item.get('tool', '')}", encoded(item.get("arguments")) or None, status,
                   millis, problem, "error" if status == "failed" or problem else "info")
    elif kind == "web_search":
        trace.tool(t, "web_search", item.get("query") if isinstance(item.get("query"), str) else None, status, millis)
    elif kind == "todo_list":
        items = [entry for entry in item.get("items", []) if isinstance(entry, dict)] if isinstance(item.get("items"), list) else []
        done = sum(1 for entry in items if entry.get("completed") is True)
        trace.tool(t, "todo", f"{done}/{len(items)} tamamlandı", "completed", None)
    elif kind == "tool_call":
        tool_call(trace, item, t, status, millis)
    elif kind == "error":
        warning = item.get("severity") == "warning"
        trace.add("error", t, "warning" if warning else "error", text=text(item.get("message"), 1000), source="cli")
    else:
        trace.tool(t, kind if isinstance(kind, str) else "unknown", None, status, millis)


def tool_call(trace, item, t, status, millis):
    """codex 0.180 reports only item.tool ("exec") with no command or output; richer builds add fields."""
    problem = error_text(item.get("error"))
    command = item.get("command")
    output = item.get("output") if isinstance(item.get("output"), str) else item.get("aggregated_output")
    if isinstance(command, str):
        event = trace.command(t, command, integer(item.get("exit_code")), "failed" if problem else status, millis, output)
        if problem:
            event["output"] = trace.text(problem, 2000, tail=True)
        return event
    given = item.get("input") if item.get("input") is not None else item.get("arguments")
    return trace.tool(t, item.get("tool") or item.get("name"), encoded(given) or None, "failed" if problem else status,
                      millis, problem, "error" if problem or status == "failed" else "info")


def parse_codex(trace, entries):
    starts, turn_start, turns = {}, None, 0
    for t, stream, payload in entries:
        if stream != "o":
            continue
        kind = payload.get("type")
        item = payload.get("item") if isinstance(payload.get("item"), dict) else None
        if kind == "turn.started":
            turn_start = t
        elif kind == "turn.completed":
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            turns += 1
            millis = t - turn_start if t is not None and turn_start is not None and t >= turn_start else None
            event = trace.turn(t, turns, "completed", {
                "inputTokens": usage.get("input_tokens"), "cachedInputTokens": usage.get("cached_input_tokens"),
                "outputTokens": usage.get("output_tokens"), "reasoningTokens": usage.get("reasoning_output_tokens")})
            if millis is not None:
                event["durationMs"] = millis
            turn_start = None
        elif kind == "turn.failed":
            turns += 1
            trace.turn(t, turns, "failed", {}, error=trace.text(error_text(payload.get("error")) or "", 1000))
            turn_start = None
        elif kind == "error":
            trace.add("error", t, "error", text=trace.text(error_text(payload) or "", 1000), source="cli")
        elif kind == "item.started" and item is not None:
            key = item.get("id")
            if isinstance(key, str) and (key in starts or len(starts) < MAX_IDS):
                starts[key] = (t, item)
        elif kind == "item.completed" and item is not None:
            key = item.get("id")
            begun = starts.pop(key, None) if isinstance(key, str) else None
            codex_item(trace, item, t, begun[0] if begun else None)
            trace.events[-1]["_start"] = begun[0] if begun else t
    for t, item in starts.values():
        codex_item(trace, dict(item, status="in_progress"), t, t)
        trace.events[-1]["severity"] = "warning"
        trace.events[-1]["_start"] = t


def claude_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block.get("text", "") for block in content if isinstance(block, dict) and isinstance(block.get("text"), str))
    return ""


def claude_pending(trace, block, t):
    name = block.get("name")
    given = block.get("input") if isinstance(block.get("input"), dict) else {}
    path = given.get("file_path") if isinstance(given.get("file_path"), str) else given.get("path")
    paths = [path] if isinstance(path, str) else []
    if name == "Bash":
        event = trace.command(t, given.get("command"), None, "incomplete", None, None)
    elif name in ("Read", "Edit", "MultiEdit", "Write", "NotebookEdit"):
        event = trace.file(t, {"Read": "read", "Write": "add"}.get(name, "update"), paths)
    elif name in ("Glob", "Grep"):
        event = trace.file(t, "search", paths, given.get("pattern") if isinstance(given.get("pattern"), str) else None)
    elif name == "TodoWrite":
        todos = [todo for todo in given.get("todos", []) if isinstance(todo, dict)] if isinstance(given.get("todos"), list) else []
        done = sum(1 for todo in todos if todo.get("status") == "completed")
        event = trace.tool(t, "todo", f"{done}/{len(todos)} tamamlandı", "incomplete", None)
    else:
        event = trace.tool(t, name, encoded(given) or None, "incomplete", None)
    event["_start"] = t
    event["_pending"] = True
    return event


def claude_result(trace, event, block, t):
    body = claude_text(block.get("content"))
    failed = block.get("is_error") is True
    event.pop("_pending", None)
    started = event.get("_start")
    millis = t - started if t is not None and started is not None and t >= started else None
    code = EXIT_LINE.match(body)
    if event["kind"] == "command":
        exit_code = int(code.group(1)) if code and len(code.group(1)) < 10 else (None if failed else 0)
        bad = failed or exit_code not in (0, None)
        event.update(exitCode=exit_code, status="failed" if bad else "completed", durationMs=millis,
                     severity="error" if bad else "info")
        if bad and body:
            event["output"] = trace.text(body, 2000, tail=True)
        return
    event["status"] = "failed" if failed else "completed"
    if event["kind"] == "tool" and millis is not None:
        event["durationMs"] = millis
    if failed:
        event["severity"] = "error"
        if event["kind"] == "tool":
            event["error"] = trace.text(body, 1000, tail=True)


def parse_claude(trace, entries):
    turns, index_of, pending, last_t = {}, {}, {}, None
    for t, stream, payload in entries:
        if stream != "o":
            continue
        last_t = t if t is not None else last_t
        kind = payload.get("type")
        if kind == "system" and payload.get("subtype") == "init" and isinstance(payload.get("model"), str):
            trace.model = trace.text(payload["model"], 100)
        elif kind == "assistant":
            message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
            key = message.get("id") if isinstance(message.get("id"), str) else f"anonymous-{len(turns)}"
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            if key not in turns and len(turns) < MAX_IDS * 10:
                turns[key] = trace.turn(t, len(turns) + 1, "completed", {})
            if key in turns:
                turns[key]["_usage"] = usage
            for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    trace.add("message", t, text=trace.text(block.get("text"), 1000))
                elif block.get("type") == "thinking":
                    trace.add("reasoning", t, text=trace.text(block.get("thinking") or block.get("text"), 500))
                elif block.get("type") == "tool_use":
                    use = block.get("id")
                    if isinstance(use, str) and (use in pending or len(pending) < MAX_IDS):
                        pending[use] = claude_pending(trace, block, t)
        elif kind == "user":
            message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
            for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in pending:
                    claude_result(trace, pending.pop(block["tool_use_id"]), block, t)
        elif kind == "result":
            cost = payload.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 10**9:
                trace.cost = float(cost)
            trace.turns_reported = integer(payload.get("num_turns"))
            subtype = payload.get("subtype") if isinstance(payload.get("subtype"), str) else "unknown"
            if payload.get("is_error") is True or subtype != "success":
                reason = payload.get("terminal_reason") if isinstance(payload.get("terminal_reason"), str) else ""
                status = payload.get("api_error_status")
                if subtype == "success":
                    # An API failure (invalid key, rate limit) is a "success" result with is_error set.
                    subtype = " ".join(part for part in (reason, str(status) if type(status) is int else "") if part) or "error"
                trace.add("error", t, "error", text=trace.text(subtype, 1000), source="cli")
    for event in turns.values():
        usage = event.pop("_usage", {})
        event.update(inputTokens=count(usage.get("input_tokens")) + count(usage.get("cache_creation_input_tokens")),
                     cachedInputTokens=count(usage.get("cache_read_input_tokens")), outputTokens=count(usage.get("output_tokens")))
    for event in pending.values():
        event["severity"] = "warning"
        event["status"] = "incomplete"
        event.pop("_pending", None)


def log_lines(trace, entries):
    """(t, level, target, text) of each stderr line that the log patterns accept."""
    lines = []
    for t, stream, payload in entries:
        if stream != "e":
            continue
        line = LOG_LINE.match(payload)
        if line:
            lines.append([t, "error" if line.group(1) == "ERROR" else "warning", line.group(2), line.group(3), False])
            continue
        line = PLAIN_LOG.match(payload)
        if line:
            lines.append([t, "error" if line.group(1).lower() == "error" else "warning", "stderr", line.group(2), False])
    return lines


def correlate(trace, lines):
    """An ERROR log from a tools target inside a tool's or command's window marks that event as failed."""
    for event in trace.events:
        if event["kind"] not in ("tool", "command") or event.get("_start") is None or event["t"] is None:
            continue
        for line in lines:
            if (line[1] == "error" and "tools" in line[2] and not line[4] and line[0] is not None
                    and event["_start"] <= line[0] <= event["t"] + CORRELATION_MS):
                line[4] = True
                reason = line[3][len("error="):] if line[3].startswith("error=") else line[3]
                event["severity"] = "error"
                if event["kind"] == "tool":
                    event["error"] = trace.text(reason, 1000)
                    if event["status"] == "completed":
                        event["status"] = "failed"
                else:
                    event["output"] = trace.text(reason, 2000)
                break


def add_logs(trace, lines):
    """Identical consecutive log lines merge into one event with a repeat count."""
    merged = []
    for t, level, target, text, claimed in lines:
        if merged and merged[-1][1:4] == [level, target, text]:
            merged[-1][4] += 1
            merged[-1][5] += int(claimed)
        else:
            merged.append([t, level, target, text, 1, int(claimed)])
    for t, level, target, text, repeat, claimed in merged:
        event = trace.add("log", t, level, level=level, target=trace.text(target, 100), text=trace.text(text, 1000))
        if repeat > 1:
            event["repeat"] = repeat
        event["_explained"] = claimed >= repeat


def finish(trace):
    """Order, number, count and bound the events."""
    order = sorted(range(len(trace.events)), key=lambda i: (trace.events[i]["t"] if trace.events[i]["t"] is not None else -1, i))
    events = [trace.events[i] for i in order]
    totals = {"turns": 0, "inputTokens": 0, "cachedInputTokens": 0, "outputTokens": 0, "reasoningTokens": 0,
              "commands": 0, "failedCommands": 0, "filesChanged": 0, "errors": 0, "warnings": 0, "events": len(events)}
    for event in events:
        for key in ("_start", "_pending"):
            event.pop(key, None)
        explained = event.pop("_explained", False)
        if event["kind"] == "turn":
            totals["turns"] += 1
            for key in ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningTokens"):
                totals[key] += event[key]
        elif event["kind"] == "command":
            totals["commands"] += 1
            totals["failedCommands"] += int(event["status"] == "failed" or event["exitCode"] not in (0, None))
        elif event["kind"] == "file" and event["action"] in ("add", "update", "delete", "change"):
            totals["filesChanged"] += len(event["paths"])
        if not explained:
            totals["errors"] += int(event["severity"] == "error")
            totals["warnings"] += int(event["severity"] == "warning")
    if trace.turns_reported is not None and trace.turns_reported >= 0:
        totals["turns"] = trace.turns_reported
    for number, event in enumerate(events):
        event["seq"] = number
    return events, totals


def bound_events(events):
    """(events, omitted): the first 100, a gap, and the last 199 when there are more than 300."""
    if len(events) <= MAX_EVENTS:
        return events, 0
    omitted = len(events) - (MAX_EVENTS - 1)
    gap = {"seq": events[HEAD_EVENTS]["seq"], "t": None, "kind": "gap", "severity": "info", "omitted": omitted}
    return events[:HEAD_EVENTS] + [gap] + events[-(MAX_EVENTS - 1 - HEAD_EVENTS):], omitted


def fit(trace_dict):
    """Cut the serialized trace under 64 KiB: command output, reasoning, message text, then middle events."""
    def size():
        return len(json.dumps(trace_dict, ensure_ascii=False, separators=(",", ":")).encode())

    steps = (
        lambda event: event.pop("output", None) if event["kind"] == "command" else None,
        lambda event: event.update(text="") if event["kind"] == "reasoning" else None,
        lambda event: event.update(text=event["text"][:200]) if event["kind"] == "message" else None,
    )
    for step in steps:
        if size() <= MAX_BYTES:
            return
        cut = False
        for event in trace_dict["events"]:
            before = json.dumps(event, ensure_ascii=False)
            step(event)
            cut = cut or before != json.dumps(event, ensure_ascii=False)
        if cut:
            trace_dict.setdefault("truncated", {"events": 0, "fields": 0})["fields"] += 1
    while size() > MAX_BYTES and len(trace_dict["events"]) > 2:
        events = [event for event in trace_dict["events"] if event["kind"] != "gap"]
        keep = max(1, len(events) // 4)
        omitted = len(trace_dict["events"]) - 2 * keep
        gap_before = sum(event.get("omitted", 0) for event in trace_dict["events"] if event["kind"] == "gap")
        gap = {"seq": events[keep]["seq"], "t": None, "kind": "gap", "severity": "info", "omitted": omitted + gap_before}
        trace_dict["events"] = events[:keep] + [gap] + events[-keep:]
        trace_dict.setdefault("truncated", {"events": 0, "fields": 0})["events"] += omitted
    if size() > MAX_BYTES:
        trace_dict["events"] = []


def build(cli, capture, usage, secrets, needles, model=None):
    """The agentTrace dictionary for a capture, or None when there is none to show. Never raises."""
    try:
        if cli not in ("codex", "claude") or not isinstance(capture, dict) or not isinstance(capture.get("entries"), list):
            return None
        text = Text(secrets, needles)
        entries = entries_of(capture)
        trace = Trace(cli, text)
        (parse_codex if cli == "codex" else parse_claude)(trace, entries)
        lines = log_lines(trace, entries)
        correlate(trace, lines)
        add_logs(trace, lines)
        events, totals = finish(trace)
        shown, omitted = bound_events(events)
        usage = usage if isinstance(usage, dict) else {}
        millis = usage.get("durationMs")
        millis = int(millis) if isinstance(millis, (int, float)) and not isinstance(millis, bool) and 0 <= millis < 10**12 else 0
        name = trace.model or (text(model, 100) if isinstance(model, str) and model else None)
        cost = trace.cost
        if cost is None and isinstance(usage.get("costUsd"), (int, float)) and not isinstance(usage.get("costUsd"), bool):
            cost = float(usage["costUsd"]) if 0 <= usage["costUsd"] < 10**9 else None
        result = {"version": VERSION, "cli": cli, "model": name, "durationMs": millis,
                  "totals": dict(totals, costUsd=cost), "events": shown}
        dropped = capture.get("omitted")
        dropped = dropped if type(dropped) is int and 0 <= dropped < 10**9 else 0
        if omitted or text.cut or dropped:
            result["truncated"] = {"events": omitted + dropped, "fields": text.cut}
        fit(result)
        return result
    except Exception:  # untrusted input must degrade to "no trace", never fail the node
        return None
