"""Durable single-use resume claims. No task execution or claim reset."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import uuid

import contracts
import recovery_verifier as recovery
import state_store as ss


class ClaimError(ValueError):
    """A claim is unavailable, invalid or has an uncertain persistence outcome."""


def require(condition, message):
    if not condition:
        raise ClaimError(message)


def authorization_digest(authorization):
    raw = json.dumps(authorization, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=True, allow_nan=False).encode("utf-8")
    return ss.digest(raw)


def authorization_from_claim(claim):
    return {
        "original_execution_id": claim["parent_execution_id"],
        "original_checkpoint_revision": claim["parent_checkpoint_revision"],
        "original_checkpoint_sha256": claim["parent_checkpoint_sha256"],
        "batch_id": claim["batch_id"],
        "authorized_resume_task_id": claim["authorized_resume_task_id"],
        "expected_recovery_head": claim["expected_recovery_head"],
        "approved_manifest_digest": claim["approved_manifest_digest"],
        "resume_authorized": True,
    }


def validate_claim(claim):
    try:
        ss.fields(claim, "schema_version claim_id parent_execution_id parent_checkpoint_revision "
                  "parent_checkpoint_sha256 batch_id authorized_resume_task_id expected_recovery_head "
                  "approved_manifest_digest authorization_sha256 repository created_at")
        require(type(claim["schema_version"]) is int and claim["schema_version"] == 1,
                "Unsupported claim schema")
        for key in ("claim_id", "parent_execution_id"):
            require(type(claim[key]) is str and str(uuid.UUID(claim[key])) == claim[key], "Invalid claim ID")
        require(type(claim["parent_checkpoint_revision"]) is int
                and claim["parent_checkpoint_revision"] >= 1, "Invalid checkpoint revision")
        require(all(ss.hash_ok(claim[k]) for k in ("parent_checkpoint_sha256",
                    "approved_manifest_digest", "authorization_sha256"))
                and ss.head_ok(claim["expected_recovery_head"]), "Invalid claim digests or HEAD")
        require(ss.text(claim["batch_id"]) and ss.text(claim["authorized_resume_task_id"]),
                "Invalid claim task identity")
        repo = claim["repository"]
        ss.fields(repo, "root git_dir common_dir identity origin_digest")
        require(all(ss.absolute(repo[k]) for k in ("root", "git_dir", "common_dir"))
                and ss.hash_ok(repo["origin_digest"]), "Invalid repository identity")
        identity = repo["identity"]
        require(type(identity) is list and len(identity) == 3 and all(
            type(pair) is list and len(pair) == 2 and all(type(n) is int and n >= 0 for n in pair)
            for pair in identity), "Invalid repository identity")
        stamp = datetime.fromisoformat(claim["created_at"])
        require(stamp.utcoffset() == timezone.utc.utcoffset(stamp), "Invalid claim timestamp")
        require(authorization_digest(authorization_from_claim(claim)) == claim["authorization_sha256"],
                "Authorization digest mismatch")
        return claim
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ClaimError(f"Invalid claim: {exc}") from exc


def _parent_directory(checkpoint):
    try:
        path = recovery.regular(checkpoint, private=True, classification="INVALID_STATE")
        directory = recovery.regular(path.parent, directory=True, private=True,
                                     classification="INVALID_STATE")
        require(path.name == "checkpoint.json" and directory.name.startswith("straight-batch-")
                and path.stat().st_nlink == 1, "Noncanonical parent checkpoint")
        return directory
    except (OSError, ValueError, TypeError) as exc:
        raise ClaimError("Unsafe parent checkpoint location") from exc


def _execution_directory(checkpoint):
    """Resolve an issuance target without accepting aliases or alternate roots."""
    try:
        path = recovery.regular(checkpoint, private=True, classification="INVALID_STATE")
        require(path.name == "checkpoint.json" and path.stat().st_nlink == 1, "Invalid checkpoint")
        value = contracts.parse_json(path.read_text(encoding="utf-8"))
        version = value.get("schema_version") if type(value) is dict else None
        require(type(version) is int and version in (1, 2), "Unsupported checkpoint schema")
        if version == 1:
            return _parent_directory(path), version
        import child_state_store as child
        child.validate_revision(value)
        directory = recovery.regular(path.parent, directory=True, private=True, classification="INVALID_STATE")
        require(ss.resolve_execution_record(directory) == directory, "Noncanonical V2 execution record")
        return directory, version
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ClaimError("Unsafe or invalid execution checkpoint") from exc


def _check_existing(directory, parent_id):
    path = directory / "resume-claim.json"
    if os.path.lexists(directory / "child-binding.json") or any(directory.glob(".child-binding-*")):
        raise ClaimError("Existing or incomplete child binding; Main PM review required")
    # A leftover staging file means a previous attempt may have been interrupted.
    if any(directory.glob(".resume-claim-*")):
        raise ClaimError("Unresolved claim staging file; Main PM review required")
    if os.path.lexists(path):
        try:
            recovery.regular(path, within=directory, private=True)
            claim = validate_claim(contracts.parse_json(path.read_text(encoding="utf-8")))
            require(claim["parent_execution_id"] == parent_id, "Claim belongs to another parent")
        except (OSError, ValueError, TypeError) as exc:
            raise ClaimError("Invalid existing claim; Main PM review required") from exc
        raise ClaimError("Parent execution already claimed")
    return path


def _sync_directory(path):
    # A claim cannot be acknowledged if directory synchronization is unsupported.
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_exclusive(path, data, *, staging_prefix):
    """Publish synced bytes without replacing an existing record."""
    name = None
    try:
        fd, name = tempfile.mkstemp(prefix=staging_prefix, dir=path.parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path, follow_symlinks=False)
        _sync_directory(path.parent)
        os.unlink(name)
        name = None
        _sync_directory(path.parent)
    except (OSError, ValueError) as exc:
        # Published records and incomplete staging files remain for review.
        raise ClaimError("Record persistence failed or is uncertain; Main PM review required") from exc


def _create_exclusive(path, claim):
    validate_claim(claim)
    _publish_exclusive(path, ss.encode(claim), staging_prefix=".resume-claim-")


def _snapshot(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


# Identity, snapshots and lifetime are held separately from the mutable public wrapper.
_active_claims = {}
_binding_attempts = set()
_child_initialization_attempts = set()


@dataclass(frozen=True)
class ClaimedResume:
    assessment: dict
    claim: dict
    lock: object


def validate_active_claim(context, checkpoint):
    """Revalidate a live claim under its existing repository lock.

    Returns the canonical directory, durable claim and its byte digest. This is a
    cooperative in-process boundary and does not defend against malicious callers.
    """
    entry = _active_claims.get(id(context))
    require(type(context) is ClaimedResume and entry is not None and entry[0] is context,
            "Claim context is not active")
    _, directory, manifest, common_dir, claim_snapshot, assessment_snapshot = entry
    ss.require_repository_lock(context.lock, common_dir)
    actual_directory, version = _execution_directory(checkpoint)
    require(actual_directory == directory, "Parent location changed")
    require(_snapshot(context.claim) == claim_snapshot and
            _snapshot(context.assessment) == assessment_snapshot, "Claim context was mutated")
    require(not any(directory.glob(".resume-claim-*")), "Unresolved claim staging file")
    path = directory / "resume-claim.json"
    try:
        recovery.regular(path, within=directory, private=True)
        raw = path.read_bytes()
        claim = validate_claim(contracts.parse_json(raw.decode("utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        raise ClaimError("Invalid durable claim") from exc
    require(raw == ss.encode(claim) and _snapshot(claim) == claim_snapshot,
            "Durable claim differs from active claim")
    if version == 2:
        fresh = _revalidate_claimed_v2(context, checkpoint, entry)
    else:
        fresh = recovery._assess_recovery(checkpoint, original_manifest=manifest, lock=context.lock)
    require(_snapshot(fresh) == assessment_snapshot, "Recovery assessment changed")
    recovery._check_authorization(authorization_from_claim(claim), fresh)
    git = fresh["observed_git"]
    require(claim["repository"] == {k: git[k] for k in
            ("root", "git_dir", "common_dir", "identity", "origin_digest")},
            "Claim repository changed")
    ss.require_repository_lock(context.lock, git["common_dir"])
    require(ss.digest(Path(checkpoint).read_bytes()) == claim["parent_checkpoint_sha256"],
            "Parent checkpoint changed")
    return directory, claim, ss.digest(raw)


def _revalidate_claimed_v2(context, checkpoint, entry):
    """Recheck only the live, already-issued claim. Never used for issuance.

    The public assessment continues to reject claimed records. This path
    reconstructs its snapshot after verifying the active context and controls.
    """
    import child_state_store as child
    import lineage_verifier as lineage

    require(_active_claims.get(id(context)) is entry and entry[0] is context,
            "Claim context is not active")
    _, directory, manifest, common_dir, claim_snapshot, assessment_snapshot = entry
    ss.require_repository_lock(context.lock, common_dir)
    path = recovery.regular(checkpoint, private=True, classification="INVALID_STATE")
    require(path == directory / "checkpoint.json", "Parent checkpoint changed")
    raw = path.read_bytes()
    state = contracts.parse_json(raw.decode("utf-8"))
    child.validate_revision(state)
    require(ss.resolve_execution_record(directory) == directory, "Execution boundary changed")
    require(not os.path.lexists(directory / "children"), "Existing child namespace requires review")
    require(_snapshot(context.claim) == claim_snapshot and
            _snapshot(context.assessment) == assessment_snapshot, "Claim context was mutated")
    claim_path = recovery.regular(directory / "resume-claim.json", within=directory, private=True)
    claim_raw = claim_path.read_bytes()
    claim = validate_claim(contracts.parse_json(claim_raw.decode("utf-8")))
    require(claim_raw == ss.encode(claim) and _snapshot(claim) == claim_snapshot,
            "Durable claim differs from active claim")
    require(claim["parent_execution_id"] == state["execution_id"]
            and claim["parent_checkpoint_revision"] == state["revision"]
            and claim["parent_checkpoint_sha256"] == ss.digest(raw), "Claim parent changed")
    prefixes = (*ss.RESERVED_PREFIXES, ".child-")
    for item in directory.iterdir():
        name = item.name.casefold()
        require(not name.startswith(prefixes), "Unresolved recovery staging record")
        if name in ss.CONTROL_NAMES:
            require(item.name in ss.CONTROL_NAMES, "Noncanonical recovery control")
    binding_path = directory / "child-binding.json"
    if os.path.lexists(binding_path):
        import child_binding as binding
        recovery.regular(binding_path, within=directory, private=True)
        binding_raw = binding_path.read_bytes()
        bound = binding.validate_binding(contracts.parse_json(binding_raw.decode("utf-8")))
        require(binding_raw == ss.encode(bound) and bound["resume_claim_id"] == claim["claim_id"]
                and bound["resume_claim_sha256"] == ss.digest(claim_raw)
                and all(bound[k] == claim[k] for k in (
                    "parent_execution_id", "parent_checkpoint_revision", "parent_checkpoint_sha256",
                    "authorization_sha256", "batch_id", "authorized_resume_task_id",
                    "expected_recovery_head", "approved_manifest_digest", "repository")),
                "Existing binding disagrees with claim")

    history = lineage.verify_lineage(path, original_manifest=manifest, lock=context.lock)
    require(history["status"] == "VERIFIED", f"Invalid claim lineage: {history['blocking_reasons']}")
    for ancestor in history["ancestry"]:
        ancestor_raw = recovery.regular(ancestor["checkpoint"], private=True).read_bytes()
        require(ss.digest(ancestor_raw) == ancestor["sha256"], "Ancestor checkpoint changed")
        if ancestor["schema_version"] == 2:
            child.validate_revision(contracts.parse_json(ancestor_raw.decode("utf-8")))
    root_path = Path(history["ancestry"][0]["checkpoint"])
    root = ss.load(root_path)
    batch, prompts = recovery.inputs(root, root_path.parent, manifest)
    order = state["task_order"]
    prefix = [t["task_id"] for t in state["tasks"] if t["status"] in {"INHERITED", "VERIFIED"}]
    require(prefix == order[:len(prefix)] == history["verified_completed_prefix"]
            and history["current_execution_id"] == state["execution_id"]
            and history["last_verified_head"] == state["last_verified_head"], "Claim prefix changed")
    require(state["status"] != "COMPLETE" and len(prefix) < len(order), "No recovery frontier")
    frontier = state["tasks"][len(prefix)]
    require(frontier["status"] in {"NOT_STARTED", "STOPPED", "INTERRUPTED"}, "Unresolved frontier")
    # The existing historical frontier verifier also enforces the strict
    # pre-turn contract and re-inspects CLI evidence for attempted tasks.
    sources = [{"decision": recovery.read_json(recovery.checked_ref(t["decision"]["evidence"], root_path.parent))}
               for t in state["tasks"][:len(prefix)]]
    lineage._historical_frontier(state, directory, batch, prompts, sources)
    observed = recovery._observe_v2_repository(state)
    ss.require_repository_lock(context.lock, observed["common_dir"])
    require(recovery.clean(observed) and observed["branch"] == state["expected_branch"]
            and observed["head"] == state["last_verified_head"], "Claim repository changed")
    fresh = recovery._empty_assessment()
    fresh.update(original_execution_id=state["execution_id"], batch_id=state["batch_id"],
                 checkpoint_revision=state["revision"], checkpoint_sha256=ss.digest(raw),
                 classification="ELIGIBLE", verified_completed_prefix=prefix,
                 candidate_resume_task_id=order[len(prefix)], remaining_task_order=order[len(prefix):],
                 expected_recovery_head=state["last_verified_head"], observed_git=ss.git_record(observed),
                 approved_manifest_digest=state["manifest"]["sha256"],
                 evidence_verification=[
                     {"task_id": item["task_id"], "task_verified": True, "evidence_valid": True}
                     for item in history["evidence_verification"]
                     if item["execution_id"] == state["execution_id"]])
    if frontier["status"] != "NOT_STARTED":
        fresh["evidence_verification"].append(
            {"task_id": frontier["task_id"], "evidence_valid": True, "task_verified": False})
    require(_snapshot(fresh) == assessment_snapshot, "Recovery assessment changed")
    require(path.read_bytes() == raw, "Parent checkpoint changed")
    return fresh


def _begin_binding_attempt(context):
    require(id(context) in _active_claims and id(context) not in _binding_attempts,
            "Binding already attempted or claim inactive")
    _binding_attempts.add(id(context))


def _begin_child_initialization(context):
    require(id(context) in _active_claims and id(context) not in _child_initialization_attempts,
            "Child initialization already attempted or claim inactive")
    _child_initialization_attempts.add(id(context))


@contextmanager
def claim_resume(authorization, checkpoint, *, original_manifest):
    """Yield a durable claim while retaining the repository lock. No task is run.

    The canonical namespace is the validated parent checkpoint directory.
    A claim remains consumed when this context exits, including on exceptions.
    """
    directory, version = _execution_directory(checkpoint)
    preliminary = recovery.assess_recovery(checkpoint, original_manifest=original_manifest)
    recovery._check_authorization(authorization, preliminary)
    common_dir = preliminary["observed_git"]["common_dir"]
    with ss.repository_lock(common_dir) as lock:
        ss.require_repository_lock(lock, common_dir)
        assessment = recovery._assess_recovery(checkpoint, original_manifest=original_manifest, lock=lock)
        recovery._check_authorization(authorization, assessment)
        require(assessment["checkpoint_sha256"] == preliminary["checkpoint_sha256"],
                "Checkpoint changed before lock acquisition")
        with ss.parent_record_lock(directory, lock=lock) as root:
            require(root == directory, "Parent record root changed")
            if version == 2:
                require(not os.path.lexists(directory / "children"),
                        "Existing child namespace; Main PM review required")
            path = _check_existing(directory, assessment["original_execution_id"])
            # Repeat all checks immediately before publication, including input and evidence digests.
            final = recovery._assess_recovery(checkpoint, original_manifest=original_manifest, lock=lock)
            recovery._check_authorization(authorization, final)
            require(final["checkpoint_sha256"] == assessment["checkpoint_sha256"],
                    "Checkpoint changed before claim creation")
            ss.require_repository_lock(lock, final["observed_git"]["common_dir"])
            require(_execution_directory(checkpoint)[0] == directory, "Parent location changed")
            git = final["observed_git"]
            repository = {k: git[k] for k in ("root", "git_dir", "common_dir", "identity", "origin_digest")}
            claim = validate_claim(dict(
                schema_version=1, claim_id=str(uuid.uuid4()),
                parent_execution_id=final["original_execution_id"],
                parent_checkpoint_revision=final["checkpoint_revision"],
                parent_checkpoint_sha256=final["checkpoint_sha256"], batch_id=final["batch_id"],
                authorized_resume_task_id=final["candidate_resume_task_id"],
                expected_recovery_head=final["expected_recovery_head"],
                approved_manifest_digest=final["approved_manifest_digest"],
                authorization_sha256=authorization_digest(authorization), repository=repository,
                created_at=datetime.now(timezone.utc).isoformat(),
            ))
            require(ss.digest(Path(checkpoint).read_bytes()) == final["checkpoint_sha256"],
                    "Checkpoint changed before claim publication")
            _create_exclusive(path, claim)
        context = ClaimedResume(final, claim, lock)
        _active_claims[id(context)] = (context, directory, Path(original_manifest).resolve(strict=True),
            common_dir, _snapshot(claim), _snapshot(final))
        try:
            yield context
        finally:
            _active_claims.pop(id(context), None)
            _binding_attempts.discard(id(context))
            _child_initialization_attempts.discard(id(context))
