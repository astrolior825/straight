"""Validation of batch manifests and Codex-reported task results.

Validation checks data contracts only. Git and command evidence must be verified
independently by a future execution layer.
"""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any


STATUSES = frozenset({
    "COMPLETE", "BLOCKED", "FAILED", "AMBIGUOUS", "PM_REVIEW", "APPROVAL_REQUIRED",
    "USAGE_LIMIT", "AUTH_FAILURE", "NETWORK_FAILURE", "INTEGRATION_FAILURE",
})


class ContractError(ValueError):
    """A supplied value does not satisfy the contract."""


def _object(value: Any, fields: set[str], location: str) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise ContractError(f"{location}: expected exactly {sorted(fields)}")
    return value


def _text(value: Any, location: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ContractError(f"{location}: expected nonempty text")
    return value


def _list(value: Any, location: str, *, nonempty: bool = False) -> list:
    if not isinstance(value, list) or (nonempty and not value):
        raise ContractError(f"{location}: expected {'nonempty ' if nonempty else ''}array")
    return value


def _strings(value: Any, location: str, *, nonempty: bool = False) -> list:
    items = _list(value, location, nonempty=nonempty)
    for item in items:
        _text(item, location)
    return items


def _relative_path(value: Any, location: str) -> str:
    path = _text(value, location)
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or ".." in parsed.parts or "\\" in path:
        raise ContractError(f"{location}: expected repository-relative POSIX path")
    return path


def _head(value: Any, location: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value):
        raise ContractError(f"{location}: expected full Git object ID")
    return value


def parse_json(data: str) -> Any:
    """Parse JSON without accepting duplicate keys or nonstandard constants."""
    def unique_pairs(pairs: list) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ContractError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid_constant(value: str) -> None:
        raise ContractError(f"invalid JSON constant: {value}")

    try:
        return json.loads(data, object_pairs_hook=unique_pairs, parse_constant=invalid_constant)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ContractError(f"invalid JSON: {exc}") from exc


def validate_batch(value: Any) -> dict:
    """Validate either the legacy single-task format or the task-level format."""
    if isinstance(value, dict) and "allowed_scope" not in value and "verification_commands" not in value:
        return validate_task_batch(value)
    batch = _object(value, {
        "batch_id", "project_directory", "model", "reasoning_effort", "tasks",
        "expected_branch", "initial_head", "allowed_scope", "verification_commands",
        "sequential_authorized",
    }, "batch")
    for field in ("batch_id", "project_directory", "model", "reasoning_effort", "expected_branch"):
        _text(batch[field], field)
    if not PurePosixPath(batch["project_directory"]).is_absolute():
        raise ContractError("project_directory: expected absolute path")
    _head(batch["initial_head"], "initial_head")
    if batch["sequential_authorized"] is not True:
        raise ContractError("sequential_authorized: explicit true required")
    for path in _strings(batch["allowed_scope"], "allowed_scope", nonempty=True):
        _relative_path(path, "allowed_scope")
    for command in _list(batch["verification_commands"], "verification_commands", nonempty=True):
        _strings(command, "verification command argv", nonempty=True)
    seen = set()
    for task in _list(batch["tasks"], "tasks", nonempty=True):
        task = _object(task, {"task_id", "prompt_file"}, "task")
        task_id = _text(task["task_id"], "task_id")
        _text(task["prompt_file"], "prompt_file")
        if task_id in seen:
            raise ContractError(f"duplicate task_id: {task_id}")
        seen.add(task_id)
    return batch


def _task_path(value: Any, location: str, *, prompt: bool = False) -> str:
    path = _text(value, location)
    parts = path.split("/")
    if prompt and path.startswith("/"):
        parts = parts[1:]
    if ("\\" in path or any(p in ("", ".", "..") for p in parts)
            or (not prompt and any(p.casefold() in (".git", ".straight-runtime") for p in parts))):
        raise ContractError(f"{location}: unsafe path")
    return path


def validate_task_batch(value: Any) -> dict:
    """Validate explicit per-task permissions. No batch permission inheritance."""
    batch = _object(value, {
        "batch_id", "project_directory", "model", "reasoning_effort", "tasks",
        "expected_branch", "initial_head", "sequential_authorized",
    }, "task-level batch")
    for field in ("batch_id", "project_directory", "model", "reasoning_effort", "expected_branch"):
        _text(batch[field], field)
    if not PurePosixPath(batch["project_directory"]).is_absolute():
        raise ContractError("project_directory: expected absolute path")
    _task_path(batch["project_directory"], "project_directory", prompt=True)
    _head(batch["initial_head"], "initial_head")
    if batch["sequential_authorized"] is not True:
        raise ContractError("sequential_authorized: explicit true required")
    seen = set()
    for task in _list(batch["tasks"], "tasks", nonempty=True):
        _object(task, {"task_id", "prompt_file", "allowed_scope", "verification_commands", "required_mcp"}, "task")
        task_id = _text(task["task_id"], "task_id")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id):
            raise ContractError("task_id: invalid identifier")
        if task_id in seen:
            raise ContractError(f"duplicate task_id: {task_id}")
        seen.add(task_id)
        _task_path(task["prompt_file"], "prompt_file", prompt=True)
        scope = _strings(task["allowed_scope"], "allowed_scope", nonempty=True)
        if len(set(scope)) != len(scope):
            raise ContractError("allowed_scope: duplicate path")
        for path in scope:
            _task_path(path, "allowed_scope")
        for command in _list(task["verification_commands"], "verification_commands", nonempty=True):
            _strings(command, "verification command argv", nonempty=True)
        names = _strings(task["required_mcp"], "required_mcp")
        if any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in names) or len(set(names)) != len(names):
            raise ContractError("required_mcp: invalid or duplicate server name")
    return batch


def validate_result(value: Any, expected_task_id: str) -> dict:
    """Validate a reported result and its association with the expected task."""
    result = _object(value, {
        "task_id", "status", "summary", "changed_files", "verification_results",
        "git", "blockers", "pm_review_required",
    }, "result")
    if _text(result["task_id"], "task_id") != _text(expected_task_id, "expected_task_id"):
        raise ContractError("task_id mismatch")
    if not isinstance(result["status"], str) or result["status"] not in STATUSES:
        raise ContractError("invalid status")
    _text(result["summary"], "summary")
    for path in _strings(result["changed_files"], "changed_files"):
        _relative_path(path, "changed_files")
    for check in _list(result["verification_results"], "verification_results"):
        check = _object(check, {"command", "exit_code", "summary"}, "verification result")
        _strings(check["command"], "command", nonempty=True)
        if check["exit_code"] is not None and type(check["exit_code"]) is not int:
            raise ContractError("exit_code: expected integer or null")
        _text(check["summary"], "verification summary")
    git = _object(result["git"], {"branch", "head"}, "git")
    if git["branch"] is not None:
        _text(git["branch"], "git.branch")
    if git["head"] is not None:
        _head(git["head"], "git.head")
    _strings(result["blockers"], "blockers")
    if type(result["pm_review_required"]) is not bool:
        raise ContractError("pm_review_required: expected boolean")
    if result["status"] == "COMPLETE":
        if result["blockers"] or result["pm_review_required"]:
            raise ContractError("COMPLETE cannot require review or contain blockers")
        if any(check["exit_code"] != 0 for check in result["verification_results"]):
            raise ContractError("COMPLETE cannot report unsuccessful verification")
    return result


def must_stop(result: Any, expected_task_id: str, *, independently_verified: bool = False) -> bool:
    """Fail closed until a valid successful claim has independent verification.

    The caller must eventually verify Git, scope, required commands and evidence.
    Invalid or missing results always stop execution.
    """
    try:
        validated = validate_result(result, expected_task_id)
    except ContractError:
        return True
    return validated["status"] != "COMPLETE" or independently_verified is not True
