"""Origin-bound HTTP, API model and Git pull request connectors."""

import base64
import hashlib
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from contracts import tracker_task_key, validate_review_override
import project_context
import repository
from common import (
    ARTIFACT_LIMIT, JobError, MissingConnection, artifact, azure_git_parts, github_issue_reference, object_value, origin,
    outcome, string_value,
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


NO_BODY = object()
DEFAULT_PULL_REQUEST_TITLE = "Studio workflow changes"


def jira_title(key, title):
    if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(key)}(?![A-Za-z0-9_-])", title):
        return title
    return f"{key}: {title}"[:200]


def jira_body(key, body):
    return f"Jira: {key}\n\n{body}"


def http_response(url, method="GET", headers=None, body=NO_BODY, timeout=45):
    origin(url)
    headers = {"User-Agent": "Devbox-Studio", **(headers or {})}
    if body is not NO_BODY:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    else:
        body = None
    request = Request(url, data=body, headers=headers, method=method)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as response_error:
            response = response_error
        with response:
            data = response.read(ARTIFACT_LIMIT + 1)
            if len(data) > ARTIFACT_LIMIT:
                raise JobError("The HTTP response exceeds the configured output size.")
            return response.code, response.headers, data
    except (OSError, URLError):
        raise JobError("The HTTP request failed before returning a response.") from None


def query(url, method="GET", headers=None, body=NO_BODY, timeout=45):
    status, response_headers, data = http_response(url, method, headers, body, timeout)
    return status, response_headers.get_content_type(), data


def json_request(url, method="GET", headers=None, body=NO_BODY, accepted=(200,), timeout=45):
    code, _, data = query(url, method, headers, body, timeout=timeout)
    if code in (401, 403):
        raise MissingConnection(f"The selected connection was rejected with HTTP {code}.")
    if code not in accepted:
        raise JobError(f"The selected service returned HTTP {code}.")
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        raise JobError("The selected service returned invalid JSON.") from None


def endpoint_for(conn, http_origins):
    endpoint = conn.get("endpoint")
    if endpoint is None:
        return None
    if origin(endpoint) not in http_origins or urlsplit(endpoint).query:
        raise JobError("The connection endpoint is outside the administrator HTTP allowlist.")
    return endpoint.rstrip("/")


def http_node(payload):
    config = payload["node"]["config"]
    url = string_value(config.get("url"), "HTTP URL", 4096)
    target = origin(url)
    if target not in payload["httpOrigins"]:
        raise JobError("This HTTP origin is outside the administrator allowlist.")
    conn = next(iter(payload["connections"]), None)
    headers = {}
    if conn:
        bound = endpoint_for(conn, payload["httpOrigins"])
        if not bound or origin(bound) != target:
            raise JobError("The HTTP connection is bound to a different origin.")
        headers["Authorization"] = "Bearer " + conn["secret"]
    method = config.get("method", "GET")
    if method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        raise JobError("Unsupported HTTP method.")
    expected = config.get("expectedStatus")
    if expected is not None and (type(expected) is not int or not 100 <= expected <= 599):
        raise JobError("Expected HTTP status must be an integer from 100 to 599.")
    code, content_type, raw = query(url, method, headers, config.get("body", NO_BODY))
    success = code == expected if expected is not None else 200 <= code < 300
    if conn and code in (401, 403) and not success:
        raise MissingConnection(f"The HTTP connection was rejected with HTTP {code}.")
    if content_type == "application/json" or content_type.endswith("+json"):
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            body = raw.decode(errors="replace")
    else:
        body = raw.decode(errors="replace")
    return outcome("succeeded" if success else "failed", f"{method} returned HTTP {code}.",
                   httpStatus=code, contentType=content_type, body=body)


def api_chat(payload):
    config = payload["node"]["config"]
    conn = payload["connections"][0]
    endpoint = endpoint_for(conn, payload["httpOrigins"])
    model = string_value(config.get("model"), "API model", 160)
    prompt = string_value(config.get("prompt"), "API prompt")
    if payload.get("input") is not None:
        prompt += "\n\nWorkflow input:\n" + json.dumps(payload["input"], ensure_ascii=False)[:24_000]
    block = project_context.assemble(payload, None, "agent")["block"]
    if block:
        prompt += "\n\n" + block
    data = {"model": model, "messages": [{"role": "user", "content": prompt}]}
    headers = {"Authorization": "Bearer " + conn["secret"]}
    if conn["provider"] == "openai":
        base = endpoint or "https://api.openai.com/v1"
        response = json_request(base + "/chat/completions", "POST", headers, data, timeout=None)
        try:
            reply = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise JobError("The OpenAI-compatible API returned no answer.") from None
    else:
        base = endpoint or "https://api.anthropic.com/v1"
        data["max_tokens"] = 4096
        headers = {"X-Api-Key": conn["secret"], "anthropic-version": "2023-06-01"}
        response = json_request(base + "/messages", "POST", headers, data, timeout=None)
        try:
            reply = "\n".join(item["text"] for item in response["content"] if item["type"] == "text")
        except (KeyError, TypeError):
            raise JobError("The Anthropic API returned no answer.") from None
    if not isinstance(reply, str) or not reply.strip():
        raise JobError("The selected API model returned no answer.")
    return outcome("succeeded", f"{conn['provider']} completed the model request.", [artifact("text", "model-response.txt", reply)],
                   provider=conn["provider"], model=model, text=reply)


def checked_path(path, count):
    pieces = path.strip("/").removesuffix(".git").split("/")
    if len(pieces) != count or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in pieces):
        raise JobError("The registered remote does not match the expected repository URL structure.")
    return pieces


def github_request(source, revision, imported, conn, branch, title, body, base, draft, *, issue=None):
    remote_origin = origin(source["location"])
    if issue is None:
        owner, repo = checked_path(urlsplit(source["location"]).path, 2)
    else:
        owner, repo, number = github_issue_reference(issue, source)
        if title is None:
            title = f"{DEFAULT_PULL_REQUEST_TITLE} for #{number}"
        body = f"Closes #{number}\n\n{body}"
    git_api = "https://api.github.com" if remote_origin == "https://github.com" else remote_origin + "/api/v3"
    api = f"{git_api}/repos/{owner}/{repo}"
    headers = {"Authorization": "Bearer " + conn["secret"], "Accept": "application/vnd.github+json"}
    if not base:
        base = json_request(api, headers=headers).get("default_branch")
    validate_branch(base)
    repository.verify_remote_base(source, base, imported, conn)
    repository.published_branch(source, revision, branch, conn)
    search = urlencode({"state": "open", "head": f"{owner}:{branch}", "base": base})
    existing = json_request(f"{api}/pulls?{search}", headers=headers)
    if not isinstance(existing, list):
        raise JobError("GitHub returned invalid pull request data.")
    repository.verify_remote_base(source, base, imported, conn)
    pull = existing[0] if existing else json_request(api + "/pulls", "POST", headers, {
        "head": branch, "base": base, "title": title, "body": body, "draft": draft,
    }, accepted=(201,))
    if not isinstance(pull, dict) or type(pull.get("number")) is not int:
        raise JobError("GitHub returned an invalid pull request identifier.")
    return f"{remote_origin}/{owner}/{repo}/pull/{pull['number']}"


def azure_authorization(conn):
    if conn.get("authMode") == "oauth":
        return {"Authorization": "Bearer " + conn["secret"]}
    auth = base64.b64encode(f":{conn['secret']}".encode()).decode()
    return {"Authorization": "Basic " + auth}


def azure_request(source, revision, imported, conn, branch, title, body, base, draft):
    org, project, _, repo = azure_git_parts(source["location"])
    if conn.get("authMode") != "oauth":
        repo = repo.removesuffix(".git")
    api = f"https://dev.azure.com/{org}/{project}/_apis/git/repositories/{repo}"
    headers = azure_authorization(conn)
    if not base:
        base = json_request(api + "?api-version=7.1", headers=headers).get("defaultBranch", "").removeprefix("refs/heads/")
    validate_branch(base)
    repository.verify_remote_base(source, base, imported, conn)
    repository.published_branch(source, revision, branch, conn)
    source_ref, target_ref = f"refs/heads/{branch}", f"refs/heads/{base}"
    search = urlencode({"api-version": "7.1", "searchCriteria.status": "active",
                        "searchCriteria.sourceRefName": source_ref, "searchCriteria.targetRefName": target_ref})
    existing = json_request(f"{api}/pullrequests?{search}", headers=headers).get("value", [])
    repository.verify_remote_base(source, base, imported, conn)
    pull = existing[0] if existing else json_request(api + "/pullrequests?api-version=7.1", "POST", headers, {
        "sourceRefName": source_ref, "targetRefName": target_ref, "title": title, "description": body, "isDraft": draft,
    }, accepted=(200, 201))
    if not isinstance(pull, dict) or type(pull.get("pullRequestId")) is not int:
        raise JobError("Azure DevOps returned an invalid pull request identifier.")
    return f"https://dev.azure.com/{org}/{project}/_git/{repo}/pullrequest/{pull['pullRequestId']}"


def validate_branch(value):
    string_value(value, "Pull request base branch", 256)
    repository.git("check-ref-format", f"refs/heads/{value}", message="The pull request base branch is invalid.")


SKIP_NOTE = " The project owner chose to skip the reviewer's findings."


def deliver(payload):
    config = payload["node"]["config"]
    mode = config.get("mode", "diff")
    if mode not in ("diff", "approved-pr", "draft-pr", "merge-pr"):
        raise JobError("Choose diff, approved-pr, draft-pr or merge-pr delivery.")
    if mode == "merge-pr":
        from merge_delivery import merge_delivery
        return merge_delivery(payload)
    if "trackerTask" in payload:
        if "githubIssue" in payload:
            raise JobError("A pull request cannot link both a GitHub issue and a tracker task.")
        tracker_task_key(payload["trackerTask"])
    revision, base_revision = repository.snapshot(), repository.snapshot(repository.BASE)
    if revision == base_revision:
        raise JobError("The run has no changes to deliver.")
    override = payload.get("reviewOverride")
    if override is not None:
        validate_review_override(override)
    overridden = override is not None and override["snapshot"] == revision
    if not (overridden or repository.has_review(revision)):
        raise JobError("A completed independent review is required for this exact snapshot.")
    used = {"reviewOverride": {k: override[k] for k in ("reviewerId", "decision", "actorId")}} if overridden and not repository.has_review(revision) else {}
    note = SKIP_NOTE if used else ""
    if not repository.has_passing_tests(revision):
        raise JobError("Passing test evidence is required for this exact snapshot.")
    patch = artifact("diff", "studio.patch", repository.diff(base_revision, revision))
    if mode == "diff":
        return outcome("succeeded", "Exported the reviewed Git diff." + note, [patch], snapshot=revision, **used)
    source = payload["source"]
    if source["kind"] != "git":
        raise JobError("Pull request delivery requires a registered HTTPS Git repository.")
    if mode == "approved-pr" and not payload.get("approved"):
        return outcome("waiting_approval", "Approve the reviewed snapshot to publish its pull request." + note,
                       [patch], snapshot=revision, **used)
    conn = payload["connections"][0]
    repository.credential_environment(source["location"], conn)
    base = config.get("base")
    if base:
        validate_branch(base)
    title = string_value(config["title"], "Pull request title", 200) if "title" in config else None
    body = string_value(config.get("body", f"Reviewed Studio snapshot `{revision}`."), "Pull request body")
    branch = "studio/" + hashlib.sha256(payload["runId"].encode()).hexdigest()[:24]
    draft = mode == "draft-pr"
    if "trackerTask" in payload:
        if "githubIssue" in payload:
            raise JobError("A pull request cannot link both a GitHub issue and a tracker task.")
        key = tracker_task_key(payload["trackerTask"])
        title = jira_title(key, title or DEFAULT_PULL_REQUEST_TITLE)
        body = jira_body(key, body)
    if draft and "githubIssue" in payload:
        if conn["provider"] != "github":
            raise JobError("The GitHub issue requires a github.com pull request destination.")
        issue = object_value(payload["githubIssue"], "GitHub issue")
        url = github_request(source, revision, base_revision, conn, branch, title, body, base, draft, issue=issue)
    else:
        create = azure_request if conn["provider"] == "azure-devops" else github_request
        url = create(source, revision, base_revision, conn, branch, title or DEFAULT_PULL_REQUEST_TITLE, body, base, draft)
    return outcome("succeeded", "Published the reviewed pull request." + note, [patch, artifact("link", "pull-request", url)],
                   snapshot=revision, pullRequestUrl=url, draft=draft, **used)
