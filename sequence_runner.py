"""Synchronous execution of an approved task-level batch.

The in-memory snapshot is immutable. Evidence is retained locally, without
implementing recovery or automatically starting any unapproved task.
"""

from __future__ import annotations

from contextlib import ExitStack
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
import state_store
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
              state_root: Path | None = None,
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
    stack = ExitStack()
    store = None
    saved = None
    checkpoint_failed = False

    def persist(candidate):
        nonlocal saved, checkpoint_failed
        try:
            saved = store.save(candidate)
        except (Exception, KeyboardInterrupt):
            checkpoint_failed = True
            raise

    def retain(name, value):
        nonlocal checkpoint_failed
        try:
            return store.evidence(name, value)
        except (Exception, KeyboardInterrupt):
            checkpoint_failed = True
            raise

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
        stack.enter_context(state_store.repository_lock(initial.state.common_dir))
        # Recheck under the lock, including repository identity.
        locked = git_verifier.verify_pre(root, expected_branch=batch["expected_branch"],
                                         expected_head=initial.state.head, allowed_scope=first["allowed_scope"])
        if not locked.ok or not _same_repository(initial.state, locked.state):
            raise InputError("Repository changed while acquiring execution lock")
        initial = locked
        state_store.safe_origin(_state(initial.state))
        for task in batch["tasks"][1:]:
            scope_check = git_verifier.verify_pre(root, expected_branch=batch["expected_branch"],
                                                  expected_head=initial.state.head,
                                                  allowed_scope=task["allowed_scope"])
            if not scope_check.ok or not _same_repository(initial.state, scope_check.state):
                raise InputError(f"Invalid initial scope for {task['task_id']}: " + "; ".join(scope_check.reasons))
        result["final_git"] = _state(initial.state)
        result["last_verified_head"] = initial.state.head
        # evidence_root remains a compatible explicit storage location.
        base = Path(state_root or evidence_root or state_store.default_root()).resolve()
        if base.is_relative_to(root):
            raise InputError("Execution directory must be outside the target repository")
        state_store.private_dir(base)
        directory = Path(tempfile.mkdtemp(prefix="straight-batch-", dir=base))
        state_store.sync_dir(base)
        result["execution_directory"] = str(directory)
        store = state_store.Store(directory)
        inputs = snapshot.digests()
        inputs["manifest_reference"] = str(snapshot.manifest_resolved)
        inputs["prompt_references"] = [str(p.resolved) for p in snapshot.prompts]
        retain("approved-inputs.json", inputs)
        state_store.atomic_write(directory / "approved-manifest.json", snapshot.manifest_content)
        prompt_dir = directory / "prompts"
        prompt_dir.mkdir(mode=0o700)
        approved_dir = directory / "approved-prompts"
        approved_dir.mkdir(mode=0o700)
        prompt_refs = []
        for i, prompt in enumerate(snapshot.prompts, 1):
            copy = approved_dir / f"{i:04d}.md"
            state_store.atomic_write(copy, prompt.content)
            prompt_refs.append({"task_id": prompt.task_id, "reference": state_store.ref(copy)})
        candidate = state_store.new_state(batch, state_store.ref(directory / "approved-manifest.json"),
                                          prompt_refs, _state(initial.state))
        persist(candidate)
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
            state_store.atomic_write(generated, prompt_bytes)
            effective = deepcopy(context.batch)
            effective["tasks"][0]["prompt_file"] = str(generated)
            snapshot.check()
            if generated.read_bytes() != prompt_bytes:
                raise InputError("Generated prompt changed before launch")
            result["stop_phase"] = "checkpoint"
            candidate = state_store.transition(saved, current_id, "RUNNING")
            candidate["tasks"][index]["generated_prompt"] = state_store.ref(generated)
            persist(candidate)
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
            result["stop_phase"] = "checkpoint"
            # Do not persist credential-bearing Git configuration in the decision archive.
            for git in (decision.get("final_git"),
                        (decision.get("pre_git") or {}).get("state"),
                        (decision.get("post_git") or {}).get("state")):
                if git:
                    state_store.safe_origin(git)
            execution = decision.get("execution_evidence")
            evidence_files = []
            if execution:
                evidence_dir = Path(execution["directory"])
                if execution.get("metadata_file"):
                    evidence_dir = evidence_dir.parent
                evidence_files = state_store.sync_evidence_tree(evidence_dir, directory)
            decision_ref = retain(f"decision-{index + 1:04d}.json", decision)
            candidate = deepcopy(saved)
            final_git = decision.get("final_git")
            final_head = final_git.get("head") if isinstance(final_git, dict) else None
            candidate["tasks"][index]["decision"] = {
                "implementation_verified": decision.get("implementation_verified") is True,
                "can_proceed": decision.get("can_proceed") is True,
                "stop_reasons": list(decision.get("stop_reasons") or []),
                "evidence": decision_ref, "evidence_files": evidence_files, "final_head": final_head,
            }
            persist(candidate)
            if (decision.get("implementation_verified") is not True or decision.get("can_proceed") is not True
                    or decision.get("stop_reasons") != []):
                result["status"] = "INTERRUPTED" if _interrupted(decision) else (
                    "STOPPED" if started else "STOPPED_BEFORE_EXECUTION")
                result["stopped_task_id"] = current_id
                reasons.extend(decision.get("stop_reasons") or ["Execution gate did not authorize progression"])
                result["stop_phase"] = "execution"
                candidate = state_store.transition(saved, current_id,
                    "INTERRUPTED" if result["status"] == "INTERRUPTED" else "STOPPED")
                persist(candidate)
                break
            # Revalidate the complete gate evidence and its task-specific contract.
            handoff = task_context.build_predecessor_handoff(batch, current_id, decision)
            candidate = state_store.transition(saved, current_id, "VERIFIED")
            candidate["last_verified_head"] = handoff.final_head
            candidate["last_git"] = state_store.git_record(decision["final_git"])
            persist(candidate)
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
        if saved is not None and saved["status"] == "ACTIVE" and not checkpoint_failed:
            try:
                candidate = deepcopy(saved)
                if result["status"] == "COMPLETE":
                    candidate["status"] = "COMPLETE"
                else:
                    terminal = "INTERRUPTED" if result["status"] == "INTERRUPTED" else "STOPPED"
                    running = next((t for t in candidate["tasks"] if t["status"] == "RUNNING"), None)
                    if running:
                        task_status = "INTERRUPTED" if terminal == "INTERRUPTED" else "UNKNOWN"
                        candidate = state_store.transition(candidate, running["task_id"], task_status)
                    candidate["status"] = terminal
                    candidate["stop_phase"] = result["stop_phase"] or "execution"
                    candidate["stop_reasons"] = reasons.copy() or ["Execution stopped"]
                # Keep the last usable observed Git state, even on a blocked transition.
                if result["final_git"]:
                    try:
                        observed = state_store.git_record(result["final_git"])
                        state_store.validate_git(observed)
                        candidate["last_git"] = observed
                    except (ValueError, KeyError, TypeError):
                        pass
                persist(candidate)
            except (Exception, KeyboardInterrupt) as exc:
                result["status"] = "STOPPED"
                result["stop_phase"] = "checkpoint"
                reasons.append(f"Final checkpoint failed: {type(exc).__name__}: {exc}")
        if checkpoint_failed:
            result["status"] = "STOPPED"
            result["stop_phase"] = "checkpoint"
            reasons.append("Checkpoint persistence failed; task outcome may be uncertain")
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
        stack.close()
    return result
