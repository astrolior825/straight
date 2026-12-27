"""Durable V2 child checkpoints. Initialization reserves state only and never executes tasks."""
from copy import deepcopy
from datetime import datetime
import os
from pathlib import Path
import tempfile
import uuid

import child_binding as cb
import contracts
import recovery_verifier as recovery
import resume_claim as rc
import state_store as ss


def _uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _reference(value):
    ss.validate_ref(value)
    path = Path(value["path"])
    ss.require(".." not in path.parts and str(path) == value["path"], "Noncanonical reference")


def _lineage(value):
    ss.fields(value, "parent_execution_id parent_checkpoint parent_revision resume_claim resume_claim_id "
              "child_binding child_binding_id authorized_resume_task_id authorization_sha256")
    ss.require(all(_uuid(value[k]) for k in ("parent_execution_id", "resume_claim_id", "child_binding_id"))
               and type(value["parent_revision"]) is int and value["parent_revision"] >= 1
               and ss.text(value["authorized_resume_task_id"]) and ss.hash_ok(value["authorization_sha256"]),
               "Invalid child lineage")
    for key in ("parent_checkpoint", "resume_claim", "child_binding"):
        _reference(value[key])


def validate(state):
    """Validate V2 independently of filesystem state. References are verified at storage boundaries."""
    ss.fields(state, "schema_version execution_id batch_id manifest original_manifest prompts original_prompts "
              "task_order model reasoning_effort repository expected_branch lineage initial_head resume_head "
              "last_verified_head last_git current_task_id tasks status stop_phase stop_reasons created_at "
              "updated_at revision")
    ss.require(type(state["schema_version"]) is int and state["schema_version"] == 2, "Unsupported child schema")
    _lineage(state["lineage"])
    ss.require(_uuid(state["execution_id"]) and state["execution_id"] != state["lineage"]["parent_execution_id"],
               "Invalid child execution ID")
    _reference(state["manifest"])
    _reference(state["original_manifest"])
    ss.require(state["manifest"]["sha256"] == state["original_manifest"]["sha256"], "Manifest digest mismatch")
    order = state["task_order"]
    ss.require(type(order) is list and order and all(ss.text(t) for t in order)
               and len(set(order)) == len(order), "Invalid task order")
    for key in ("prompts", "original_prompts"):
        ss.require(type(state[key]) is list and len(state[key]) == len(order), "Invalid prompt list")
        for task_id, prompt in zip(order, state[key]):
            ss.fields(prompt, "task_id reference")
            ss.require(prompt["task_id"] == task_id, "Prompt order mismatch")
            _reference(prompt["reference"])
    ss.require(all(a["reference"]["sha256"] == b["reference"]["sha256"]
                   for a, b in zip(state["prompts"], state["original_prompts"])), "Prompt digest mismatch")
    ss.require(type(state["tasks"]) is list and len(state["tasks"]) == len(order), "Invalid task records")
    inherited = []
    prefix_open = True
    projected_tasks = []
    for task_id, task in zip(order, state["tasks"]):
        ss.fields(task, "task_id status generated_prompt decision inheritance")
        status = task["status"]
        ss.require(task["task_id"] == task_id and status in ss.STATES | {"INHERITED"}, "Invalid task state")
        source = task["inheritance"]
        if status == "INHERITED":
            ss.require(prefix_open, "Inherited tasks must form a prefix")
            ss.fields(source, "source_execution_id source_checkpoint source_task_id verified_decision verified_final_head")
            ss.require(_uuid(source["source_execution_id"]) and source["source_task_id"] == task_id
                       and ss.head_ok(source["verified_final_head"]), "Invalid inherited source")
            _reference(source["source_checkpoint"])
            _reference(source["verified_decision"])
            ss.require(type(task["decision"]) is dict and
                       source["verified_decision"] == task["decision"]["evidence"] and
                       source["verified_final_head"] == task["decision"]["final_head"],
                       "Inherited decision mismatch")
            inherited.append(task)
        else:
            prefix_open = False
            ss.require(source is None, "New task cannot have inherited evidence")
        projected_tasks.append({k: ("VERIFIED" if k == "status" and status == "INHERITED" else task[k])
                                for k in ("task_id", "status", "generated_prompt", "decision")})
    ss.require(len(inherited) < len(order) and
               state["lineage"]["authorized_resume_task_id"] == order[len(inherited)],
               "Authorized task must follow inherited prefix")
    expected_resume = inherited[-1]["inheritance"]["verified_final_head"] if inherited else state["initial_head"]
    ss.require(ss.head_ok(state["resume_head"]) and state["resume_head"] == expected_resume, "Resume HEAD mismatch")
    # Reuse V1's task ordering, decision, Git, timestamp and batch invariants.
    projection = {k: state[k] for k in (
        "execution_id", "batch_id", "manifest", "prompts", "task_order", "model", "reasoning_effort",
        "repository", "expected_branch", "initial_head", "last_verified_head", "last_git", "current_task_id",
        "status", "stop_phase", "stop_reasons", "created_at", "updated_at", "revision")}
    projection.update(schema_version=1, tasks=projected_tasks)
    ss.validate(projection)
    return state


def _directory(parent, child_id):
    ss.require(_uuid(child_id), "Invalid child identity")
    return parent / "children" / child_id


def _regular_directory(path):
    recovery.regular(path, directory=True, private=True)
    return path


def _read_reference(path):
    return {"path": str(path), "sha256": ss.digest(path.read_bytes())}


def initialize_child(context, parent_checkpoint, binding, *, original_manifest):
    """Create exactly one child checkpoint. Returns its canonical path and initial state."""
    try:
        parent, _, _ = rc.validate_active_claim(context, parent_checkpoint)
        with ss.parent_record_lock(parent, lock=context.lock) as root:
            ss.require(root == parent, "Parent record root changed")
            parent, claim, bound = cb.validate_durable_binding(context, parent_checkpoint, binding)
            assessment = recovery._assess_recovery(parent_checkpoint, original_manifest=original_manifest,
                                                   lock=context.lock)
            ss.require(rc._snapshot(assessment) == rc._snapshot(context.assessment),
                       "Original manifest or recovery state changed")
            recovery._check_authorization(rc.authorization_from_claim(claim), assessment)
            ss.require(assessment["classification"] == "ELIGIBLE", "Parent is not eligible")
            source = ss.load(parent_checkpoint)
            ss.require(ss.digest(Path(parent_checkpoint).read_bytes()) == claim["parent_checkpoint_sha256"]
                       and source["execution_id"] == claim["parent_execution_id"]
                       and source["revision"] == claim["parent_checkpoint_revision"], "Parent changed")
            prefix = assessment["verified_completed_prefix"]
            ss.require(prefix == source["task_order"][:len(prefix)] and
                       all(t["status"] == "VERIFIED" for t in source["tasks"][:len(prefix)]),
                       "Invalid verified prefix")
            meta = contracts.parse_json((parent / "approved-inputs.json").read_text(encoding="utf-8"))
            original_prompts = [{"task_id": task_id, "reference": {"path": path,
                "sha256": source["prompts"][i]["reference"]["sha256"]}}
                for i, (task_id, path) in enumerate(zip(source["task_order"], meta["prompt_references"]))]
            lineage = dict(parent_execution_id=source["execution_id"],
                           parent_checkpoint=_read_reference(Path(parent_checkpoint)),
                           parent_revision=source["revision"],
                           resume_claim=_read_reference(parent / "resume-claim.json"),
                           resume_claim_id=claim["claim_id"],
                           child_binding=_read_reference(parent / "child-binding.json"),
                           child_binding_id=bound["binding_id"],
                           authorized_resume_task_id=claim["authorized_resume_task_id"],
                           authorization_sha256=claim["authorization_sha256"])
            tasks = []
            for i, task in enumerate(source["tasks"]):
                if i < len(prefix):
                    item = deepcopy(task)
                    item["status"] = "INHERITED"
                    item["inheritance"] = dict(source_execution_id=source["execution_id"],
                        source_checkpoint=deepcopy(lineage["parent_checkpoint"]), source_task_id=task["task_id"],
                        verified_decision=deepcopy(task["decision"]["evidence"]),
                        verified_final_head=task["decision"]["final_head"])
                else:
                    item = dict(task_id=task["task_id"], status="NOT_STARTED", generated_prompt=None,
                                decision=None, inheritance=None)
                tasks.append(item)
            stamp = ss.now()
            state = {k: deepcopy(source[k]) for k in ("batch_id", "manifest", "prompts", "task_order",
                "model", "reasoning_effort", "repository", "expected_branch", "initial_head")}
            state.update(schema_version=2, execution_id=bound["child_execution_id"],
                         original_manifest=_read_reference(Path(original_manifest)), original_prompts=original_prompts,
                         lineage=lineage, resume_head=claim["expected_recovery_head"],
                         last_verified_head=claim["expected_recovery_head"], last_git=assessment["observed_git"],
                         current_task_id=prefix[-1] if prefix else None, tasks=tasks, status="ACTIVE",
                         stop_phase=None, stop_reasons=[], created_at=stamp, updated_at=stamp, revision=1)
            validate(state)
            rc._begin_child_initialization(context)
            children = parent / "children"
            try:
                children.mkdir(mode=0o700)
                rc._sync_directory(parent)
            except FileExistsError:
                _regular_directory(children)
            directory = _directory(parent, bound["child_execution_id"])
            # Exclusive mkdir also blocks partially initialized directories.
            directory.mkdir(mode=0o700)
            rc._sync_directory(children)
            path = directory / "checkpoint.json"
            ss.require_repository_lock(context.lock, state["repository"]["common_dir"])
            with ss._lock_record_directory(directory):
                rc._publish_exclusive(path, ss.encode(state), staging_prefix=".child-checkpoint-")
            return path, state
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ss.StateError(f"Child initialization failed or is uncertain; Main PM review required: {exc}") from exc


def load(path):
    try:
        return validate(contracts.parse_json(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ss.StateError(f"Invalid child checkpoint: {exc}") from exc


def _verify_storage(path, state, lock):
    lineage = state["lineage"]
    parent_path = Path(lineage["parent_checkpoint"]["path"])
    parent = rc._parent_directory(parent_path)
    expected = _directory(parent, state["execution_id"]) / "checkpoint.json"
    ss.require(Path(path) == expected, "Noncanonical child checkpoint")
    _regular_directory(parent / "children")
    _regular_directory(expected.parent)
    recovery.regular(path, within=expected.parent, private=True)
    ss.require(not any(expected.parent.glob(".child-checkpoint-*")) and
               not any(expected.parent.glob(".child-update-*")) and
               not any(expected.parent.glob(".child-evidence-*")), "Unresolved child staging record")
    ss.require_repository_lock(lock, state["repository"]["common_dir"])
    for key, filename in (("parent_checkpoint", "checkpoint.json"), ("resume_claim", "resume-claim.json"),
                          ("child_binding", "child-binding.json")):
        ref = lineage[key]
        actual = recovery.regular(parent / filename, within=parent, private=True)
        ss.require(ref == _read_reference(actual), "Parent control record changed")
    claim = rc.validate_claim(contracts.parse_json((parent / "resume-claim.json").read_text()))
    bound = cb.validate_binding(contracts.parse_json((parent / "child-binding.json").read_text()))
    source = ss.load(parent_path)
    ss.require(source["execution_id"] == lineage["parent_execution_id"] == claim["parent_execution_id"]
               and source["revision"] == lineage["parent_revision"] == claim["parent_checkpoint_revision"]
               and claim["parent_checkpoint_sha256"] == lineage["parent_checkpoint"]["sha256"]
               and claim["claim_id"] == lineage["resume_claim_id"] == bound["resume_claim_id"]
               and bound["binding_id"] == lineage["child_binding_id"]
               and bound["resume_claim_sha256"] == lineage["resume_claim"]["sha256"]
               and bound["child_execution_id"] == state["execution_id"]
               and bound["parent_execution_id"] == source["execution_id"]
               and bound["parent_checkpoint_revision"] == source["revision"]
               and bound["parent_checkpoint_sha256"] == lineage["parent_checkpoint"]["sha256"]
               and bound["authorization_sha256"] == claim["authorization_sha256"] == lineage["authorization_sha256"]
               and bound["authorized_resume_task_id"] == claim["authorized_resume_task_id"] == lineage["authorized_resume_task_id"]
               and bound["expected_recovery_head"] == claim["expected_recovery_head"] == state["resume_head"]
               and bound["repository"] == claim["repository"] == state["repository"]
               and bound["batch_id"] == claim["batch_id"] == state["batch_id"]
               and bound["approved_manifest_digest"] == claim["approved_manifest_digest"] == state["manifest"]["sha256"],
               "Child lineage disagrees with parent controls")
    for key in ("batch_id", "manifest", "prompts", "task_order", "model", "reasoning_effort", "repository",
                "expected_branch", "initial_head"):
        ss.require(state[key] == source[key], "Original parent input changed")
    meta_path = recovery.regular(parent / "approved-inputs.json", within=parent)
    meta = contracts.parse_json(meta_path.read_text(encoding="utf-8"))
    ss.require(state["original_manifest"] == {"path": meta["manifest_reference"],
               "sha256": source["manifest"]["sha256"]} and
               len(meta["prompt_references"]) == len(source["prompts"]) and
               state["original_prompts"] == [
                   {"task_id": p["task_id"], "reference": {"path": path, "sha256": p["reference"]["sha256"]}}
                   for p, path in zip(source["prompts"], meta["prompt_references"])],
               "Original input references changed")
    for index, task in enumerate(state["tasks"]):
        if task["status"] == "INHERITED":
            original = source["tasks"][index]
            inherited = task["inheritance"]
            ss.require(original["status"] == "VERIFIED" and
                       task["generated_prompt"] == original["generated_prompt"] and task["decision"] == original["decision"]
                       and inherited["source_execution_id"] == source["execution_id"]
                       and inherited["source_checkpoint"] == lineage["parent_checkpoint"]
                       and inherited["source_task_id"] == original["task_id"], "Inherited evidence changed")
    return expected.parent


def _replace_checkpoint(path, data):
    # The pending marker blocks subsequent writes after an interrupted update.
    marker = path.parent / ".child-update-pending"
    rc._publish_exclusive(marker, b"checkpoint update pending\n", staging_prefix=".child-update-")
    fd, name = tempfile.mkstemp(prefix=".child-update-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        rc._sync_directory(path.parent)
        os.unlink(marker)
        rc._sync_directory(path.parent)
    except (OSError, ValueError) as exc:
        raise ss.StateError("Child checkpoint persistence uncertain; Main PM review required") from exc


def transition(state, task_id, status):
    updated = deepcopy(state)
    task = next((t for t in updated["tasks"] if t["task_id"] == task_id), None)
    ss.require(task is not None and status in ss.TRANSITIONS.get(task["status"], set()), "Invalid child transition")
    task["status"] = status
    updated["current_task_id"] = task_id
    return updated


class ChildStore:
    """Update an initialized canonical V2 record while retaining the repository lock."""
    def __init__(self, checkpoint):
        self.path = Path(checkpoint)

    def save(self, state, *, lock):
        validate(state)
        directory = _verify_storage(self.path, state, lock)
        with ss.parent_record_lock(directory, lock=lock) as root:
            ss.require(root == directory, "Child record boundary changed")
            ss.require_unclaimed(root)
            _verify_storage(self.path, state, lock)
            previous = load(self.path)
            ss.require(previous["status"] == "ACTIVE" and state["revision"] == previous["revision"],
                       "Terminal or stale child checkpoint")
            mutable = {"tasks", "status", "stop_phase", "stop_reasons", "last_verified_head", "last_git",
                       "current_task_id", "revision", "updated_at"}
            ss.require(all(state[k] == previous[k] for k in state if k not in mutable), "Immutable child field changed")
            changes = [(old, new) for old, new in zip(previous["tasks"], state["tasks"])
                       if old["status"] != new["status"]]
            ss.require(len(changes) <= 1, "Persist each task transition separately")
            for index, (old, new) in enumerate(zip(previous["tasks"], state["tasks"])):
                if old["status"] == "NOT_STARTED" and new["status"] == "RUNNING":
                    ss.require(all(t["status"] in {"INHERITED", "VERIFIED"} for t in previous["tasks"][:index]),
                               "Predecessor was not previously verified")
                ss.require(old["task_id"] == new["task_id"] and
                           (old["status"] == new["status"] or new["status"] in ss.TRANSITIONS.get(old["status"], set())),
                           "Invalid child task transition")
                if old["status"] not in {"NOT_STARTED", "RUNNING"}:
                    ss.require(old == new, "Terminal or inherited task changed")
                for key in ("inheritance", "generated_prompt", "decision"):
                    if old[key] is not None:
                        ss.require(old[key] == new[key], "Recorded child evidence changed")
            updated = deepcopy(state)
            updated["revision"] += 1
            updated["updated_at"] = ss.now()
            validate(updated)
            _replace_checkpoint(self.path, ss.encode(updated))
            return updated

    def evidence(self, name, value, *, lock):
        state = load(self.path)
        directory = _verify_storage(self.path, state, lock)
        ss._ordinary_name(name)
        ss.require(not name.casefold().startswith((".child-", "children")), "Reserved child filename")
        with ss.parent_record_lock(directory, lock=lock) as root:
            ss.require(root == directory, "Child record boundary changed")
            ss.require_unclaimed(root)
            state = load(self.path)
            _verify_storage(self.path, state, lock)
            ss.require(state["status"] == "ACTIVE", "Terminal child checkpoint")
            path = directory / name
            ss.require(not os.path.lexists(path), "Evidence already exists")
            rc._publish_exclusive(path, ss.encode(value), staging_prefix=".child-evidence-")
            return _read_reference(path)
