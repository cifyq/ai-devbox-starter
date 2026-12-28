"""Runs inside the real studio-job image (no network): the real codex under the agent argv/environment of
agent_job.default_launch, against a loopback mock Responses server. Prints one JSON line with the tools offered to
the model, the command and patch results, and codex's stderr. Used by the real-codex-tools case of run.py."""

import json
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path[:0] = ["/opt/studio", "/usr/local/share/devbox-agent-toolkit"]
import agent_cli  # noqa: E402
import agent_job  # noqa: E402

REQUESTS = []
REPORT = json.dumps({"summary": "done", "unsupported": [], "notImplemented": None, "noCodeChange": None,
                     "referenceBranch": None, "testsRun": []})
PATCH = "*** Begin Patch\n*** Add File: probe_patch.txt\n+patched\n*** End Patch\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        REQUESTS.append(sorted(str(tool.get("name") or tool.get("type")) for tool in body.get("tools", [])))
        number = len(REQUESTS)
        item = None
        if number == 1:
            item = {"type": "function_call", "call_id": "c1", "name": "exec_command",
                    "arguments": json.dumps({"cmd": "echo shell-ran > probe_shell.txt"})}
        elif number == 2:
            item = {"type": "custom_tool_call", "call_id": "c2", "name": "apply_patch", "input": PATCH}
        events = [{"type": "response.created", "response": {"id": f"r{number}"}}]
        if item:
            events.append({"type": "response.output_item.done", "item": dict(item, id=f"i{number}")})
        else:
            events.append({"type": "response.output_item.done", "item": {
                "type": "message", "role": "assistant", "id": f"m{number}",
                "content": [{"type": "output_text", "text": REPORT}]}})
        events.append({"type": "response.completed", "response": {"id": f"r{number}", "usage": {
            "input_tokens": 1, "input_tokens_details": None, "output_tokens": 1, "output_tokens_details": None,
            "total_tokens": 2}}})
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()


server = HTTPServer(("127.0.0.1", 9933), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
work = Path(tempfile.mkdtemp(prefix="studio-agent-"))
home, checkout = work / "home", work / "checkout"
for name in ("", "tmp", ".config", ".cache"):
    (home / name).mkdir(mode=0o700)
checkout.mkdir()
subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
(work / "schema.json").write_text(json.dumps(agent_cli.REPORT_SCHEMA))
ctx = {"cli": "codex", "connection": {"provider": "codex", "secret": "sk-probe", "endpoint": "http://127.0.0.1:9933/v1"},
       "model": "gpt-5.5", "home": home, "checkout": checkout, "schema": work / "schema.json",
       "last_message": work / "last.txt", "budget": 1, "scratch": work, "proxy": None}
argv, env, _ = agent_job.default_launch(ctx)
run = subprocess.run(argv, env=env, cwd=checkout, input="make files", capture_output=True, text=True, timeout=120)
files = {path.name: path.read_text() for path in checkout.iterdir() if path.name.startswith("probe_")}
# The agent's own toolchain, offline: dotnet resolves from PATH, lists its SDKs and builds a project with no packages.
project = work / "tiny"
project.mkdir()
(project / "tiny.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
                                     "<TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>")
(project / "Program.cs").write_text('System.Console.WriteLine("tiny");')
dotnet = {}
for key, command in (("sdks", ["dotnet", "--list-sdks"]), ("build", ["dotnet", "build", "--nologo", "-v", "q"])):
    call = subprocess.run(command, env=env, cwd=project, capture_output=True, text=True, timeout=240)
    dotnet[key] = {"exit": call.returncode, "stdout": call.stdout[-600:], "stderr": call.stderr[-600:]}
call = subprocess.run(["cargo", "--version"], env=env, cwd=project, capture_output=True, text=True, timeout=60)
cargo = {"exit": call.returncode, "stdout": call.stdout[-200:], "stderr": call.stderr[-400:]}
ps = subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True).stdout.splitlines()
lingering = [line[:200] for line in ps if "dotnet" in line or "VBCSCompiler" in line or "MSBuild" in line]
print(json.dumps({"cargo": cargo, "lingering": lingering, "dotnet": dotnet, "exit": run.returncode, "stderr": run.stderr[-800:], "requests": REQUESTS, "files": files,
                  "stdout": run.stdout[-200_000:]}))
