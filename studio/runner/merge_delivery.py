"""Publish one reviewed snapshot per PR and request provider-protected completion."""

from dataclasses import dataclass
import hashlib
import subprocess
import time
from urllib.parse import unquote, urlencode, urlsplit
from uuid import UUID

import repository
from common import JobError, SNAPSHOT_ID, artifact, azure_git_parts, origin, outcome, string_value
from contracts import validate_review_override
from connectors import (
    SKIP_NOTE, azure_authorization, checked_path, jira_body, jira_title, json_request, query, tracker_task_key, validate_branch,
)


@dataclass(frozen=True)
class Pull:
    number: int
    head: str
    base: str
    state: str
    armed: bool
    owned: bool
    live: bool
    provider_id: str | None = None
    conflict: bool = False
    merged_revision: str | None = None


def checked_number(value):
    if type(value) is not int or value < 1:
        raise JobError("The provider returned an invalid pull request identifier.")
    return value


def remote_data(value):
    if not isinstance(value, dict):
        raise JobError("The provider returned incomplete repository or pull request details.")
    return value


def commit_id(value):
    if not isinstance(value, str) or not SNAPSHOT_ID.fullmatch(value):
        raise JobError("The provider returned an invalid pull request commit.")
    return value


class GitHub:
    def __init__(self, source, conn):
        self.owner, self.repo = checked_path(urlsplit(source["location"]).path, 2)
        self.web = origin(source["location"]) + f"/{self.owner}/{self.repo}"
        host = origin(source["location"])
        rest = "https://api.github.com" if host == "https://github.com" else host + "/api/v3"
        self.graphql = "https://api.github.com/graphql" if host == "https://github.com" else host + "/api/graphql"
        self.api = f"{rest}/repos/{self.owner}/{self.repo}"
        self.headers = {"Authorization": "Bearer " + conn["secret"], "Accept": "application/vnd.github+json"}
        info = remote_data(self.get(self.api))
        if str(info.get("full_name", "")).casefold() != f"{self.owner}/{self.repo}".casefold():
            raise JobError("GitHub returned a different repository.")
        self.repo_id = checked_number(info.get("id"))
        self.default = info.get("default_branch")
        self.methods = [method for method, field in (("merge", "allow_merge_commit"),
                        ("squash", "allow_squash_merge"), ("rebase", "allow_rebase_merge"))
                        if info.get(field) is True]
        self.auto_merge = info.get("allow_auto_merge") is True

    def get(self, url):
        return json_request(url, headers=self.headers)

    def list_pulls(self, branch):
        search = urlencode({"state": "all", "head": f"{self.owner}:{branch}"})
        return self.get(f"{self.api}/pulls?{search}")

    def number(self, data):
        return checked_number(remote_data(data).get("number"))

    def link(self, number):
        return f"{self.web}/pull/{number}"

    def detail(self, number, branch, target, marker):
        data = remote_data(self.get(f"{self.api}/pulls/{number}"))
        head, base = remote_data(data.get("head")), remote_data(data.get("base"))
        if (self.number(data) != number or head.get("ref") != branch or base.get("ref") != target
                or remote_data(head.get("repo")).get("id") != self.repo_id
                or remote_data(base.get("repo")).get("id") != self.repo_id):
            raise JobError("GitHub returned a pull request for different repository refs.")
        status = data.get("state")
        if status not in ("open", "closed") or type(data.get("merged")) is not bool:
            raise JobError("GitHub could not confirm the pull request status.")
        merged = status == "closed" and data.get("merged") is True
        return Pull(number, commit_id(head.get("sha")), commit_id(base.get("sha")), "merged" if merged else status,
                    isinstance(data.get("auto_merge"), dict), marker in (data.get("body") or ""),
                    status == "open" and data.get("draft") is False, data.get("node_id"),
                    data.get("mergeable") is False, commit_id(data.get("merge_commit_sha")) if merged else None)

    def create(self, branch, target, title, body):
        return self.number(json_request(self.api + "/pulls", "POST", self.headers, {
            "head": branch, "base": target, "title": title, "body": body, "draft": False,
        }, accepted=(201,)))

    def request_merge(self, pull, revision):
        if not self.methods:
            raise JobError("GitHub could not confirm an allowed merge method for this repository.")
        status, _, _ = query(f"{self.api}/pulls/{pull.number}/merge", "PUT", self.headers,
                             {"sha": revision, "merge_method": self.methods[0]})
        return status

    def arm(self, pull, revision):
        if not self.auto_merge or not isinstance(pull.provider_id, str) or not pull.provider_id:
            return None
        mutation = (
            "mutation($input: EnablePullRequestAutoMergeInput!) {"
            " enablePullRequestAutoMerge(input: $input) { pullRequest { id } }"
            "}"
        )
        status, _, _ = query(self.graphql, "POST", self.headers, {
            "query": mutation, "variables": {"input": {
                "pullRequestId": pull.provider_id, "expectedHeadOid": revision,
                "mergeMethod": self.methods[0].upper(),
            }},
        })
        return status


class Azure:
    def __init__(self, source, conn):
        org, project, _, repo = azure_git_parts(source["location"])
        if conn.get("authMode") != "oauth":
            repo = repo.removesuffix(".git")
        self.web = f"https://dev.azure.com/{org}/{project}/_git/{repo}"
        api = f"https://dev.azure.com/{org}/{project}/_apis/git/repositories"
        self.headers = azure_authorization(conn)
        info = remote_data(self.get(f"{api}/{repo}?api-version=7.1"))
        try:
            self.repo_id = str(UUID(info["id"]))
            if str(info["name"]).casefold() != unquote(repo).casefold() and self.repo_id != repo:
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            raise JobError("Azure DevOps returned a different repository.") from None
        self.api = f"{api}/{self.repo_id}/pullrequests"
        self.default = str(info.get("defaultBranch", "")).removeprefix("refs/heads/")

    def get(self, url):
        return json_request(url, headers=self.headers)

    def list_pulls(self, branch):
        search = urlencode({"api-version": "7.1", "searchCriteria.status": "all",
                            "searchCriteria.sourceRefName": f"refs/heads/{branch}"})
        return remote_data(self.get(f"{self.api}?{search}")).get("value")

    def number(self, data):
        return checked_number(remote_data(data).get("pullRequestId"))

    def link(self, number):
        return f"{self.web}/pullrequest/{number}"

    def detail(self, number, branch, target, marker):
        url = f"{self.api}/{number}?api-version=7.1"
        data = remote_data(self.get(url))
        for wait in (0.25, 0.5):
            if data.get("lastMergeSourceCommit") and data.get("lastMergeTargetCommit"):
                break
            time.sleep(wait)
            data = remote_data(self.get(url))
        if (self.number(data) != number or data.get("sourceRefName") != f"refs/heads/{branch}"
                or data.get("targetRefName") != f"refs/heads/{target}"
                or remote_data(data.get("repository")).get("id") != self.repo_id or data.get("forkSource")):
            raise JobError("Azure DevOps returned a pull request for different repository refs.")
        status = data.get("status")
        if status not in ("active", "completed", "abandoned"):
            raise JobError("Azure DevOps could not confirm the pull request status.")
        merge_status = data.get("mergeStatus")
        merged = status == "completed" and merge_status == "succeeded"
        queued = merge_status == "queued" and bool(data.get("completionQueueTime"))
        return Pull(number, commit_id(remote_data(data.get("lastMergeSourceCommit")).get("commitId")),
                    commit_id(remote_data(data.get("lastMergeTargetCommit")).get("commitId")),
                    "merged" if merged else status, isinstance(data.get("autoCompleteSetBy"), dict) or queued,
                    marker in (data.get("description") or ""), status == "active" and data.get("isDraft") is False,
                    conflict=merge_status == "conflicts",
                    merged_revision=commit_id(remote_data(data.get("lastMergeCommit")).get("commitId")) if merged else None)

    def create(self, branch, target, title, body):
        return self.number(json_request(self.api + "?api-version=7.1", "POST", self.headers, {
            "sourceRefName": f"refs/heads/{branch}", "targetRefName": f"refs/heads/{target}",
            "title": title, "description": body, "isDraft": False,
        }, accepted=(200, 201)))

    def request_merge(self, pull, revision):
        status, _, _ = query(f"{self.api}/{pull.number}?api-version=7.1", "PATCH", self.headers, {
            "status": "completed",
            "lastMergeSourceCommit": {"commitId": revision},
            "completionOptions": {"bypassPolicy": False, "deleteSourceBranch": False},
        })
        return status


def conflict_outcome(saved):
    reviewed, old_base, target, details = saved
    url = details["pullRequestUrl"]
    artifacts = [artifact("diff", "studio.patch", repository.diff(old_base, reviewed))]
    if url:
        artifacts.append(artifact("link", "pull-request", url))
    return outcome("failed", f"The target branch {details['branch']} advanced. Reconcile the reviewed patch on the updated target.",
                   artifacts, errorCode="merge_target_changed", snapshot=reviewed, targetSnapshot=target,
                   **({"pullRequestUrl": url} if url else {}))


def merge_delivery(payload):
    node = payload["node"]
    config = node["config"]
    source = payload["source"]
    recheck = payload.get("recheckMerge") is True
    staging = payload.get("stagingCorrection")
    if "trackerTask" in payload:
        if "githubIssue" in payload:
            raise JobError("A pull request cannot link both a GitHub issue and a tracker task.")
        tracker_key = tracker_task_key(payload["trackerTask"])
    if source["kind"] != "git":
        raise JobError("Pull request delivery requires a registered HTTPS Git repository.")
    if not recheck:
        if saved := repository.finish_conflict(node["id"]):
            return conflict_outcome(saved)

    revision, reviewed_base = repository.snapshot(), repository.snapshot(repository.BASE)
    if staging is not None and reviewed_base != staging["baseSnapshot"]:
        raise JobError("The corrected pull request does not start from the pinned deployed commit.")
    if revision == reviewed_base:
        raise JobError("The run has no changes to deliver.")
    override = payload.get("reviewOverride")
    if override is not None:
        validate_review_override(override)
    overridden = override is not None and override["snapshot"] == revision and not repository.has_review(revision)
    if not (overridden or repository.has_review(revision)) or not repository.has_passing_tests(revision):
        raise JobError("An independent review and passing test evidence are required for this exact snapshot.")

    artifacts = [artifact("diff", "studio.patch", repository.diff(reviewed_base, revision))]
    details = {"snapshot": revision, "draft": False}
    if overridden:
        details["reviewOverride"] = {key: override[key] for key in ("reviewerId", "decision", "actorId")}
    if previous := repository.previous_conflict_link(node["id"]):
        artifacts.append(artifact("link", "superseded-pull-request", previous))
        details["supersedesPullRequestUrl"] = previous
    conn = payload["connections"][0]
    identity = node["id"] if staging is None else f"{node['id']}:staging:{staging['cycle']}"
    attempt = repository.delivery_attempt(identity, revision)
    nonce = hashlib.sha256(f"{payload['runId']}:{identity}:{revision}".encode()).hexdigest()
    branch = "studio/" + nonce[:32]
    marker = f"<!-- studio-merge:{nonce} -->"

    def result(state, summary):
        return outcome("failed" if state == "blocked" else "succeeded", summary + (SKIP_NOTE if overridden else ""), artifacts,
                       mergeState=state, **details)

    def save_link(number):
        url = provider.link(number)
        artifacts.append(artifact("link", "pull-request", url))
        details["pullRequestUrl"] = url

    def verify_head(pull):
        if pull.head != revision or repository.remote_branch(source, branch, conn) != revision:
            raise JobError("The pull request head differs from the reviewed snapshot. Inspect the pull request and rerun from a current source.")

    def reconcile_target(pull):
        current = repository.remote_branch(source, target, conn)
        if current is None:
            raise JobError(f"The target branch {target} could not be verified.")
        if current != reviewed_base:
            if staging is not None:
                raise JobError(f"The target branch {target} moved after the verified deployment. Review the corrected snapshot before starting again.")
            if recheck or attempt.exists() or (pull and (pull.armed or not pull.owned or not pull.live)):
                raise JobError(f"The target branch {target} changed while the pull request may still be submitted. Inspect its provider status.")
            if current == revision:
                raise JobError(f"The target branch {target} already points to the reviewed commit. Verify the delivery in the provider.")
            if repository.conflict_count() >= 2:
                raise JobError(f"The target branch {target} changed again after two correction attempts. Start a fresh run.")
            saved = repository.prepare_conflict(source, target, conn, node["id"], revision, reviewed_base, current,
                                                details.get("pullRequestUrl"))
            return conflict_outcome(saved)
        if pull and pull.base != reviewed_base:
            raise JobError("The provider has not verified the same target commit. Wait for the pull request to refresh and retry.")
        return None

    def observe(pull):
        if pull.state == "merged":
            if not pull.owned or pull.head != revision or (isinstance(provider, Azure) and pull.base != reviewed_base):
                raise JobError("The provider merged a pull request that does not match the recorded delivery. Inspect its revisions.")
            details["mergeSnapshot"] = pull.merged_revision
            details["targetRef"] = f"refs/heads/{target}"
            return result("merged", "The provider confirmed the reviewed pull request was merged.")
        verify_head(pull)
        if not pull.live or not pull.owned:
            raise JobError("The pull request is closed, a draft, or belongs to another delivery. Inspect its provider state.")
        if blocked := reconcile_target(pull):
            return blocked
        if pull.armed:
            return result("pending", "The provider queued the reviewed pull request for completion under its branch policies.")
        if pull.conflict:
            raise JobError("The provider found a merge conflict on the reviewed target. Resolve it and review the updated snapshot.")
        return None

    def observe_completion(number, status):
        pull = provider.detail(number, branch, target, marker)
        if confirmed := observe(pull):
            return pull, confirmed
        if status in (200, 201, 202):
            for wait in (0.25, 0.5):
                time.sleep(wait)
                pull = provider.detail(number, branch, target, marker)
                if confirmed := observe(pull):
                    return pull, confirmed
        return pull, None

    try:
        repository.credential_environment(source["location"], conn)
        provider_type = Azure if conn["provider"] == "azure-devops" else GitHub
        provider = provider_type(source, conn)
        target = config.get("base") or provider.default
        validate_branch(target)
        if target == branch:
            raise JobError("The pull request source and target branches must differ.")
        existing = provider.list_pulls(branch)
        if not isinstance(existing, list) or len(existing) > 1:
            raise JobError("The provider could not identify one pull request for this delivery.")
        if existing:
            number = provider.number(existing[0])
            save_link(number)
        else:
            if recheck:
                raise JobError("The provider could not find the submitted pull request.")
            if attempt.exists():
                raise JobError("The previous merge request is unresolved. Inspect the provider before retrying this delivery.")
            if changed := reconcile_target(None):
                return changed
            title = string_value(config.get("title", "Studio workflow changes"), "Pull request title", 200)
            body = string_value(config.get("body", f"Reviewed Studio snapshot `{revision}`."), "Pull request body")
            if "trackerTask" in payload:
                title, body = jira_title(tracker_key, title), jira_body(tracker_key, body)
            repository.published_branch(source, revision, branch, conn)
            if changed := reconcile_target(None):
                return changed
            number = provider.create(branch, target, title, f"{body}\n\n{marker}")
            save_link(number)

        pull = provider.detail(number, branch, target, marker)
        if confirmed := observe(pull):
            return confirmed
        if recheck:
            return result("blocked", "The provider left the pull request open without a queued merge. Check its requirements.")

        attempt.parent.mkdir(exist_ok=True)
        attempt.touch()
        status = provider.request_merge(pull, revision)
        if status in (400, 401, 403, 404, 405, 409, 412, 422):
            attempt.unlink(missing_ok=True)
        pull, confirmed = observe_completion(number, status)
        if confirmed:
            return confirmed
        if isinstance(provider, GitHub) and status == 405 and provider.auto_merge:
            attempt.touch()
            auto_status = provider.arm(pull, revision)
            if auto_status in (400, 401, 403, 404, 405, 409, 412, 422):
                attempt.unlink(missing_ok=True)
            _, confirmed = observe_completion(number, auto_status)
            if confirmed:
                return confirmed
        explanation = ("Complete the reviewed pull request in Azure DevOps once its policies pass."
                       if isinstance(provider, Azure)
                       else "Check the required checks, reviews and merge settings on the pull request.")
        return result("blocked", f"The provider did not confirm completion or a queued merge. {explanation}")
    except JobError as error:
        return result("blocked", str(error))
    except (ValueError, TypeError, KeyError, OSError, subprocess.TimeoutExpired):
        return result("blocked", "Delivery could not confirm the provider response. Check the pull request and repository connection.")
