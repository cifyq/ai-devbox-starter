"""Bounded checks against a registered staging origin, without provider credentials."""

import json
import subprocess
from urllib.parse import urlsplit

from common import ARTIFACT_LIMIT, SNAPSHOT_ID, JobError, artifact, json_line, origin, outcome
from connectors import http_response


SCREENSHOT_LIMIT = 24 * 1024


def route(root, path):
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "\\" in path:
        raise JobError("A staging check must use an origin-relative path.")
    url = urlsplit(root)
    return f"{url.scheme}://{url.netloc}{path}"


def verify_http(identifier, url, definition, expected_revision):
    method = definition.get("method", "GET")
    if method not in ("GET", "HEAD", "OPTIONS"):
        raise JobError("Staging HTTP checks support GET, HEAD and OPTIONS.")
    code, headers, body = http_response(url, method=method, timeout=8)
    attestations = headers.get_all("X-Commit-Sha", [])
    revision = attestations[0] if len(attestations) == 1 and SNAPSHOT_ID.fullmatch(attestations[0]) else None
    checks = {"id": identifier, "kind": "http", "method": method, "url": url, "status": code}
    expected = definition.get("status", 200)
    checks["expectedStatus"] = expected
    checks["passed"] = code == expected
    if expected_revision is not None:
        checks["expectedRevision"] = expected_revision
        checks["observedRevision"] = revision
        if revision != expected_revision:
            checks["passed"] = False
            checks["failureKind"] = "revision"
            return checks, revision
    if "bodyContains" in definition:
        observed = definition["bodyContains"] in body.decode("utf-8", errors="replace")
        checks["containsExpectedText"] = observed
        checks["passed"] &= observed
    if "json" in definition:
        try:
            observed = json.dumps(json.loads(body), sort_keys=True, allow_nan=False) == json.dumps(
                definition["json"], sort_keys=True, allow_nan=False)
        except (ValueError, UnicodeError):
            observed = False
        checks["matchesExpectedJson"] = observed
        checks["passed"] &= observed
    if not checks["passed"]:
        checks["failureKind"] = "assertion"
    return checks, revision


def verify_browser(url, checks, revision):
    try:
        result = subprocess.run(["node", "/opt/studio/staging-browser.cjs"], cwd="/tmp", timeout=75,
                                input=json_line({"origin": origin(url), "checks": checks, "revision": revision}),
                                capture_output=True, check=False)
        if result.returncode != 0 or len(result.stdout) > ARTIFACT_LIMIT + 32_000:
            raise JobError("The isolated browser did not return bounded evidence.")
        response = json.loads(result.stdout)
        if not isinstance(response.get("checks"), list) or len(response["checks"]) != len(checks):
            raise JobError("The isolated browser returned incomplete staging evidence.")
        screenshot = response.get("screenshot")
        if isinstance(screenshot, str) and 0 < len(screenshot) <= SCREENSHOT_LIMIT:
            return response["checks"], [artifact("image", "staging.jpg", screenshot)], False
        return response["checks"], [], bool(screenshot) or response.get("screenshotOmitted") is True
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        raise JobError("The isolated browser could not complete the staging checks.") from None


def verify_staging(payload):
    config = payload["node"]["config"]
    root = config["url"]
    target = origin(root)
    if target not in payload["httpOrigins"] or urlsplit(root).query:
        raise JobError("This staging origin is outside the administrator allowlist.")
    revision = config.get("revision")
    if revision is not None and (not isinstance(revision, str) or not SNAPSHOT_ID.fullmatch(revision)):
        raise JobError("A full staging revision is required.")
    baseline = {"status": config.get("expectedStatus", 200)}
    if "bodyContains" in config and not config.get("browser"):
        baseline["bodyContains"] = config["bodyContains"]
    check, actual_revision = verify_http("staging-origin", root, baseline, revision)
    checks, artifacts = [check], []
    screenshot_omitted = False
    if check["passed"]:
        for definition in config.get("checks", []):
            checks.append(verify_http(definition["id"], route(root, definition["path"]), definition, revision)[0])
        browser = []
        if config.get("browser"):
            browser.append({"id": "staging-page", "url": root, "steps": [], "status": baseline["status"],
                            **{key: config[key] for key in ("titleContains", "bodyContains") if key in config}})
        for definition in config.get("browserChecks", []):
            browser.append({**definition, "url": route(root, definition["path"])})
        if browser:
            try:
                pages, artifacts, screenshot_omitted = verify_browser(root, browser, revision)
                checks.extend(pages)
            except JobError as error:
                checks.append({"id": "browser", "kind": "browser", "passed": False, "failureKind": "infrastructure",
                               "detail": str(error)})
    passed = all(check.get("passed") is True for check in checks)
    return outcome("succeeded" if passed else "failed", f"Staging verified {sum(check.get('passed') is True for check in checks)} of "
                   f"{len(checks)} checks.", artifacts, checks=checks, revision=actual_revision,
                   **({"screenshotOmitted": True} if screenshot_omitted else {}))
