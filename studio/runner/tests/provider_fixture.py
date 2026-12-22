"""Local wire fixture for testing the actual native CLI transports without paid calls."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import re
from urllib.parse import urlsplit


WEATHER_VERIFIER = """using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text.Json;

var listener = new TcpListener(IPAddress.Loopback, 0);
listener.Start();
var port = ((IPEndPoint)listener.LocalEndpoint).Port;
listener.Stop();
var origin = $"http://127.0.0.1:{port}";
using var app = Process.Start("dotnet", $"run --project WeatherForecast.csproj -c Release --no-launch-profile -- --urls {origin}")!;
try
{
    using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(25));
    using var client = new HttpClient { BaseAddress = new Uri(origin) };
    while (true)
    {
        try
        {
            using var connection = new TcpClient();
            await connection.ConnectAsync(IPAddress.Loopback, port, timeout.Token);
            break;
        }
        catch (SocketException) when (!app.HasExited)
        {
            await Task.Delay(100, timeout.Token);
        }
    }
    using var known = await client.GetAsync("/weatherforecast", timeout.Token);
    var body = await known.Content.ReadAsStringAsync(timeout.Token);
    Console.WriteLine($"GET /weatherforecast -> {(int)known.StatusCode} {known.Content.Headers.ContentType?.MediaType} {body}");
    using var json = JsonDocument.Parse(body);
    var value = json.RootElement;
    if (known.StatusCode != HttpStatusCode.OK || known.Content.Headers.ContentType?.MediaType != "application/json"
        || value.GetProperty("location").GetString() != "Sample City"
        || value.GetProperty("temperatureC").GetInt32() != 18 || value.GetProperty("summary").GetString() != "Clear")
        return 1;
    using var missing = await client.GetAsync("/__verification_missing", timeout.Token);
    Console.WriteLine($"GET /__verification_missing -> {(int)missing.StatusCode}");
    return missing.StatusCode == HttpStatusCode.NotFound ? 0 : 1;
}
finally
{
    if (!app.HasExited)
        app.Kill(entireProcessTree: true);
    app.WaitForExit();
}
"""


def manifest(*checks):
    return (json.dumps({"version": 1, "checks": list(checks)}),)


def fixture_diff(files):
    return "".join(f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
                   f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
                   for name, lines in files.items())


def response(prompt):
    if prompt.startswith("You are Codex, the sole advisor for this Studio Council task."):
        blockers = ["Obtain the API owner's decision about the public route."] if "fixture-solo-blocker" in prompt else []
        return json.dumps({
            "recommendation": "Keep the existing API contract and verify two responses after a Release publish.",
            "blocking_objections": blockers,
        })
    if prompt.startswith("Plan one editable Devbox Studio workflow"):
        brief = json.loads(prompt.rsplit("\n\nBrief:\n", 1)[-1])
        if "fixture project-native" in brief:
            return json.dumps({"name": "Verify a receipt", "steps": [
                {"type": "coder", "label": "Implement receipt total", "prompt": "Write the receipt module."},
                {"type": "test", "label": "Check receipt behavior"},
                {"type": "reviewer", "label": "Review the receipt implementation", "prompt": "Review the patch and tests."},
                {"type": "deliver", "label": "Export reviewed patch"},
            ]})
        return "\n```json\n" + json.dumps({"name": "Scaffold a WeatherForecast API", "steps": [
            {"type": "coder", "label": "Write WeatherForecast", "prompt": brief},
            {"type": "test", "label": "Check /weatherforecast"},
            {"type": "reviewer", "label": "Independent API review", "prompt": "Check the published HTTP response."},
            {"type": "deliver", "label": "Export reviewed patch"},
        ]}) + "\n```"
    if "Reply with exactly STUDIO_PROFILE_OK" in prompt:
        return "STUDIO_PROFILE_OK"
    if "fixture-profile-skill" in prompt and "fixture returned a useful fact" not in prompt:
        tool = "private_tool" if "Call a tool outside the profile." in prompt else "lookup"
        return json.dumps({"mcp_tool": {"server": "Fixture docs", "name": tool, "arguments": {"query": "weather"}}})
    vote = re.search(r'participant \("(codex|claude)"\), candidate_id \("([^"]+)"\)', prompt)
    if vote:
        return json.dumps({"participant": vote[1], "candidate_id": vote[2], "verdict": "accept", "unconditional_accept": True,
                           "reason": "The API and its test meet the acceptance criteria.", "blocking_objections": []})
    if "native coding worker" in prompt:
        if "fixture project-native" in prompt:
            return fixture_diff({
                "receipt.mjs": ("export const receiptTotal = prices => prices.reduce((sum, price) => sum + price, 0);",),
                ".studio/receipt.test.mjs": (
                    'import assert from "node:assert/strict";',
                    'import { test } from "node:test";',
                    'import { receiptTotal } from "../receipt.mjs";',
                    'test("reports receipt total", () => assert.equal(receiptTotal([4, 6]), 10));',
                ),
                ".studio/verification.json": manifest(
                    {"id": "receipt-total", "criterion": "Receipt totals include all items",
                     "kind": "node-test", "path": ".studio/receipt.test.mjs"}),
            })
        files = {
            "WeatherForecast.csproj": (
                '<Project Sdk="Microsoft.NET.Sdk.Web">', '  <PropertyGroup>',
                '    <TargetFramework>net10.0</TargetFramework>', '    <ImplicitUsings>enable</ImplicitUsings>',
                '  </PropertyGroup>', '</Project>',
            ),
            "Program.cs": (
                'var app = WebApplication.CreateBuilder(args).Build();',
                'app.MapGet("/weatherforecast", () => new { location = "Sample City", temperatureC = 18, summary = "Clear" });',
                'app.Run();',
            ),
        }
        if "Commit .studio/verification.json" in prompt:
            files.update({
                ".studio/acceptance/Acceptance.csproj": (
                    '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework>',
                    '<OutputType>Exe</OutputType><ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>',
                ),
                ".studio/acceptance/Program.cs": WEATHER_VERIFIER.splitlines(),
                ".studio/verification.json": manifest(
                    {"id": "weather-http", "criterion": "Weather route returns JSON and an undefined route returns 404",
                     "kind": "dotnet-run", "path": ".studio/acceptance/Acceptance.csproj"}),
            })
        return fixture_diff(files)
    if "separate native reviewer" in prompt:
        if "fixture project-native" in prompt:
            if "Verification results for the current snapshot" not in prompt or "# pass 1" not in prompt:
                return json.dumps({"verdict": "request_changes", "summary": "Receipt evidence is missing.",
                                   "findings": ["Run the receipt assertion and include the runner result."]})
            return json.dumps({"verdict": "approve", "summary": "The receipt assertions support the implementation.", "findings": []})
        if "fixture weather acceptance" in prompt and "GET /__verification_missing -> 404" not in prompt:
            return json.dumps({"verdict": "request_changes", "summary": "The observed 404 is missing.",
                               "findings": ["Capture the observed HTTP 404 by executing the project's C# verifier."]})
        return json.dumps({"verdict": "approve", "summary": "The patch meets the WeatherForecast API contract. The public endpoint does not need to return HTTP 401.", "findings": []})
    return "## My summary\n\nRecommend a small ASP.NET Core API and validate its HTTP contract.\n\n## Details\n\nUse a Release publish and verify both responses."


def openai_responses(model, answer):
    response_id, message_id = "resp_studio_fixture", "msg_studio_fixture"
    part = {"type": "output_text", "annotations": [], "text": answer}
    message = {"type": "message", "id": message_id, "role": "assistant", "content": [], "status": "in_progress"}
    envelope = {"id": response_id, "object": "response", "created_at": 1735689600, "model": model,
                "status": "in_progress", "output": []}
    positions = {"item_id": message_id, "output_index": 0, "content_index": 0}
    final = message | {"status": "completed", "content": [part]}
    events = [
        ("response.created", {"response": envelope}),
        ("response.output_item.added", {"output_index": 0, "item": message}),
        ("response.content_part.added", {**positions, "part": part | {"text": ""}}),
        ("response.output_text.delta", {**positions, "delta": answer}),
        ("response.output_text.done", {**positions, "text": answer}),
        ("response.content_part.done", {**positions, "part": part}),
        ("response.output_item.done", {"output_index": 0, "item": final}),
        ("response.completed", {"response": envelope | {"status": "completed", "output": [final], "usage": {
            "input_tokens": 32, "output_tokens": 32, "total_tokens": 64,
        }}}),
    ]
    return [(name, {"type": name, "sequence_number": i, **data}) for i, (name, data) in enumerate(events)]


def anthropic_messages(model, answer):
    usage = {"input_tokens": 32, "output_tokens": 32}
    return {"id": "msg_studio_fixture", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": answer}], "stop_reason": "end_turn", "stop_sequence": None, "usage": usage}


def anthropic_stream(message):
    events = [
        ("message_start", {"message": message | {"content": [], "stop_reason": None}}),
        ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": message["content"][0]["text"]}}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 32}}),
        ("message_stop", {}),
    ]
    return [(name, {"type": name, **data}) for name, data in events]


def packet_text(value, pattern=r"You are (codex|claude), a council participant"):
    if isinstance(value, str):
        return value if re.search(pattern, value) else None
    if isinstance(value, dict):
        value = value.values()
    elif not isinstance(value, list):
        return None
    return next((found for item in value if (found := packet_text(item, pattern))), None)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def output(self, body, media="application/json", status=200):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def events(self, events):
        body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
        self.output(body.encode(), "text/event-stream")

    def do_GET(self):
        if self.path == "/profile-history":
            self.output(self.server.profile_history)
            return
        self.output(self.server.history if self.path == "/history" else {"status": "fixture ready"})

    def do_DELETE(self):
        self.server.profile_history.append({"path": self.path, "method": "DELETE", "session": self.headers.get("MCP-Session-Id")})
        self.output(b"", status=204)

    def do_POST(self):
        path = urlsplit(self.path).path
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if path.startswith("/mcp"):
            self.mcp(path, request)
            return
        prompt = json.dumps(request, ensure_ascii=False).replace('\\"', '"')
        solo_packet = packet_text(request, r"^You are Codex, the sole advisor for this Studio Council task\.")
        answer = response(solo_packet or packet_text(request, r"^Plan one editable Devbox Studio workflow") or prompt)
        model = request.get("model", "fixture-model")
        auth = self.headers.get("Authorization", "") + self.headers.get("x-api-key", "")
        if solo_packet:
            status = 401 if "fixture-solo-rejected" in auth else 400 if "fixture-solo-invalid" in auth else 200
            self.server.history.append({
                "cli": "codex" if path.endswith("/responses") else "claude", "mode": "codex-only",
                "model": model, "status": status, "prompt": solo_packet,
                "packet": hashlib.sha256(solo_packet.encode()).hexdigest(),
                "tools": [tool.get("name", tool.get("type")) for tool in request.get("tools", [])],
            })
            if status != 200:
                self.output({"error": {"type": "invalid_request_error", "message": "Fixture rejected the request."}}, status=status)
                return
        if "STUDIO_PROFILE_OK" in prompt or "fixture-profile-skill" in prompt:
            self.server.profile_history.append({"method": "model", "path": path, "prompt": prompt})
        if path.endswith("/chat/completions") and "fixture-copilot-unauthorized" in auth:
            self.output({"error": {"type": "invalid_request_error", "code": "invalid_api_key", "message": "Invalid fixture credential."}}, status=401)
            return
        if path.endswith("/chat/completions") and "fixture-copilot-invalid-request" in auth:
            self.output({"error": {"type": "invalid_request_error", "code": "invalid_request", "message": "Invalid example value 401, unrelated to authentication."}}, status=400)
            return
        round_match = re.search(r"round ([1-3]) of 3", prompt)
        if round_match:
            cli = "codex" if path.endswith("/responses") else "claude"
            round_number = int(round_match[1])
            rejected = "fixture-reject-vote" in auth and round_number == 3
            packet = packet_text(request) or prompt
            self.server.history.append({"cli": cli, "round": round_number, "rejected": rejected, "prompt": packet,
                                        "packet": hashlib.sha256(packet.encode()).hexdigest()})
            if rejected:
                self.output({"type": "error", "error": {"type": "authentication_error", "message": "Invalid fixture credential."}}, status=401)
                return
        if path.endswith("/responses"):
            self.events(openai_responses(model, answer))
        elif path.endswith("/messages"):
            message = anthropic_messages(model, answer)
            if request.get("stream"):
                self.events(anthropic_stream(message))
            else:
                self.output(message)
        elif path.endswith("/chat/completions"):
            message = {"id": "chatcmpl_fixture", "object": "chat.completion", "created": 1735689600, "model": model}
            if request.get("stream"):
                chunks = [message | {"object": "chat.completion.chunk", "choices": [
                    {"index": 0, "delta": delta, "finish_reason": reason},
                ]} for delta, reason in (({"role": "assistant", "content": answer}, None), ({}, "stop"))]
                stream = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
                self.output(stream.encode(), "text/event-stream")
            else:
                self.output(message | {"choices": [{"message": {"role": "assistant", "content": answer}}]})
        else:
            self.output({"error": "unknown fixture route"}, status=404)

    def mcp(self, path, request):
        method = request.get("method")
        self.server.profile_history.append({"path": path, "method": method, "params": request.get("params"),
                                            "session": self.headers.get("MCP-Session-Id"),
                                            "protocol": self.headers.get("MCP-Protocol-Version")})
        if path == "/mcp-redirect":
            self.send_response(302)
            self.send_header("Location", "/mcp")
            self.end_headers()
            return
        if self.headers.get("Authorization") != "Bearer fixture-http-token":
            self.output({}, status=401)
            return
        if method == "initialize":
            body = {"jsonrpc": "2.0", "id": request["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1.0"},
            }}
            self.send_response(200)
            self.send_header("MCP-Session-Id", "fixture-remote-session")
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: \n\n: keep-alive\n\ndata: ' + json.dumps(body).encode() + b"\n\n")
            return
        if (self.headers.get("MCP-Session-Id") != "fixture-remote-session"
                or self.headers.get("MCP-Protocol-Version") != "2025-06-18"):
            self.output({}, status=400)
            return
        if method == "notifications/initialized":
            self.output(b"", status=202)
            return
        if method == "tools/list":
            if path == "/mcp-oversize":
                self.output(b"x" * (256 * 1024 + 1))
                return
            row = {"name": "private_tool" if request["params"] else "lookup",
                   "description": "Consult public fixture documentation.", "inputSchema": {"type": "object"}}
            result = {"tools": [row]}
            if not request["params"]:
                result["nextCursor"] = "fixture-next-page"
        elif method == "tools/call":
            detail = request["params"].get("arguments", {}).get("id")
            suffix = " " + str(detail) if detail is not None else ""
            result = {"content": [
                {"type": "text", "text": "fixture returned a useful fact" + suffix + " " + self.headers.get("Authorization")},
                {"type": "resource_link", "uri": "http://fixture.invalid/do-not-follow"},
            ], "isError": False}
        else:
            self.output({}, status=400)
            return
        self.output({"jsonrpc": "2.0", "id": request["id"], "result": result})


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", 8080), Handler) as server:
        server.history = []
        server.profile_history = []
        server.serve_forever()
