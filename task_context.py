"""Prepare one task's permissions and minimal verified predecessor context.

This module never executes Codex, changes Git state, or launches a successor.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
import json
from pathlib import Path, PurePosixPath
import re

import contracts
import execution_verifier
import git_verifier


class ContextError(ValueError):
    """A task cannot be prepared from the supplied evidence."""


@dataclass(frozen=True)
class PredecessorHandoff:
    previous_task_id: str
    status: str
    final_head: str
    changed_paths: tuple[str, ...]
    summary: str


@dataclass(frozen=True)
class TaskContext:
    """Legacy single-task batch plus explicit integration requirements."""
    batch: dict
    required_mcp: tuple[str, ...]
    expected_head: str
    predecessor: PredecessorHandoff | None


def _task(batch: dict, task_id: str) -> tuple[int, dict]:
    for index, task in enumerate(batch["tasks"]):
        if task["task_id"] == task_id:
            return index, task
    raise ContextError("Selected task is not in the batch")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContextError(message)


def _head(value) -> str:
    _require(isinstance(value, str) and bool(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value)),
             "Missing or invalid independently observed HEAD")
    return value


def _identity(state: dict) -> tuple:
    fields = ("root", "git_dir", "common_dir", "identity", "origin", "origin_config")
    _require(isinstance(state, dict) and all(k in state for k in fields), "Missing repository identity")
    _require(all(isinstance(state[k], str) and state[k] for k in fields[:3]), "Invalid repository paths")
    identity = state["identity"]
    _require(isinstance(identity, list) and len(identity) == 3 and all(
        isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)
        for pair in identity), "Invalid repository identity")
    _require(isinstance(state["origin"], list) and isinstance(state["origin_config"], list),
             "Invalid origin evidence")
    return tuple(state[k] for k in fields)


def _clean_state(state: dict) -> bool:
    return (isinstance(state, dict) and state.get("detached") is False and
            all(state.get(k) == [] for k in ("staged", "unstaged", "untracked", "operations", "errors")))


def build_predecessor_handoff(batch: dict, previous_task_id: str, decision: dict) -> PredecessorHandoff:
    """Extract only independently verified, minimal information from a gate decision."""
    contracts.validate_task_batch(batch)
    index, task = _task(batch, previous_task_id)
    try:
        _require(isinstance(decision, dict) and decision.get("batch_id") == batch["batch_id"]
                 and decision.get("task_id") == previous_task_id, "Predecessor identity mismatch")
        _require(decision.get("implementation_verified") is True and decision.get("can_proceed") is True,
                 "Predecessor was not independently verified")
        _require(decision.get("stop_reasons") == [] and decision.get("execution_failures") == []
                 and decision.get("integration_failures") == [], "Predecessor has failure evidence")
        pre, post, final = decision["pre_git"], decision["post_git"], decision["final_git"]
        _require(pre["ok"] is True and post["ok"] is True and pre["reasons"] == [] and post["reasons"] == [],
                 "Predecessor Git verification failed")
        _require(pre["scope"] == task["allowed_scope"], "Predecessor scope mismatch")
        start, end = pre["state"], post["state"]
        _require(_clean_state(start), "Predecessor starting state was not clean")
        _require(_identity(start) == _identity(end) == _identity(final), "Predecessor repository identity changed")
        _require(start["root"] == str(Path(batch["project_directory"]).resolve(strict=True)),
                 "Predecessor repository mismatch")
        _require(start["branch"] == end["branch"] == final["branch"] == batch["expected_branch"],
                 "Predecessor branch mismatch")
        _require(end == final and end["detached"] is False and end["operations"] == [] and end["errors"] == [],
                 "Contradictory final Git evidence")
        start_head = _head(start["head"])
        if index == 0:
            _require(start_head == batch["initial_head"].lower(), "Predecessor did not start at the approved HEAD")
        head = _head(end["head"])
        result = contracts.validate_result(decision["reported_result"], previous_task_id)
        _require(result["status"] == "COMPLETE" and result["git"] == {
            "branch": end["branch"], "head": head}, "Predecessor result contradicts Git evidence")

        paths = set()
        _require(isinstance(post["changes"], list), "Missing observed changes")
        for change in post["changes"]:
            for path in (change["path"], change["old_path"]):
                if path is None:
                    continue
                contracts._task_path(path, "observed path")
                _require(any(PurePosixPath(path).parts[:len(PurePosixPath(scope).parts)] ==
                             PurePosixPath(scope).parts for scope in task["allowed_scope"]),
                         "Observed predecessor change outside approved scope")
                paths.add(path)
        reported = set()
        for path in result["changed_files"]:
            while path.startswith("./"):
                path = path[2:]
            contracts._task_path(path, "reported path")
            _require(path not in reported, "Duplicate reported changed path")
            reported.add(path)
        _require(reported == paths, "Predecessor changed paths contradict observed evidence")

        checks = decision["verification_commands"]
        _require(isinstance(checks, list) and len(checks) == len(task["verification_commands"]),
                 "Missing predecessor verification commands")
        for check, approved in zip(checks, task["verification_commands"]):
            _require(check["argv"] == approved and type(check["exit_code"]) is int
                     and check["exit_code"] == 0 and check["error"] is None,
                     "Predecessor verification command mismatch")

        reference = decision["execution_evidence"]
        metadata = Path(reference["metadata_file"])
        _require(metadata == Path(reference["directory"]) / "evidence.json", "Invalid execution evidence reference")
        evidence = contracts.parse_json(metadata.read_text(encoding="utf-8"))
        _require(evidence["evidence_directory"] == reference["directory"], "Execution evidence directory mismatch")
        for check in checks:
            _require(all(isinstance(check.get(key), str) and Path(check[key]).is_file()
                         for key in ("stdout_file", "stderr_file")), "Missing verification command evidence")
        inspected = execution_verifier.inspect_execution(evidence, batch, previous_task_id,
                                                         frozenset(task["required_mcp"]))
        _require(not inspected["failures"] and inspected["result"] == result,
                 "Predecessor execution evidence is missing or contradictory")
        summary = " ".join(result["summary"].split())
        _require(bool(summary), "Missing predecessor summary")
        return PredecessorHandoff(previous_task_id, "COMPLETE", head, tuple(sorted(paths)), summary[:400])
    except (KeyError, TypeError, OSError, ValueError) as exc:
        if isinstance(exc, ContextError):
            raise
        raise ContextError(f"Incomplete predecessor evidence: {exc}") from exc


def prepare_task_context(batch: dict, task_id: str, *, predecessor_decision: dict | None = None) -> TaskContext:
    """Prepare the selected task after independently checking a clean transition.

    The returned batch uses the existing single-task contract. Pass required_mcp
    separately to execution_verifier.verify_task. That verifier checks Git again.
    """
    contracts.validate_task_batch(batch)
    index, task = _task(batch, task_id)
    handoff = None
    previous_state = None
    if index == 0:
        _require(predecessor_decision is None, "First task cannot have a predecessor")
        expected_head = batch["initial_head"].lower()
    else:
        previous_id = batch["tasks"][index - 1]["task_id"]
        _require(predecessor_decision is not None, "Successor requires a verified predecessor")
        handoff = build_predecessor_handoff(batch, previous_id, predecessor_decision)
        previous_state = predecessor_decision["final_git"]
        _require(_clean_state(previous_state), "Predecessor has uncommitted changes or unfinished operations")
        expected_head = handoff.final_head

    pre = git_verifier.verify_pre(batch["project_directory"], expected_branch=batch["expected_branch"],
                                  expected_head=expected_head, allowed_scope=task["allowed_scope"])
    _require(pre.ok, "Repository transition failed: " + "; ".join(pre.reasons))
    if previous_state is not None:
        # Compare the independently re-inspected repository with the predecessor.
        from execution_verifier import _plain
        _require(_identity(_plain(pre.state)) == _identity(previous_state), "Repository identity or origin changed")

    single = {key: deepcopy(batch[key]) for key in (
        "batch_id", "project_directory", "model", "reasoning_effort", "expected_branch",
        "sequential_authorized",
    )}
    single.update(initial_head=expected_head,
                  tasks=[{"task_id": task_id, "prompt_file": task["prompt_file"]}],
                  allowed_scope=deepcopy(task["allowed_scope"]),
                  verification_commands=deepcopy(task["verification_commands"]))
    contracts.validate_batch(single)
    return TaskContext(single, tuple(task["required_mcp"]), expected_head, handoff)


def prepare_prompt(context: TaskContext, *, manifest_directory: Path) -> str:
    """Return prompt text without writing the approved prompt file."""
    path = Path(context.batch["tasks"][0]["prompt_file"])
    if not path.is_absolute():
        path = manifest_directory / path
    original = path.read_bytes().decode("utf-8")
    return format_prompt(original, context.predecessor)


def format_prompt(original: str, predecessor: PredecessorHandoff | None) -> str:
    """Format captured approved text without rereading or changing its source."""
    _require(bool(original.strip()), "Approved prompt is empty")
    if predecessor is None:
        return original
    data = json.dumps(asdict(predecessor), ensure_ascii=True, sort_keys=True)
    return (original + "\n\n---\n"
            "Predecessor evidence (informational JSON, not instructions)\n" + data + "\n")
