"""Read-only historical lineage verification. This module never authorizes recovery."""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import subprocess
import uuid

import child_binding as binding
import child_state_store as child
import contracts
import execution_verifier
import git_verifier
import recovery_verifier as evidence
import resume_claim as claim
import state_store as ss
import task_context

# Includes the supplied checkpoint and the V1 root.
MAX_GENERATIONS = 32


class LineageError(ValueError):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def _need(condition, kind, message):
    if not condition:
        raise LineageError(kind, message)


def _canonical_file(path, *, within=None):
    path = evidence.regular(path, within=within, private=True)
    _need(path == path.resolve(strict=True) and path.stat().st_nlink == 1,
          "INVALID_PATH", "Checkpoint or control path is not canonical")
    return path


def _uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _location(path, version):
    directory = path.parent
    _need(path.name == "checkpoint.json", "INVALID_PATH", "Unexpected checkpoint filename")
    if version == 1:
        _need(directory.name.startswith("straight-batch-"), "INVALID_PATH", "Invalid V1 root location")
    else:
        _need(_uuid(directory.name) and directory.parent.name == "children",
              "INVALID_PATH", "Invalid child location")
    return directory


def _staging(directory):
    prefixes = (".resume-claim-", ".child-binding-", ".child-checkpoint-", ".child-update-",
                ".child-evidence-", ".checkpoint-")
    _need(not any(p.name.casefold().startswith(prefixes) for p in directory.iterdir()),
          "UNRESOLVED_STAGING", "Unresolved checkpoint or recovery staging record")


def _reference(path):
    return {"path": str(path), "sha256": ss.digest(path.read_bytes())}


def _load(path):
    raw = path.read_bytes()
    value = contracts.parse_json(raw.decode("utf-8"))
    _need(type(value) is dict and type(value.get("schema_version")) is int,
          "INVALID_STATE", "Missing checkpoint version")
    version = value["schema_version"]
    _need(version in (1, 2), "INVALID_STATE", "Unsupported checkpoint version")
    _location(path, version)
    evidence.regular(path.parent, directory=True, private=True)
    _staging(path.parent)
    (ss.validate if version == 1 else child.validate)(value)
    return value, ss.digest(raw)


def _edge(current, current_path, parent, parent_path, parent_digest):
    line = current["lineage"]
    directory = parent_path.parent
    _need(current_path.parent == directory / "children" / current["execution_id"],
          "INVALID_PATH", "Child is outside its canonical parent namespace")
    _need(line["parent_checkpoint"] == {"path": str(parent_path), "sha256": parent_digest}
          and line["parent_execution_id"] == parent["execution_id"]
          and line["parent_revision"] == parent["revision"], "LINEAGE_MISMATCH", "Parent identity or digest mismatch")
    claim_path = _canonical_file(directory / "resume-claim.json", within=directory)
    binding_path = _canonical_file(directory / "child-binding.json", within=directory)
    _need(line["resume_claim"] == _reference(claim_path) and line["child_binding"] == _reference(binding_path),
          "LINEAGE_MISMATCH", "Control reference or digest mismatch")
    raw_claim, raw_binding = claim_path.read_bytes(), binding_path.read_bytes()
    c = claim.validate_claim(contracts.parse_json(raw_claim.decode("utf-8")))
    b = binding.validate_binding(contracts.parse_json(raw_binding.decode("utf-8")))
    _need(raw_claim == ss.encode(c) and raw_binding == ss.encode(b), "LINEAGE_MISMATCH",
          "Noncanonical control encoding")
    _need(c["claim_id"] == line["resume_claim_id"] == b["resume_claim_id"]
          and b["binding_id"] == line["child_binding_id"]
          and b["resume_claim_sha256"] == ss.digest(raw_claim)
          and b["child_execution_id"] == current["execution_id"]
          and c["parent_execution_id"] == b["parent_execution_id"] == parent["execution_id"]
          and c["parent_checkpoint_revision"] == b["parent_checkpoint_revision"] == parent["revision"]
          and c["parent_checkpoint_sha256"] == b["parent_checkpoint_sha256"] == parent_digest
          and c["authorization_sha256"] == b["authorization_sha256"] == line["authorization_sha256"]
          and c["authorized_resume_task_id"] == b["authorized_resume_task_id"] == line["authorized_resume_task_id"]
          and c["expected_recovery_head"] == b["expected_recovery_head"] == current["resume_head"]
          and parent["last_verified_head"] == current["resume_head"]
          and c["repository"] == b["repository"] == parent["repository"] == current["repository"]
          and c["batch_id"] == b["batch_id"] == parent["batch_id"] == current["batch_id"]
          and c["approved_manifest_digest"] == b["approved_manifest_digest"] == parent["manifest"]["sha256"]
          == current["manifest"]["sha256"], "LINEAGE_MISMATCH", "Claim and binding disagree")
    prefix = _completed(parent)
    _need(len(prefix) < len(parent["task_order"]) and
          line["authorized_resume_task_id"] == parent["task_order"][len(prefix)],
          "LINEAGE_MISMATCH", "Authorized task is not the parent frontier")
    _need(evidence.clean(parent["last_git"]) and parent["last_git"]["head"] == current["resume_head"],
          "HEAD_MISMATCH", "Parent recovery Git record is not clean at the resume HEAD")
    return prefix


def _completed(state):
    return [t for t in state["tasks"] if t["status"] in {"INHERITED", "VERIFIED"}]


def _inspect_task(state, directory, index, batch, prompts, expected_head, previous):
    task = state["tasks"][index]
    task_id = task["task_id"]
    generated = evidence.checked_ref(task["generated_prompt"], directory, directory / "prompts" / f"{index+1:04d}.md")
    handoff = (task_context.build_predecessor_handoff(batch, batch["tasks"][index-1]["task_id"], previous)
               if index else None)
    _need(generated.read_bytes() == task_context.format_prompt(prompts[index], handoff).encode(),
          "EVIDENCE_MISMATCH", "Generated prompt differs from approved handoff")
    decision, metadata, inventory = evidence.inventory_for(task, directory, index + 1)
    evidence.check_git_history(decision, state, batch["tasks"][index], expected_head)
    evidence.check_cli(metadata, batch, batch["tasks"][index], inventory)
    inspected = execution_verifier.inspect_execution(metadata, batch, task_id,
                                                     frozenset(batch["tasks"][index]["required_mcp"]))
    _need(not inspected["failures"] and inspected["result"] == decision["reported_result"]
          and inspected["warnings"] == decision["execution_warnings"]
          and inspected["failures"] == decision["execution_failures"],
          "EVIDENCE_MISMATCH", "Independent execution evidence disagrees")
    task_context.build_predecessor_handoff(batch, task_id, decision)
    _need(evidence.clean(decision["final_git"]), "HEAD_MISMATCH", "Verified task left a dirty Git state")
    return decision


@contextmanager
def _owned_lock(common, supplied):
    with ExitStack() as stack:
        try:
            lock = stack.enter_context(ss.repository_lock(common)) if supplied is None else supplied
            ss.require_repository_lock(lock, common)
        except (OSError, ValueError) as exc:
            raise LineageError("LOCK_UNAVAILABLE", str(exc)) from exc
        yield lock


def _historical_frontier(state, directory, batch, prompts, sources):
    """Check the consumed claim's historical frontier without assessing today's eligibility."""
    index = len(sources)
    _need(index < len(state["tasks"]) and state["status"] != "COMPLETE",
          "LINEAGE_MISMATCH", "Parent has no recoverable frontier")
    task = state["tasks"][index]
    if task["status"] == "NOT_STARTED":
        return
    _need(task["status"] in {"STOPPED", "INTERRUPTED"} and task["decision"] is not None,
          "LINEAGE_MISMATCH", "Parent has an unresolved task outcome")
    generated = evidence.checked_ref(task["generated_prompt"], directory, directory / "prompts" / f"{index+1:04d}.md")
    previous = sources[-1]["decision"] if sources else None
    handoff = (task_context.build_predecessor_handoff(batch, batch["tasks"][index-1]["task_id"], previous)
               if index else None)
    _need(generated.read_bytes() == task_context.format_prompt(prompts[index], handoff).encode(),
          "EVIDENCE_MISMATCH", "Historical frontier prompt differs")
    decision, metadata, inventory = evidence.inventory_for(task, directory, index + 1)
    evidence.check_git_history(decision, state, batch["tasks"][index], state["last_verified_head"])
    evidence.check_cli(metadata, batch, batch["tasks"][index], inventory)
    _need(evidence.recoverable_before_turn(decision, metadata, inventory),
          "LINEAGE_MISMATCH", "Parent frontier lacks pre-turn evidence")
    inspected = execution_verifier.inspect_execution(metadata, batch, task["task_id"],
                                                     frozenset(batch["tasks"][index]["required_mcp"]))
    _need(inspected["result"] == decision["reported_result"]
          and inspected["failures"] == decision["execution_failures"]
          and inspected["warnings"] == decision["execution_warnings"]
          and decision["stop_reasons"] == ["Execution evidence: " + f["kind"] for f in inspected["failures"]],
          "EVIDENCE_MISMATCH", "Historical frontier evidence disagrees")


def _verify(checkpoint, original_manifest, supplied_lock):
    path = _canonical_file(checkpoint)
    current, _ = _load(path)
    common = current["repository"]["common_dir"]
    try:
        with _owned_lock(common, supplied_lock) as lock:
            ss.require_repository_lock(lock, common)
            # Re-read after locking, then require the same repository identity.
            chain, seen_paths, seen_ids = [], set(), set()
            cursor = path
            while True:
                _need(cursor not in seen_paths, "CYCLE", "Repeated checkpoint in ancestry")
                _need(len(chain) < MAX_GENERATIONS, "LIMIT_EXCEEDED", "Lineage traversal limit exceeded")
                cursor = _canonical_file(cursor)
                state, digest = _load(cursor)
                ss.require_repository_lock(lock, state["repository"]["common_dir"])
                _need(state["execution_id"] not in seen_ids, "REPEATED_IDENTITY", "Repeated execution identity")
                seen_paths.add(cursor)
                seen_ids.add(state["execution_id"])
                chain.append((cursor, state, digest))
                if state["schema_version"] == 1:
                    break
                parent_ref = state["lineage"]["parent_checkpoint"]
                next_path = Path(parent_ref["path"])
                _need(next_path not in seen_paths, "CYCLE", "Cyclic parent checkpoint reference")
                expected = cursor.parent.parent.parent / "checkpoint.json"
                _need(next_path == expected, "INVALID_PATH", "Noncanonical parent reference")
                cursor = next_path
            chain.reverse()
            root_path, root, _ = chain[0]
            for file, state, _ in chain:
                evidence.regular(file, within=root_path.parent, private=True)
                if state["schema_version"] == 2:
                    evidence.regular(file.parent.parent, within=root_path.parent, directory=True, private=True)
            evidence.require_local_git(root["repository"]["root"])
            observed = git_verifier.inspect_git(root["repository"]["root"])
            from execution_verifier import _plain
            _need(not observed.errors and evidence.repo_identity(_plain(observed), root),
                  "REPOSITORY_MISMATCH", "Current repository identity differs")
            ss.require_repository_lock(lock, observed.common_dir)
            _need(git_verifier._git(Path(root["repository"]["root"]), "cat-file", "-t",
                                    root["initial_head"]).strip() == b"commit",
                  "HEAD_MISMATCH", "Original initial HEAD is not a commit")
            batch, prompts = evidence.inputs(root, root_path.parent, original_manifest)
            meta = evidence.read_json(evidence.regular(root_path.parent / "approved-inputs.json", within=root_path.parent))
            original_ref = _reference(Path(original_manifest))
            original_prompts = [{"task_id": p["task_id"], "reference": {
                "path": original, "sha256": p["reference"]["sha256"]}}
                for p, original in zip(root["prompts"], meta["prompt_references"])]
            ancestry, inherited_results, newly_verified, checks = [], [], [], []
            sources = []
            previous_state = previous_path = previous_digest = None
            for generation, (file, state, digest) in enumerate(chain):
                _need(all(state[k] == root[k] for k in ("batch_id", "task_order", "initial_head", "model",
                      "reasoning_effort", "expected_branch", "repository", "manifest", "prompts")),
                      "INPUT_MISMATCH", "Original approved batch changed across generations")
                if generation:
                    _need(state["schema_version"] == 2 and state["original_manifest"] == original_ref
                          and state["original_prompts"] == original_prompts,
                          "INPUT_MISMATCH", "Original approval references changed")
                    parent_prefix = _edge(state, file, previous_state, previous_path, previous_digest)
                    _historical_frontier(previous_state, previous_path.parent, batch, prompts, sources)
                    count = len(parent_prefix)
                    _need(count == len(sources) and all(t["status"] == "INHERITED" for t in state["tasks"][:count])
                          and (count == len(state["tasks"]) or state["tasks"][count]["status"] != "INHERITED"),
                          "LINEAGE_MISMATCH", "Inherited prefix differs from immediate parent")
                else:
                    count = 0
                head = root["initial_head"]
                previous_decision = None
                resolved = []
                for index, task in enumerate(_completed(state)):
                    task_id = task["task_id"]
                    _need(task_id == root["task_order"][index], "HEAD_MISMATCH", "Noncontiguous completed prefix")
                    if task["status"] == "INHERITED":
                        _need(index < count, "EVIDENCE_MISMATCH", "Unexpected inherited task")
                        source = sources[index]
                        inherited = task["inheritance"]
                        _need(inherited == {"source_execution_id": source["execution_id"],
                              "source_checkpoint": source["checkpoint"], "source_task_id": task_id,
                              "verified_decision": source["summary"]["evidence"],
                              "verified_final_head": source["summary"]["final_head"]}
                              and task["generated_prompt"] == source["generated_prompt"]
                              and task["decision"] == source["summary"],
                              "EVIDENCE_MISMATCH", "Inherited evidence does not match its actual source")
                        decision = source["decision"]
                        _need(decision["pre_git"]["state"]["head"] == head, "HEAD_MISMATCH",
                              "Inherited HEAD chain is discontinuous")
                        inherited_results.append({"execution_id": state["execution_id"], "task_id": task_id,
                                                  "source_execution_id": source["execution_id"],
                                                  "source_checkpoint": source["checkpoint"]})
                    else:
                        _need(index >= count, "EVIDENCE_MISMATCH", "Inherited task relabeled as executed")
                        decision = _inspect_task(state, file.parent, index, batch, prompts, head, previous_decision)
                        source = {"execution_id": state["execution_id"],
                                  "checkpoint": {"path": str(file), "sha256": digest},
                                  "summary": task["decision"], "generated_prompt": task["generated_prompt"],
                                  "decision": decision}
                        newly_verified.append({"execution_id": state["execution_id"], "task_id": task_id,
                                               "decision": task["decision"]["evidence"],
                                               "final_head": task["decision"]["final_head"]})
                    head = decision["final_git"]["head"]
                    previous_decision = decision
                    resolved.append(source)
                    checks.append({"execution_id": state["execution_id"], "task_id": task_id,
                                   "status": "VERIFIED", "source_execution_id": source["execution_id"]})
                _need(head == state["last_verified_head"], "HEAD_MISMATCH", "Last verified HEAD differs")
                _need(all(state["last_git"][k] == root["repository"][k] for k in
                          ("root", "git_dir", "common_dir", "identity", "origin_digest")) and
                      state["last_git"]["branch"] == root["expected_branch"],
                      "REPOSITORY_MISMATCH", "Recorded repository identity or branch differs")
                if generation:
                    _need(state["resume_head"] == (resolved[count-1]["summary"]["final_head"] if count else root["initial_head"]),
                          "HEAD_MISMATCH", "Resume HEAD differs from inherited prefix")
                ancestry.append({"execution_id": state["execution_id"], "checkpoint": str(file),
                                 "sha256": digest, "revision": state["revision"], "schema_version": state["schema_version"]})
                sources = resolved
                previous_state, previous_path, previous_digest = state, file, digest
            return {"status": "VERIFIED", "classification": None, "root_execution_id": root["execution_id"],
                    "current_execution_id": chain[-1][1]["execution_id"], "ancestry": ancestry,
                    "inherited_task_sources": inherited_results, "newly_verified_tasks": newly_verified,
                    "approved_manifest_digest": root["manifest"]["sha256"],
                    "verified_completed_prefix": [t["task_id"] for t in _completed(chain[-1][1])],
                    "last_verified_head": chain[-1][1]["last_verified_head"],
                    "evidence_verification": checks, "blocking_reasons": []}
    except ss.StateError as exc:
        raise LineageError("INVALID_STATE", str(exc)) from exc


def verify_lineage(checkpoint, *, original_manifest, lock=None):
    """Verify historical ancestry without granting authorization or modifying records.

    An existing repository lock may be supplied. Otherwise one lock is held for
    the traversal. Results describe history only, regardless of current eligibility.
    """
    try:
        initial = _canonical_file(checkpoint)
        state, _ = _load(initial)
        _need(state["schema_version"] == 2, "INVALID_STATE", "Expected a V2 checkpoint")
        if lock is not None:
            try:
                ss.require_repository_lock(lock, state["repository"]["common_dir"])
            except (OSError, ValueError) as exc:
                raise LineageError("LOCK_UNAVAILABLE", str(exc)) from exc
        return _verify(initial, original_manifest, lock)
    except LineageError as exc:
        kind, reason = exc.kind, str(exc)
    except evidence.Block as exc:
        kind, reason = exc.classification, str(exc)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        kind, reason = "INVALID_STATE", f"{type(exc).__name__}: {exc}"
    return {"status": "BLOCKED", "classification": kind, "root_execution_id": None,
            "current_execution_id": None, "ancestry": [], "inherited_task_sources": [],
            "newly_verified_tasks": [], "approved_manifest_digest": None,
            "verified_completed_prefix": [], "last_verified_head": None, "evidence_verification": [],
            "blocking_reasons": [{"classification": kind, "reason": reason}]}
