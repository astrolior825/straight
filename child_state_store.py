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


def validate_revision(state):
    """Validate the exact revision implied by the V2 persistence contract.

    This checks transition shape and count, not the authenticity of evidence.
    Legacy checkpoints are never rewritten by this function.
    """
    validate(state)
    local = [t for t in state["tasks"] if t["status"] != "INHERITED"]
    completed = 0
    while completed < len(local) and local[completed]["status"] == "VERIFIED":
        completed += 1
    frontier = local[completed] if completed < len(local) else None
    status = frontier["status"] if frontier else None
    decision = frontier["decision"] if frontier else None
    batch = state["status"]
    base = 1 + 3 * completed
    if status in (None, "NOT_STARTED"):
        ss.require(batch in {"ACTIVE", "COMPLETE", "STOPPED", "INTERRUPTED"}
                   and (batch != "COMPLETE" or status is None), "Invalid batch frontier")
        expected = base + int(batch != "ACTIVE")
    elif status == "RUNNING":
        ss.require(batch == "ACTIVE", "Running task requires active batch")
        expected = base + 1 + int(decision is not None)
    else:
        ss.require(status in {"STOPPED", "INTERRUPTED", "UNKNOWN"}
                   and (decision is None or not decision["can_proceed"]), "Invalid stopped frontier")
        terminal = "INTERRUPTED" if status == "INTERRUPTED" else "STOPPED"
        ss.require(batch in {"ACTIVE", terminal}, "Task and batch termination disagree")
        expected = base + 2 + int(decision is not None) + int(batch != "ACTIVE")
    ss.require(state["revision"] == expected, "Inconsistent V2 checkpoint revision")
    return expected


def _durable_reference(reference, directory):
    try:
        ss.validate_ref(reference)
        path = recovery.checked_ref(reference, directory)
        ss.require(ss.resolve_execution_record(path.parent) == directory, "Evidence belongs to another execution")
        ss.require(path.name.casefold() not in ss.CONTROL_NAMES and
                   not path.name.casefold().startswith((".child-", *ss.RESERVED_PREFIXES)),
                   "Control file cannot be task evidence")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ss.StateError(f"Invalid durable task evidence: {exc}") from exc


def _check_persistence_event(previous, state, directory):
    """Accept one durable event and only its explicitly permitted field changes."""
    expected = deepcopy(previous)
    if state["status"] != previous["status"]:
        ss.require(previous["status"] == "ACTIVE", "Terminal checkpoint")
        expected["status"] = state["status"]
        if state["status"] in {"STOPPED", "INTERRUPTED"}:
            for key in ("stop_phase", "stop_reasons", "last_git"):
                expected[key] = state[key]
        else:
            ss.require(state["status"] == "COMPLETE", "Invalid batch transition")
        validate_candidate = dict(state, revision=previous["revision"] + 1)
        validate_revision(validate_candidate)
    else:
        changed = [i for i, (old, new) in enumerate(zip(previous["tasks"], state["tasks"])) if old != new]
        ss.require(len(changed) == 1, "Save must contain exactly one persistence event")
        index = changed[0]
        old, new = previous["tasks"][index], state["tasks"][index]
        target = expected["tasks"][index]
        if old["status"] == "NOT_STARTED" and new["status"] == "RUNNING":
            _durable_reference(new["generated_prompt"], directory)
            target.update(status="RUNNING", generated_prompt=new["generated_prompt"])
            expected["current_task_id"] = old["task_id"]
        elif old["status"] == new["status"] == "RUNNING":
            ss.require(old["decision"] is None and new["decision"] is not None, "Decision already recorded")
            _durable_reference(new["decision"]["evidence"], directory)
            for reference in new["decision"]["evidence_files"]:
                _durable_reference(reference, directory)
            target["decision"] = new["decision"]
        elif old["status"] == "RUNNING" and new["status"] == "VERIFIED":
            ss.require(old["decision"] is not None and old["decision"]["implementation_verified"]
                       and old["decision"]["can_proceed"], "Persist a successful decision before verification")
            target["status"] = "VERIFIED"
            expected["last_verified_head"] = state["last_verified_head"]
            expected["last_git"] = state["last_git"]
        elif old["status"] == "RUNNING" and new["status"] in {"STOPPED", "INTERRUPTED", "UNKNOWN"}:
            ss.require(old["decision"] is None or not old["decision"]["can_proceed"],
                       "Successful decision cannot be stopped")
            target["status"] = new["status"]
        else:
            raise ss.StateError("Unsupported task persistence event")
    ss.require(state == expected, "Unauthorized fields or combined persistence events")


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
            validate_revision(state)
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


def resolve_parent(checkpoint, *, lock):
    """Read a canonical V1/V2 checkpoint under an existing repository lock."""
    try:
        path = recovery.regular(checkpoint, private=True)
        ss.require(path.name == "checkpoint.json" and path.stat().st_nlink == 1,
                   "Invalid parent checkpoint")
        directory, version = rc._execution_directory(path)
        ss.require(ss.resolve_execution_record(directory) == directory and path.parent == directory,
                   "Noncanonical parent execution")
        raw = path.read_bytes()
        state = contracts.parse_json(raw.decode("utf-8"))
        (ss.validate if version == 1 else validate_revision)(state)
        ss.require_repository_lock(lock, state["repository"]["common_dir"])
        return {"path": path, "state": state, "reference": {"path": str(path), "sha256": ss.digest(raw)}}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ss.StateError(f"Invalid parent resolution: {exc}") from exc


def _resolved_ancestry(checkpoint, *, original_manifest, lock):
    import lineage_verifier as lineage

    parent = resolve_parent(checkpoint, lock=lock)
    state = parent["state"]
    if state["schema_version"] == 1:
        ancestry = [{"execution_id": state["execution_id"], "checkpoint": str(parent["path"]),
                     "sha256": parent["reference"]["sha256"], "schema_version": 1}]
        history = None
    else:
        history = lineage.verify_lineage(parent["path"], original_manifest=original_manifest, lock=lock)
        ss.require(history["status"] == "VERIFIED", f"Parent lineage blocked: {history['blocking_reasons']}")
        ancestry = history["ancestry"]
        for entry in ancestry:
            raw = recovery.regular(entry["checkpoint"], private=True).read_bytes()
            ss.require(ss.digest(raw) == entry["sha256"], "Ancestor checkpoint changed")
            if entry["schema_version"] == 2:
                validate_revision(contracts.parse_json(raw.decode("utf-8")))
        ss.require(ancestry[-1]["sha256"] == parent["reference"]["sha256"], "Parent changed")
    ss.require(ss.ref(parent["path"]) == parent["reference"], "Parent changed")
    return parent, ancestry, history


def resolve_approved_inputs(checkpoint, *, original_manifest, lock):
    """Resolve approved references from the verified V1 root without writing files."""
    parent, ancestry, _ = _resolved_ancestry(checkpoint, original_manifest=original_manifest, lock=lock)
    root_path = Path(ancestry[0]["checkpoint"])
    root = ss.load(root_path)
    ss.require(ss.digest(root_path.read_bytes()) == ancestry[0]["sha256"], "Root checkpoint changed")
    recovery.inputs(root, root_path.parent, original_manifest)
    meta = recovery.read_json(recovery.regular(root_path.parent / "approved-inputs.json", within=root_path.parent))
    result = {"original_manifest": ss.ref(original_manifest), "manifest": deepcopy(root["manifest"]),
              "original_prompts": [{"task_id": p["task_id"], "reference": ss.ref(path)}
                                   for p, path in zip(root["prompts"], meta["prompt_references"])],
              "prompts": deepcopy(root["prompts"]), "task_order": deepcopy(root["task_order"]),
              "initial_head": root["initial_head"], "model": root["model"],
              "reasoning_effort": root["reasoning_effort"]}
    ss.require(result["original_manifest"]["sha256"] == root["manifest"]["sha256"]
               and all(p["reference"]["sha256"] == archived["reference"]["sha256"]
                       for p, archived in zip(result["original_prompts"], root["prompts"])),
               "Approved inputs changed during resolution")
    ss.require(ss.ref(parent["path"]) == parent["reference"], "Parent changed")
    return result


def resolve_inherited_prefix(checkpoint, *, original_manifest, lock):
    """Return prospective inherited task records with their actual evidence origins."""
    parent, ancestry, history = _resolved_ancestry(checkpoint, original_manifest=original_manifest, lock=lock)
    state = parent["state"]
    if history is None:
        assessment = recovery._assess_v1(parent["path"], original_manifest=original_manifest, lock=lock)
        ss.require(assessment["classification"] == "ELIGIBLE", "V1 parent evidence is not eligible")
        prefix = assessment["verified_completed_prefix"]
    else:
        prefix = history["verified_completed_prefix"]
    ss.require(prefix == state["task_order"][:len(prefix)], "Noncontiguous completed prefix")
    origins = {}
    if history is not None:
        for item in history["inherited_task_sources"]:
            if item["execution_id"] == state["execution_id"]:
                origins[item["task_id"]] = (item["source_execution_id"], item["source_checkpoint"])
        for item in history["newly_verified_tasks"]:
            if item["execution_id"] == state["execution_id"]:
                origins[item["task_id"]] = (state["execution_id"], parent["reference"])
    result = []
    for index, task_id in enumerate(prefix):
        task = state["tasks"][index]
        ss.require(task["task_id"] == task_id and task["status"] in {"VERIFIED", "INHERITED"},
                   "Unverified task in completed prefix")
        if task["status"] == "INHERITED":
            source_id, source_ref = origins[task_id]
            ss.require(task["inheritance"]["source_execution_id"] == source_id
                       and task["inheritance"]["source_checkpoint"] == source_ref, "Inherited source mismatch")
        else:
            source_id, source_ref = state["execution_id"], parent["reference"]
        ss.require(any(a["execution_id"] == source_id and a["checkpoint"] == source_ref["path"]
                       and a["sha256"] == source_ref["sha256"] for a in ancestry), "Unrelated evidence source")
        item = deepcopy(task)
        item["status"] = "INHERITED"
        item["inheritance"] = dict(source_execution_id=source_id, source_checkpoint=deepcopy(source_ref),
            source_task_id=task_id, verified_decision=deepcopy(task["decision"]["evidence"]),
            verified_final_head=task["decision"]["final_head"])
        result.append(item)
    ss.require(ss.ref(parent["path"]) == parent["reference"], "Parent changed")
    return result


def check_child_generation(checkpoint, *, original_manifest, lock):
    """Return the prospective generation count or reject the existing lineage limit."""
    import lineage_verifier as lineage

    _, ancestry, _ = _resolved_ancestry(checkpoint, original_manifest=original_manifest, lock=lock)
    count = len(ancestry) + 1
    ss.require(count <= lineage.MAX_GENERATIONS, "Prospective child exceeds lineage generation limit")
    return count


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
            validate_revision(previous)
            ss.require(previous["status"] == "ACTIVE" and state["revision"] == previous["revision"],
                       "Terminal or stale child checkpoint")
            _check_persistence_event(previous, state, directory)
            updated = deepcopy(state)
            updated["revision"] += 1
            updated["updated_at"] = ss.now()
            validate_revision(updated)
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
