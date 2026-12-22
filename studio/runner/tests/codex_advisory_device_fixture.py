"""Exercise advisory credential handling inside a job with networking disabled."""

import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, "/opt/studio")

import native
import repository
from roles import council


SNAPSHOT_TOKEN = "studio-fixture-synthetic-snapshot-token"
ORIGINAL_TOKEN = "studio-fixture-synthetic-original-token"
ROTATED_TOKEN = "studio-fixture-synthetic-rotated-token"


def device(name, version):
    account = str(uuid4())
    return {"id": account, "secret": account, "name": name, "version": version, "scope": "personal",
            "provider": "codex", "authMode": "device", "endpoint": None}


def store_account(accounts, grant, token):
    volume = accounts / grant["id"]
    volume.mkdir(exist_ok=True)
    (volume / ".studio-linked").write_text("codex")
    (volume / "auth.json").write_text(json.dumps({"tokens": {"access_token": token}}))


def invoke(cli, connection, prompt, origins, model, **options):
    directory = Path.cwd()
    try:
        with patch.dict(os.environ):
            return native.native_turn(cli, {"connection": connection, "prompt": prompt, "model": model, **options})
    finally:
        os.chdir(directory)


def assert_private(state, result):
    assert "codex-advisory-packet.txt" not in json.dumps(result)
    for token in (SNAPSHOT_TOKEN, ORIGINAL_TOKEN, ROTATED_TOKEN):
        assert token not in json.dumps(result)
    for path in (state / "councils").rglob("*"):
        if path.is_file():
            assert path.name in {"codex-advisory-turn.json", "result.json"}
            for token in (SNAPSHOT_TOKEN, ORIGINAL_TOKEN, ROTATED_TOKEN):
                assert token not in path.read_text()


def exercise(state, accounts):
    name = "private-advisor"
    unavailable, selected = device(name, "unavailable"), device(name, "selected")
    store_account(accounts, selected, SNAPSHOT_TOKEN)
    payload = {"node": {"id": "missing-device", "config": {
        "mode": "codex-only", "prompt": "Review the selected documentation.", "files": ["README.md"],
        "connections": {"codex": name}}}, "connections": [unavailable], "previous": {}, "httpOrigins": []}
    with patch.object(native, "run_participant") as dispatch:
        waiting = council(payload)
        assert waiting["status"] == "waiting_connection", waiting
        assert waiting["output"]["aliases"] == [name]
        assert_private(state, waiting)
        assert council(payload) == waiting
        payload["connections"] = [selected]
        rejected = council(payload)
        assert rejected["status"] == "failed", rejected
        assert "selected device credential" in rejected["output"]["summary"], rejected
        assert "decision" not in rejected["output"]
        assert_private(state, rejected)
        dispatch.assert_not_called()

    # A model response can spell the original or refreshed token with JSON escapes.
    current = device(name, "rotating")
    payload["connections"] = [current]
    for index, token in enumerate((ORIGINAL_TOKEN, ROTATED_TOKEN)):
        payload["node"]["id"] = f"encoded-reply-{index}"
        store_account(accounts, current, ORIGINAL_TOKEN)

        def rotate_and_reply(cli, prompt, artifacts):
            store_account(accounts, current, ROTATED_TOKEN)
            reply = json.dumps({"recommendation": "Use the documented contract.", "blocking_objections": [token]})
            escaped = reply.replace(token, f"\\u{ord(token[0]):04x}{token[1:]}")
            assert token not in escaped
            return escaped

        with patch.object(native, "run_participant", side_effect=rotate_and_reply) as dispatch:
            rejected = council(payload)
            assert rejected["status"] == "failed", rejected
            assert "credential material" in rejected["output"]["summary"], rejected
            assert "decision" not in rejected["output"]
            assert_private(state, rejected)
            assert council(payload) == rejected
            dispatch.assert_called_once()


with tempfile.TemporaryDirectory() as temporary:
    work = Path(temporary)
    state, accounts = work / "state", work / "accounts"
    state.mkdir()
    accounts.mkdir()
    transfer = io.BytesIO()
    with tarfile.open(fileobj=transfer, mode="w") as archive:
        body = f"Documentation includes {SNAPSHOT_TOKEN}.\n".encode()
        member = tarfile.TarInfo("README.md")
        member.mode = 0o644
        member.size = len(body)
        archive.addfile(member, io.BytesIO(body))
    transfer.seek(0)
    with (
        patch.multiple(repository, STATE=state, BARE=state / "repository.git"),
        patch.object(native, "ACCOUNT_MOUNTS", accounts),
        patch("roles.invoke", side_effect=invoke),
    ):
        repository.capture_source({"source": {"kind": "local", "location": "fixture"}}, transfer, work)
        exercise(state, accounts)
