import base64
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_trace
import roles

FIXTURES = Path(__file__).with_name("fixtures")
SECRET = "sk-trace-credential-0123456789"
NEEDLES = roles.secret_needles([SECRET])


def stdout_entries(name, step=100, start=1000):
    lines = (FIXTURES / name).read_text().splitlines()
    return [{"t": start + step * number, "s": "o", "j": json.loads(line)} for number, line in enumerate(lines)]


def build(cli, entries, usage=None, **extra):
    return agent_trace.build(cli, {"version": 1, "entries": entries, "omitted": 0}, usage or {"durationMs": 5000},
                             extra.get("secrets", []), extra.get("needles", set()))


def kinds(trace, kind):
    return [event for event in trace["events"] if event["kind"] == kind]


class CodexTrace(unittest.TestCase):
    def test_the_live_0180_run_without_command_fields_parses_to_its_warning_messages_tool_errors_and_tokens(self):
        entries = stdout_entries("codex_0180_live_stdout.jsonl")
        # The stdout line number of each tool completion fixes where its router ERROR line arrived on stderr.
        completed = [entry["t"] for entry in entries if entry["j"].get("type") == "item.completed"
                     and entry["j"]["item"]["type"] == "tool_call"]
        errors = [line for line in (FIXTURES / "codex_0180_live_stderr.txt").read_text().splitlines()]
        entries += [{"t": 500 + number, "s": "e", "x": line} for number, line in enumerate(errors[:2])]
        entries += [{"t": completed[number] + 50, "s": "e", "x": line} for number, line in enumerate(errors[2:])]
        trace = build("codex", entries)
        warnings = [event for event in kinds(trace, "error") if event["severity"] == "warning"]
        self.assertEqual(1, len(warnings))
        self.assertIn("code-mode host is disabled", warnings[0]["text"])
        self.assertEqual(["commentary", "final_answer"], [event["phase"] for event in kinds(trace, "message")])
        tools = kinds(trace, "tool")
        self.assertEqual(3, len(tools))
        self.assertTrue(all(tool["name"] == "exec" and tool["severity"] == "error" and tool["error"] == "code-mode host is disabled"
                            and tool["durationMs"] == 100 for tool in tools), tools)
        turn, = kinds(trace, "turn")
        self.assertEqual((30695, 22951, 323, 8), (turn["inputTokens"], turn["cachedInputTokens"], turn["outputTokens"], turn["reasoningTokens"]))
        router, = [event for event in kinds(trace, "log") if event["target"] == "codex_core::tools::router"]
        self.assertEqual(3, router["repeat"])
        self.assertEqual(1, trace["totals"]["turns"])
        self.assertEqual(0, trace["totals"]["commands"])
        self.assertEqual({"events": 0, "fields": 1}, trace["truncated"])  # only the long final answer was cut

    def test_real_0180_command_and_file_items_become_command_and_file_events_and_only_failures_keep_output(self):
        trace = build("codex", stdout_entries("codex_0180_tools_stdout.jsonl"))
        command, = kinds(trace, "command")
        self.assertEqual(("completed", 0, 100), (command["status"], command["exitCode"], command["durationMs"]))
        self.assertIn("echo shell-ran", command["command"])
        self.assertNotIn("output", command)
        file, = kinds(trace, "file")
        self.assertEqual(("add", ["/tmp/studio-agent-bztcxk4r/checkout/probe_patch.txt"]), (file["action"], file["paths"]))
        self.assertEqual((1, 0, 1), (trace["totals"]["commands"], trace["totals"]["failedCommands"], trace["totals"]["filesChanged"]))

    def test_a_failing_command_keeps_the_last_2000_characters_and_uses_item_duration_over_arrival(self):
        item = {"id": "item_0", "type": "command_execution", "command": "make", "aggregated_output": "x" * 5000 + "TAIL",
                "exit_code": 2, "status": "failed", "duration_ms": 777}
        trace = build("codex", [{"t": 1, "s": "o", "j": {"type": "item.started", "item": dict(item, status="in_progress")}},
                                {"t": 9, "s": "o", "j": {"type": "item.completed", "item": item}},
                                {"t": 10, "s": "o", "j": {"type": "item.started", "item": {"id": "item_9", "type": "command_execution", "command": "sleep"}}}])
        failed, unfinished = kinds(trace, "command")
        self.assertEqual((2000, 777, "error"), (len(failed["output"]), failed["durationMs"], failed["severity"]))
        self.assertTrue(failed["output"].endswith("TAIL"))
        self.assertEqual(("incomplete", "warning"), (unfinished["status"], unfinished["severity"]))
        self.assertEqual(1, trace["totals"]["failedCommands"])
        self.assertEqual(1, trace["truncated"]["fields"])

    def test_an_arrival_duration_needs_a_start_that_arrived_strictly_earlier(self):
        def command(identifier, status, **extra):
            return {"id": identifier, "type": "command_execution", "command": identifier, "aggregated_output": "", "exit_code": 0,
                    "status": status, **extra}

        def item(kind, t, body):
            return {"t": t, "s": "o", "j": {"type": kind, "item": body}}

        trace = build("codex", [
            item("item.started", 100, command("same-ms", "in_progress")), item("item.completed", 100, command("same-ms", "completed")),
            item("item.completed", 120, command("no-start", "completed")),
            item("item.started", 130, command("later", "in_progress")), item("item.completed", 180, command("later", "completed")),
            item("item.started", 200, command("reported", "in_progress")),
            item("item.completed", 200, command("reported", "completed", duration_ms=0)),
            item("item.started", 300, command("reported-big", "in_progress")),
            item("item.completed", 300, command("reported-big", "completed", duration_ms=1234))])
        self.assertEqual({"same-ms": None, "no-start": None, "later": 50, "reported": 0, "reported-big": 1234},
                         {event["command"]: event["durationMs"] for event in kinds(trace, "command")})


class ClaudeTrace(unittest.TestCase):
    def test_stream_json_counts_usage_once_per_message_id_pairs_tools_and_reports_cost_and_the_budget_error(self):
        trace = build("claude", stdout_entries("claude_stream_json.jsonl", step=1000))
        self.assertEqual("claude-opus-4-7", trace["model"])
        first, second = kinds(trace, "turn")
        self.assertEqual((103, 50, 40), (first["inputTokens"], first["cachedInputTokens"], first["outputTokens"]))
        self.assertEqual((5, 150, 20), (second["inputTokens"], second["cachedInputTokens"], second["outputTokens"]))
        command, = kinds(trace, "command")
        self.assertEqual((2, "failed", "error", 1000), (command["exitCode"], command["status"], command["severity"], command["durationMs"]))
        self.assertIn("FAILED test_a", command["output"])
        update, read = kinds(trace, "file")
        self.assertEqual(("update", "read"), (update["action"], read["action"]))
        self.assertEqual(0.42, trace["totals"]["costUsd"])
        self.assertEqual(2, trace["totals"]["turns"])
        self.assertEqual("error_max_budget_usd", kinds(trace, "error")[0]["text"])
        same = [{"t": 5, "s": "o", "j": {"type": "assistant", "message": {"id": "m", "usage": {}, "content": [
                    {"type": "tool_use", "id": "u", "name": "Bash", "input": {"command": "ls"}}]}}},
                {"t": 5, "s": "o", "j": {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u", "content": "x"}]}}}]
        self.assertIsNone(kinds(build("claude", same), "command")[0]["durationMs"])
        self.assertEqual(1, trace["totals"]["filesChanged"])


class Limits(unittest.TestCase):
    def test_five_thousand_events_keep_head_gap_and_tail_with_totals_over_all_and_fit_64_kib(self):
        entries = [{"t": number, "s": "o", "j": {"type": "item.completed", "item": {
            "id": f"i{number}", "type": "command_execution", "command": "c" * 1500, "aggregated_output": "o" * 3000,
            "exit_code": 1, "status": "failed"}}} for number in range(5000)]
        trace = build("codex", entries)
        self.assertEqual(5000, trace["totals"]["commands"])
        self.assertEqual(5000, trace["totals"]["events"])
        self.assertLessEqual(len(trace["events"]), 300)
        self.assertEqual(1, len(kinds(trace, "gap")))
        self.assertGreaterEqual(kinds(trace, "gap")[0]["omitted"], 4701)
        self.assertLessEqual(len(json.dumps(trace).encode()), 64 * 1024)
        self.assertGreater(trace["truncated"]["events"], 4700)

    def test_hostile_captures_never_raise_and_bad_entries_are_skipped(self):
        deep = current = {}
        for _ in range(5000):
            current["a"] = {}
            current = current["a"]
        hostile = [None, [], "x", {"s": "o"}, {"s": "o", "j": []}, {"s": "e", "x": "y" * 20000}, {"s": "z", "j": {}},
                   {"t": "5", "s": "o", "j": {"type": "item.completed", "item": {"type": "command_execution", "command": 7,
                                                                                 "exit_code": True, "changes": deep}}},
                   {"t": 10**12, "s": "o", "j": {"type": "item.completed", "item": "nope"}},
                   {"t": -1, "s": "o", "j": {"type": "turn.completed", "usage": {"input_tokens": "x", "output_tokens": -4}}},
                   {"t": 1, "s": "o", "j": {"type": "item.completed", "item": {"type": "tool_call", "tool": "a b<script>/x", "arguments": deep}}}]
        for capture in (None, [], {"entries": None}, {"entries": hostile}, {"entries": hostile * 1000, "omitted": "9"}):
            for cli in ("codex", "claude", "other", None):
                result = agent_trace.build(cli, capture, "usage", None, None)
                self.assertTrue(result is None or isinstance(result, dict))
        trace = build("codex", hostile)
        self.assertEqual(["abscript/x"], [tool["name"] for tool in kinds(trace, "tool")])
        self.assertEqual(0, kinds(trace, "turn")[0]["inputTokens"])


class Redaction(unittest.TestCase):
    def test_secrets_and_their_encoded_forms_never_appear_and_device_tokens_use_the_same_values(self):
        device = "device-refresh-token-abcdef123456"
        forms = [SECRET, device, base64.b64encode(SECRET.encode()).decode(), SECRET.encode().hex(),
                 base64.urlsafe_b64encode(SECRET.encode()).decode().rstrip("=")]
        secrets = [SECRET, device]
        needles = roles.secret_needles(secrets)
        entries = [{"t": 1, "s": "o", "j": {"type": "item.completed", "item": {
            "id": "a", "type": "command_execution", "command": f"curl {form}", "aggregated_output": f"out {form}",
            "exit_code": 1, "status": "failed"}}} for form in forms]
        entries += [{"t": 2, "s": "e", "x": f"2026-12-28T06:53:20Z ERROR codex_core::x: {form}"} for form in forms]
        entries.append({"t": 3, "s": "o", "j": {"type": "item.completed", "item": {"type": "agent_message", "text": f"k={SECRET}"}}})
        text = json.dumps(agent_trace.build("codex", {"entries": entries}, {}, secrets, needles))
        for form in forms:
            self.assertNotIn(form, text)
        self.assertIn("[redacted]", text)
        self.assertIn("[withheld]", text)


class Names(unittest.TestCase):
    def test_every_secret_form_is_withheld_from_every_model_controlled_tool_name(self):
        device = "device-refresh-token-abcdef123456"
        secrets = [SECRET, device]
        needles = roles.secret_needles(secrets)
        forms = [SECRET, device, SECRET.encode().hex(), SECRET.encode().hex().upper(), base64.b64encode(SECRET.encode()).decode(),
                 base64.urlsafe_b64encode(SECRET.encode()).decode().rstrip("="), device.encode().hex()]
        for form in forms:
            codex_items = [{"type": form}, {"type": "tool_call", "tool": form}, {"type": "tool_call", "name": form},
                           {"type": "mcp_tool_call", "server": form, "tool": "x"}, {"type": "mcp_tool_call", "server": "s", "tool": form}]
            entries = [{"t": number, "s": "o", "j": {"type": "item.completed", "item": dict(item, id=f"i{number}")}}
                       for number, item in enumerate(codex_items)]
            claude = [{"t": 1, "s": "o", "j": {"type": "assistant", "message": {"id": "m", "content": [
                {"type": "tool_use", "id": "u", "name": form, "input": {}}], "usage": {}}}}]
            for cli, capture in (("codex", entries), ("claude", claude)):
                with self.subTest(cli=cli, form=form[:12]):
                    trace = agent_trace.build(cli, {"entries": capture}, {}, secrets, needles)
                    self.assertEqual(len(capture), len(kinds(trace, "tool")))
                    self.assertNotIn(form, json.dumps(trace))
                    self.assertNotIn(form.lower(), json.dumps(trace).lower())


class Surrogates(unittest.TestCase):
    def test_lone_surrogates_in_any_string_are_replaced_so_the_trace_still_serializes(self):
        bad = "a\ud800b"
        entries = [{"t": 1, "s": "o", "j": {"type": "item.completed", "item": {
            "id": "a", "type": "command_execution", "command": bad, "aggregated_output": bad, "exit_code": 1, "status": "failed"}}},
                   {"t": 2, "s": "o", "j": {"type": "item.completed", "item": {"type": bad}}},
                   {"t": 3, "s": "o", "j": {"type": "item.completed", "item": {"type": "agent_message", "text": bad}}},
                   {"t": 4, "s": "e", "x": f"2026-12-28T06:53:20Z ERROR codex::x: {bad}"}]
        trace = build("codex", entries)
        self.assertIsNotNone(trace)
        json.dumps(trace, ensure_ascii=False).encode()
        self.assertEqual("a\ufffdb", kinds(trace, "message")[0]["text"])


class ClaudeApiFailure(unittest.TestCase):
    def test_an_invalid_key_result_reports_its_terminal_reason_not_the_word_success(self):
        trace = build("claude", stdout_entries("claude_2_1_358_invalid_key.jsonl"))
        error, = kinds(trace, "error")
        self.assertEqual(("api_error 401", "error"), (error["text"], error["severity"]))
        self.assertEqual("claude-opus-5-6", trace["model"])


class ModelUsage(unittest.TestCase):
    def setUp(self):
        roles.MODEL_CALLS.clear()
        self.addCleanup(roles.MODEL_CALLS.clear)

    def test_native_usage_comes_from_the_cli_output_and_copilot_or_garbage_reports_only_the_duration(self):
        import native
        directory = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        stdout = directory / "stdout"
        stdout.write_text("\n".join((FIXTURES / "codex_0180_live_stdout.jsonl").read_text().splitlines()))
        self.assertEqual({"durationMs": 7, "inputTokens": 30695, "outputTokens": 323}, native.call_usage("codex", stdout, 7))
        stdout.write_text(json.dumps({"type": "result", "result": "ok", "num_turns": 1, "total_cost_usd": 0.12,
                                      "usage": {"input_tokens": 4, "output_tokens": 2}}))
        self.assertEqual({"durationMs": 7, "inputTokens": 4, "outputTokens": 2, "costUsd": 0.12}, native.call_usage("claude", stdout, 7))
        self.assertEqual({"durationMs": 7}, native.call_usage("copilot", stdout, 7))
        self.assertEqual({"durationMs": 7}, native.call_usage("claude", directory / "missing", 7))

    def test_invoke_sums_reported_calls_and_ignores_failed_or_malformed_ones(self):
        from unittest.mock import patch
        import subprocess
        conn = {"provider": "codex", "secret": SECRET, "endpoint": None}
        replies = [{"reply": "a", "usage": {"durationMs": 1000, "inputTokens": 100, "outputTokens": 5}},
                   {"reply": "b", "usage": {"durationMs": 2000, "inputTokens": 50, "costUsd": 0.5}},
                   {"reply": "c", "usage": "junk"}, {"error": "failed"}]
        for reply in replies:
            call = subprocess.CompletedProcess([], 0, json.dumps(reply).encode())
            with patch("roles.subprocess.run", return_value=call), patch("roles.endpoint_for", return_value=None):
                try:
                    roles.invoke("codex", conn, "p", [])
                except roles.JobError:
                    pass
        self.assertEqual({"calls": 2, "durationMs": 3000, "inputTokens": 150, "outputTokens": 5, "costUsd": 0.5}, roles.model_usage())
        roles.MODEL_CALLS.clear()
        self.assertIsNone(roles.model_usage())
        import job
        roles.record_call({"durationMs": 5})
        for node, expected in (({"type": "coder", "config": {}}, True), ({"type": "reviewer", "config": {}}, True),
                               ({"type": "coder", "config": {"execution": "agent"}}, False), ({"type": "council", "config": {}}, False)):
            result = {"status": "succeeded", "output": {}}
            job.add_model_usage({"node": node}, result)
            self.assertEqual(expected, "modelUsage" in result["output"], node)


if __name__ == "__main__":
    unittest.main()
