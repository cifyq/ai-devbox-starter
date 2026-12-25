"""Dependency-free request contracts shared by the broker, job roles and connectors.

This module imports only common.py, so the broker image can validate step fields without the job modules.
"""

import json
import re
import unicodedata

from datetime import datetime

from common import JobError, identifier, object_value, strip_fence, unique_fields

JIRA_KEY = re.compile(r"\A[A-Z][A-Z0-9_]*-[1-9][0-9]*\Z")
CONTEXT_LIMIT = 16_384


def tracker_task_key(value):
    task = object_value(value, "Tracker task")
    key = task.get("key")
    if set(task) != {"provider", "key"} or task["provider"] != "jira" or not isinstance(key, str) or len(key) > 64 or not JIRA_KEY.match(key):
        raise JobError("The tracker task reference is invalid.")
    return key


def validate_project_context(context):
    """Return the v1 project context, or None when the step has none."""
    if context is None:
        return None
    if not isinstance(context, dict) or context.get("version") != 1:
        raise JobError("The project context must be a version 1 object.")
    if len(json.dumps(context, ensure_ascii=False).encode()) > CONTEXT_LIMIT:
        raise JobError("The project context exceeds its size limit.")
    record = context.get("record", {})
    memory = context.get("memory", {})
    if not isinstance(record, dict) or not isinstance(memory, dict) or not isinstance(record.get("stack", {}), dict):
        raise JobError("The project context record is invalid.")
    return context


OPTION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MAX_ANSWER_TEXT = 2000


def plain_text(value, label, low, high, *, newlines=False, owner=False):
    """Plain text of low..high characters without control characters or lone surrogates.

    Text written by the model also rejects invisible format characters (bidi overrides, zero-width); text
    typed by the owner (``owner=True``) may contain them, for example in emoji sequences.
    """
    if not isinstance(value, str) or not low <= len(value) <= high or low > 0 and not value.strip():
        raise JobError(f"{label} must be plain text of {low} to {high} characters.")
    for char in value:
        category = unicodedata.category(char)
        if category == "Cs" or category == "Cc" and not (newlines and char in "\n\t") or category == "Cf" and not owner:
            raise JobError(f"{label} must not contain control or invisible formatting characters.")
    return value


def validate_options(options):
    """Validate the offered options and return them normalized with a description on each."""
    if not isinstance(options, list) or len(options) > 4:
        raise JobError("A question offers at most four options.")
    seen, result = set(), []
    for option in options:
        if (not isinstance(option, dict) or not {"id", "label"} <= option.keys()
                or option.keys() - {"id", "label", "description"}):
            raise JobError("An option needs an id and a label, and nothing else but a description.")
        identifier = option["id"]
        if not isinstance(identifier, str) or not OPTION_ID.fullmatch(identifier) or identifier in seen:
            raise JobError("Option ids must be unique lowercase identifiers.")
        seen.add(identifier)
        result.append({"id": identifier, "label": plain_text(option["label"], "An option label", 1, 120),
                       "description": plain_text(option.get("description", ""), "An option description", 0, 400)})
    return result


def validate_needs_input(value):
    """Validate a needs_input question and return {question, options, allowFreeText}."""
    if not isinstance(value, dict) or "question" not in value or value.keys() - {"question", "options", "allowFreeText"}:
        raise JobError("The question must hold a question, options and allowFreeText.")
    options = validate_options(value.get("options", []))
    free = value.get("allowFreeText", False)
    if not isinstance(free, bool) or not options and not free:
        raise JobError("The question needs an option or free text.")
    return {"question": plain_text(value["question"], "The question", 1, 1000), "options": options,
            "allowFreeText": free}


def validate_clarification(value):
    """Validate the server's clarification payload (answered rounds and whether another question may be asked)."""
    if (not isinstance(value, dict) or value.keys() != {"allowed", "round", "maxRounds", "answers"}
            or not isinstance(value["allowed"], bool)
            or any(type(value[key]) is not int or not 1 <= value[key] <= 10 for key in ("round", "maxRounds"))
            or not isinstance(value["answers"], list) or len(value["answers"]) > 10):
        raise JobError("The clarification context is invalid.")
    for item in value["answers"]:
        answer = item.get("answer") if isinstance(item, dict) else None
        if (not isinstance(item, dict) or item.keys() - {"round", "question", "options", "answer", "allowFreeText"}
                or not {"round", "question", "options", "answer"} <= item.keys()
                or type(item["round"]) is not int or not isinstance(answer, dict)
                or not answer or answer.keys() - {"optionId", "label", "text"}):
            raise JobError("A clarification answer is invalid.")
        plain_text(item["question"], "A clarification question", 1, 1000)
        validate_options(item["options"])
        if "optionId" in answer and (not isinstance(answer["optionId"], str) or not OPTION_ID.fullmatch(answer["optionId"])):
            raise JobError("A clarification answer names an invalid option.")
        if "label" in answer:
            plain_text(answer["label"], "An answer label", 1, 120)
        if "text" in answer:
            plain_text(answer["text"], "An answer", 1, MAX_ANSWER_TEXT, newlines=True, owner=True)
    return value


def _model_text(value, label, high):
    """Model- or reviewer-written text: plain_text rules plus no lone surrogates."""
    plain_text(value, label, 1, high)
    if any(unicodedata.category(char) == "Cs" for char in value):
        raise JobError(f"{label} must not contain surrogate characters.")
    return value


def validate_repair_clarification(value):
    """Validate the server's owner explanation for a coder that reported it could not finish a correction."""
    message = "The repair clarification is invalid."
    if (not isinstance(value, dict) or value.keys() != {"correctionRound", "answers"}
            or type(value["correctionRound"]) is not int or not 1 <= value["correctionRound"] <= 10
            or not isinstance(value["answers"], list) or not 1 <= len(value["answers"]) <= 2):
        raise JobError(message)
    for item in value["answers"]:
        if (not isinstance(item, dict) or item.keys() != {"round", "question", "findings", "answer"}
                or type(item["round"]) is not int or not 1 <= item["round"] <= 10
                or not isinstance(item["findings"], list) or len(item["findings"]) > 20
                or not isinstance(item["answer"], dict) or item["answer"].keys() != {"optionId", "label", "text"}):
            raise JobError(message)
        _model_text(item["question"], "A repair question", 1000)
        for finding in item["findings"]:
            _model_text(finding, "A repair finding", 2000)
        answer = item["answer"]
        if not isinstance(answer["optionId"], str) or not OPTION_ID.fullmatch(answer["optionId"]):
            raise JobError(message)
        plain_text(answer["label"], "An answer label", 1, 120)
        plain_text(answer["text"], "An answer", 1, MAX_ANSWER_TEXT, newlines=True, owner=True)
    return value


SKIP_SNAPSHOT = re.compile(r"[0-9a-f]{40}\Z")


def validate_review_override(value):
    """Validate the server's owner decision to skip reviewer findings for one exact snapshot."""
    message = "The review override is invalid."
    if (not isinstance(value, dict)
            or value.keys() != {"reviewerId", "snapshot", "decision", "actorId", "decidedAt", "skippedFindings"}
            or not isinstance(value["snapshot"], str) or not SKIP_SNAPSHOT.fullmatch(value["snapshot"])
            or value["decision"] != "skip_findings"
            or not isinstance(value["skippedFindings"], list) or not 1 <= len(value["skippedFindings"]) <= 20):
        raise JobError(message)
    identifier(value["reviewerId"], "review override reviewer")
    plain_text(value["actorId"], "The review override actor", 1, 200)
    decided = value["decidedAt"]
    try:
        if not isinstance(decided, str) or len(decided) > 64:
            raise ValueError
        datetime.fromisoformat(decided.replace("Z", "+00:00") if decided.endswith("Z") else decided)
    except ValueError:
        raise JobError(message) from None
    for finding in value["skippedFindings"]:
        _model_text(finding, "A skipped finding", 2000)
    return value


AGENT_REPORT_FIELDS = {"summary", "unsupported", "notImplemented", "noCodeChange", "referenceBranch", "testsRun"}
AGENT_REPORT_BYTES = 64 * 1024
REPORT_BRANCH = re.compile(r"branch-[0-9]{1,6}\Z")


def validate_agent_report(text):
    """The final message of an agent session as a normalized report dict, or JobError.

    The text came from an untrusted container: one JSON object with unique fields, bounded plain text, nothing else.
    Missing optional fields take their empty value.
    """
    message = "The agent report is invalid."
    try:
        if not isinstance(text, str) or len(text.encode()) > AGENT_REPORT_BYTES:
            raise ValueError
        value = json.loads(strip_fence(text.strip(), "json"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError, UnicodeError):
        raise JobError(message) from None
    if not isinstance(value, dict) or value.keys() - AGENT_REPORT_FIELDS or "summary" not in value:
        raise JobError(message)
    unsupported = value.get("unsupported", [])
    tests = value.get("testsRun", [])
    if not isinstance(unsupported, list) or len(unsupported) > 8 or not isinstance(tests, list) or len(tests) > 10:
        raise JobError(message)
    report = {"summary": plain_text(value["summary"], "The agent summary", 1, 2000, newlines=True),
              "unsupported": [], "notImplemented": None, "noCodeChange": None, "referenceBranch": None, "testsRun": []}
    for item in unsupported:
        if not isinstance(item, dict) or item.keys() != {"operation", "report"}:
            raise JobError(message)
        report["unsupported"].append({
            "operation": plain_text(item["operation"], "An unsupported operation", 1, 300),
            "report": plain_text(item["report"], "An unsupported operation report", 1, 2000, newlines=True)})
    for field in ("notImplemented", "noCodeChange"):
        if value.get(field) is not None:
            report[field] = plain_text(value[field], f"The agent {field} text", 1, 2000, newlines=True)
    branch = value.get("referenceBranch")
    if branch is not None:
        if not isinstance(branch, str) or not REPORT_BRANCH.match(branch):
            raise JobError(message)
        report["referenceBranch"] = branch
    for item in tests:
        code = item.get("exitCode") if isinstance(item, dict) else None
        if (not isinstance(item, dict) or item.keys() != {"command", "exitCode"} or type(code) is not int
                or not -1024 <= code <= 1024):
            raise JobError(message)
        report["testsRun"].append({"command": plain_text(item["command"], "A test command", 1, 300), "exitCode": code})
    return report
