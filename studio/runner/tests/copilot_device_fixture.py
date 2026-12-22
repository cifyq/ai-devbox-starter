"""Actual bundled Copilot login and revocation against a private TLS fixture."""

import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, "/opt/studio")

import account_login
from common import JobError, MissingConnection, redact, redaction_values
import native


TOKEN = "gho_studioLocalFixtureTokenUnusedAnywhere123"
ROTATED = "gho_studioLocalFixtureRotatedTokenUnused123"
USER = {"login": "fixtureuser", "id": 102, "type": "User", "site_admin": False, "node_id": "fixture"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def call(self):
        state = self.server.state
        state["routes"].append(self.path)
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        result = {}
        status = 200
        if self.path == "/login/device/code":
            result = {"device_code": "fixture-device", "user_code": "ABCD-EFGH",
                      "verification_uri": "https://github.com/login/device", "expires_in": 120, "interval": 1}
        elif self.path == "/login/oauth/access_token":
            result = {"access_token": TOKEN, "token_type": "bearer", "scope": "read:user"}
        elif state["revoked"] and not (state.get("model_only") and self.path == "/copilot_internal/user"):
            status, result = 401, {"message": "Bad credentials"}
        elif self.path in ("/user", "/copilot_internal/user"):
            result = USER
        if self.path == "/user":
            state["authorization"] = self.headers.get("Authorization")
        data = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = call


def exercise(base):
    cert, key = base / "fixture.crt", base / "fixture.key"
    subprocess.run(["openssl", "req", "-nodes", "-new", "-x509", "-newkey", "rsa:2048", "-days", "1",
                    "-keyout", str(key), "-out", str(cert), "-subj", "/CN=github.com",
                    "-addext", "subjectAltName=DNS:github.com,DNS:api.github.com,DNS:api.githubcopilot.com"],
                   capture_output=True, check=True, timeout=15)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    tls = {"NODE_EXTRA_CA_CERTS": str(cert), "SSL_CERT_FILE": str(cert)}
    with ThreadingHTTPServer(("127.0.0.1", 443), Handler) as server:
        server.state = {"routes": [], "revoked": False}
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            test_login_and_revoke(base, server.state, tls)
        finally:
            server.shutdown()
            worker.join()


def test_login_and_revoke(base, state, tls):
    key = "08ad5fc3-68ba-4ee1-9691-8f80352b51a9"
    storage = base / key
    storage.mkdir()
    original_cli = account_login.copilot_login
    cli = lambda home, env, deadline: original_cli(home, env | tls, deadline)
    with (patch.object(account_login, "ACCOUNT_STORAGE", storage),
          patch.object(account_login, "copilot_login", cli),
          patch.object(account_login, "report") as report):
        account_login.login("copilot")
    assert report.call_args_list[-1].args == ({"status": "connected"},)
    assert len(report.call_args_list) == 2
    assert TOKEN not in repr(report.call_args_list)

    _, original = account_login.verified_credential("copilot", storage)
    assert len(original["authTokens"]) == 2
    assert original["lastLoggedInUser"] == {"host": "https://github.com", "login": "fixtureuser"}
    assert (storage / "config.json").stat().st_mode & 0o777 == 0o600
    assert {file.name for file in storage.iterdir()} == {"config.json", ".studio-linked"}
    turn = base / "turn"
    (turn / ".copilot").mkdir(parents=True)
    rotated = {**original, "authTokens": {slot: {"token": ROTATED} for slot in original["authTokens"]}}
    (turn / ".copilot" / "config.json").write_text("// native preamble\n// comments\n" + json.dumps(rotated))
    native.persist_copilot_refresh(storage, turn, original)
    _, refreshed = account_login.verified_credential("copilot", storage)
    assert refreshed == rotated
    sensitive = redaction_values([{"secret": secret} for secret in
                                  account_login.account_secrets("copilot", original) +
                                  account_login.account_secrets("copilot", refreshed)])
    assert redact("https://github.com/example/app " + TOKEN + " " + ROTATED, sensitive) == (
        "https://github.com/example/app [redacted] [redacted]")
    switched = {"lastLoggedInUser": {"host": "https://github.com", "login": "otheruser"},
                "loggedInUsers": [{"host": "https://github.com", "login": "otheruser"}],
                "authTokens": {"https://github.com:otheruser:github": {"token": TOKEN}}}
    (turn / ".copilot" / "config.json").write_text(json.dumps(switched))
    try:
        native.persist_copilot_refresh(storage, turn, refreshed)
    except JobError:
        assert account_login.verified_credential("copilot", storage)[1] == refreshed
    else:
        raise AssertionError("A different Copilot identity must never replace a bound account.")

    payload = {"connection": {"id": key, "secret": key, "scope": "personal", "provider": "copilot",
                              "authMode": "device", "endpoint": None},
               "prompt": "Reply OK", "model": "gpt-4.1", "timeout": 18}
    with patch.object(native, "ACCOUNT_MOUNTS", base):
        for revoked, model_only, expected in ((False, False, JobError), (True, True, MissingConnection),
                                              (True, False, MissingConnection)):
            state["revoked"] = revoked
            state["model_only"] = model_only
            state["routes"].clear()
            with patch.dict(os.environ, tls):
                try:
                    native.native_turn("copilot", payload)
                except JobError as exc:
                    assert type(exc) is expected, type(exc)
                else:
                    raise AssertionError("The fixture does not serve any models.")
            os.chdir(base)
            assert state["routes"].count("/user") == 1, state["routes"]
            assert state["authorization"] == "Bearer " + ROTATED
    print("PASS native approved Copilot login, private normalized storage, rotation, redaction and confirmed HTTP 401.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        exercise(Path(directory))
