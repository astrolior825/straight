"""Synchronous execution of an approved task-level batch.

The in-memory snapshot is immutable. Evidence is retained locally, without
implementing recovery or automatically starting any unapproved task.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import shutil
import tempfile

import contracts
import execution_verifier
import git_verifier
import runner
import task_context


class InputError(ValueError):
    """Approved inputs are missing, invalid, or changed."""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_file(path: Path) -> tuple[Path, bytes]:
    resolved = path.resolve(strict=True)
    if not resolved.is_file():
        raise InputError(f"Input is not a regular file: {path}")
    return resolved, resolved.read_bytes()


@dataclass(frozen=True)
class PromptSnapshot:
    task_id: str
    reference: Path
    resolved: Path
    content: bytes
    sha256: str


@dataclass(frozen=True)
class InputSnapshot:
    manifest_reference: Path
    manifest_resolved: Path
    manifest_content: bytes
    manifest_sha256: str
    prompts: tuple[PromptSnapshot, ...]

    def batch(self) -> dict:
        return contracts.parse_json(self.manifest_content.decode("utf-8"))

    def check(self) -> None:
        resolved, content = _read_file(self.manifest_reference)
        if resolved != self.manifest_resolved or _digest(content) != self.manifest_sha256:
            raise InputError("Approved manifest changed")
        for prompt in self.prompts:
            resolved, content = _read_file(prompt.reference)
            if resolved != prompt.resolved or _digest(content) != prompt.sha256:
                raise InputError(f"Approved prompt changed: {prompt.task_id}")

    def digests(self) -> dict:
        return {
            "manifest_sha256": self.manifest_sha256,
            "prompts": [{"task_id": p.task_id, "sha256": p.sha256} for p in self.prompts],
        }


def snapshot_inputs(manifest_file: Path) -> InputSnapshot:
    """Capture the exact approved manifest and every referenced prompt."""
    reference = Path(manifest_file).absolute()
    resolved, raw = _read_file(reference)
    batch = contracts.parse_json(raw.decode("utf-8"))
    contracts.validate_task_batch(batch)
    prompts = []
    seen = set()
    for task in batch["tasks"]:
        path = Path(task["prompt_file"])
        if not path.is_absolute():
            path = resolved.parent / path
        actual, content = _read_file(path)
        if actual in seen:
            raise InputError("Multiple tasks reference the same prompt file")
        seen.add(actual)
        if not content.decode("utf-8").strip():
            raise InputError(f"Empty approved prompt: {task['task_id']}")
        prompts.append(PromptSnapshot(task["task_id"], path, actual, content, _digest(content)))
    snapshot = InputSnapshot(reference, resolved, raw, _digest(raw), tuple(prompts))
    snapshot.check()
    return snapshot


def _write_private(path: Path, data: bytes) -> None:
    with runner._private_file(path) as stream:
        stream.write(data)


def _write_json(path: Path, value: dict) -> None:
    _write_private(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def _state(state: git_verifier.GitState) -> dict:
    return json.loads(json.dumps(asdict(state), default=str))


def _same_repository(a: git_verifier.GitState, b: git_verifier.GitState) -> bool:
    fields = ("root", "git_dir", "common_dir", "identity", "branch", "origin", "origin_config")
    return all(getattr(a, key) == getattr(b, key) for key in fields)


def _interrupted(decision: dict) -> bool:
    if any("KeyboardInterrupt" in reason for reason in decision.get("stop_reasons", [])):
        return True
    if any(f.get("message") == "Execution interrupted" for f in decision.get("execution_failures", [])):
        return True
    return False


def run_batch(manifest_file: Path, *, evidence_root: Path | None = None,
              timeout_seconds: float = 900, verification_timeout: float = 300,
              executable: str = runner.CODEX, capabilities=None) -> dict:
    """Run an approved task-level manifest synchronously, stopping on uncertainty.

    Each task uses a fresh CLI invocation through the independent execution gate.
    The result and private evidence are intended for Main PM review.
    """
    result = {
        "batch_id": None, "status": "STOPPED_BEFORE_EXECUTION", "approved_task_order": [],
        "started_at": _now(), "completed_at": None, "task_decisions": [],
        "verified_completed_tasks": [], "stopped_task_id": None, "stop_phase": "preflight",
        "stop_reasons": [], "tasks_not_started": [], "last_verified_head": None,
        "final_git": None, "execution_directory": None, "evidence_references": [],
        "input_digests": None,
    }
    reasons = result["stop_reasons"]
    started = set()
    root = None
    directory = None
    initial = None
    current_id = None
    try:
        _, manifest_raw = _read_file(Path(manifest_file))
        manifest = contracts.parse_json(manifest_raw.decode("utf-8"))
        contracts.validate_task_batch(manifest)
        result["batch_id"] = manifest["batch_id"]
        result["approved_task_order"] = [task["task_id"] for task in manifest["tasks"]]
        snapshot = snapshot_inputs(manifest_file)
        if snapshot.manifest_sha256 != _digest(manifest_raw):
            raise InputError("Approved manifest changed during preflight")
        batch = snapshot.batch()
        result["batch_id"] = batch["batch_id"]
        order = [task["task_id"] for task in batch["tasks"]]
        result["approved_task_order"] = order
        result["tasks_not_started"] = order.copy()
        result["input_digests"] = snapshot.digests()
        caps = runner.load_capabilities() if capabilities is None else deepcopy(capabilities)
        # Validate the explicit selection without launching a process.
        runner.build_argv(executable, Path(batch["project_directory"]), batch["model"],
                          batch["reasoning_effort"], "workspace-write", Path("unused"), caps)
        if shutil.which(executable) is None:
            raise InputError("Codex executable is unavailable")
        for timeout in (timeout_seconds, verification_timeout):
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
                raise InputError("Timeouts must be finite and positive")
        first = batch["tasks"][0]
        initial = git_verifier.verify_pre(batch["project_directory"], expected_branch=batch["expected_branch"],
                                          expected_head=batch["initial_head"].lower(),
                                          allowed_scope=first["allowed_scope"])
        result["final_git"] = _state(initial.state)
        if not initial.ok:
            reasons.extend(initial.reasons)
            return result
        root = initial.state.root
        for task in batch["tasks"][1:]:
            scope_check = git_verifier.verify_pre(root, expected_branch=batch["expected_branch"],
                                                  expected_head=initial.state.head,
                                                  allowed_scope=task["allowed_scope"])
            if not scope_check.ok or not _same_repository(initial.state, scope_check.state):
                raise InputError(f"Invalid initial scope for {task['task_id']}: " + "; ".join(scope_check.reasons))
        result["final_git"] = _state(initial.state)
        result["last_verified_head"] = initial.state.head
        base = (evidence_root or Path(tempfile.gettempdir())).resolve()
        if base.is_relative_to(root):
            raise InputError("Execution directory must be outside the target repository")
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="straight-batch-", dir=base))
        result["execution_directory"] = str(directory)
        _write_json(directory / "approved-inputs.json", snapshot.digests())
        prompt_dir = directory / "prompts"
        prompt_dir.mkdir(mode=0o700)
        previous = None
        for index, task in enumerate(batch["tasks"]):
            current_id = task["task_id"]
            result["stop_phase"] = "input_integrity"
            snapshot.check()
            result["stop_phase"] = "transition" if index else "preflight"
            context = task_context.prepare_task_context(batch, current_id, predecessor_decision=previous)
            check = git_verifier.verify_pre(batch["project_directory"], expected_branch=batch["expected_branch"],
                                            expected_head=context.expected_head,
                                            allowed_scope=task["allowed_scope"])
            if not check.ok or not _same_repository(initial.state, check.state):
                raise InputError("Repository identity or clean transition check failed: " + "; ".join(check.reasons))
            prompt = task_context.format_prompt(snapshot.prompts[index].content.decode("utf-8"), context.predecessor)
            prompt_bytes = prompt.encode("utf-8")
            generated = prompt_dir / f"{index + 1:04d}.md"
            _write_private(generated, prompt_bytes)
            effective = deepcopy(context.batch)
            effective["tasks"][0]["prompt_file"] = str(generated)
            snapshot.check()
            if generated.read_bytes() != prompt_bytes:
                raise InputError("Generated prompt changed before launch")
            result["stop_phase"] = "execution"
            reference = {"task_id": current_id, "generated_prompt": str(generated), "execution": None}
            result["evidence_references"].append(reference)
            # An exception from the gate may occur after launch. Count the task
            # as attempted until the gate confirms it stopped before launch.
            started.add(current_id)
            decision = execution_verifier.verify_task(
                effective, current_id, manifest_directory=snapshot.manifest_resolved.parent,
                required_mcp=context.required_mcp, timeout_seconds=timeout_seconds,
                verification_timeout=verification_timeout, evidence_root=directory,
                executable=executable, capabilities=caps)
            result["task_decisions"].append(decision)
            if decision.get("execution_evidence") is None:
                started.discard(current_id)
            result["tasks_not_started"] = [t for t in order if t not in started]
            reference["execution"] = decision.get("execution_evidence")
            if (decision.get("implementation_verified") is not True or decision.get("can_proceed") is not True
                    or decision.get("stop_reasons") != []):
                result["status"] = "INTERRUPTED" if _interrupted(decision) else (
                    "STOPPED" if started else "STOPPED_BEFORE_EXECUTION")
                result["stopped_task_id"] = current_id
                reasons.extend(decision.get("stop_reasons") or ["Execution gate did not authorize progression"])
                break
            # Revalidate the complete gate evidence and its task-specific contract.
            handoff = task_context.build_predecessor_handoff(batch, current_id, decision)
            result["verified_completed_tasks"].append(current_id)
            result["last_verified_head"] = handoff.final_head
            previous = decision
            result["stop_phase"] = "input_integrity"
            snapshot.check()
            if generated.read_bytes() != prompt_bytes:
                raise InputError("Generated prompt changed during execution")
        else:
            result["stop_phase"] = "final_state"
            final = git_verifier.inspect_git(root)
            if final.errors or _state(final) != previous["final_git"]:
                raise InputError("Final repository state differs from the verified decision")
            result["final_git"] = _state(final)
            result["status"] = "COMPLETE"
            result["stop_phase"] = None
            current_id = None
    except KeyboardInterrupt:
        result["status"] = "INTERRUPTED"
        result["stopped_task_id"] = current_id
        reasons.append("User interrupted execution")
    except Exception as exc:
        result["status"] = "STOPPED" if started else "STOPPED_BEFORE_EXECUTION"
        result["stopped_task_id"] = current_id
        reasons.append(f"{type(exc).__name__}: {exc}")
    finally:
        result["tasks_not_started"] = [t for t in result["approved_task_order"] if t not in started]
        if root is not None:
            try:
                final = git_verifier.inspect_git(root)
                prior = result["final_git"]
                result["final_git"] = _state(final)
                if result["status"] == "COMPLETE" and (final.errors or result["final_git"] != prior):
                    result["status"] = "STOPPED"
                    result["stop_phase"] = "final_state"
                    reasons.extend(final.errors or ["Final repository state changed"])
            except (Exception, KeyboardInterrupt) as exc:
                if isinstance(exc, KeyboardInterrupt):
                    result["status"] = "INTERRUPTED"
                    result["stop_phase"] = "final_state"
                if result["status"] == "COMPLETE":
                    result["status"] = "STOPPED"
                    result["stop_phase"] = "final_state"
                reasons.append(f"Final Git inspection failed: {type(exc).__name__}")
        result["completed_at"] = _now()
        if directory is not None:
            try:
                _write_json(directory / "batch-result.json", result)
            except (Exception, KeyboardInterrupt) as exc:
                if isinstance(exc, KeyboardInterrupt):
                    result["status"] = "INTERRUPTED"
                    result["stop_phase"] = "evidence"
                if result["status"] == "COMPLETE":
                    result["status"] = "STOPPED"
                    result["stop_phase"] = "evidence"
                reasons.append(f"Could not retain batch result: {type(exc).__name__}")
    return result
