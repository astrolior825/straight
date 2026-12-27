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


def _check_existing(directory, parent_id):
    path = directory / "resume-claim.json"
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


def _create_exclusive(path, claim):
    """Publish a fully synced file by exclusive hard link. Never replace a claim."""
    validate_claim(claim)
    name = None
    try:
        fd, name = tempfile.mkstemp(prefix=".resume-claim-", dir=path.parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(ss.encode(claim))
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path, follow_symlinks=False)
        _sync_directory(path.parent)
        os.unlink(name)
        name = None
        _sync_directory(path.parent)
    except (OSError, ValueError) as exc:
        # A published claim or staging file is intentionally left in place.
        raise ClaimError("Claim persistence failed or is uncertain; Main PM review required") from exc


@dataclass(frozen=True)
class ClaimedResume:
    assessment: dict
    claim: dict
    lock: object


@contextmanager
def claim_resume(authorization, checkpoint, *, original_manifest):
    """Yield a durable claim while retaining the repository lock. No task is run.

    The canonical namespace is the validated parent checkpoint directory.
    A claim remains consumed when this context exits, including on exceptions.
    """
    directory = _parent_directory(checkpoint)
    preliminary = recovery.assess_recovery(checkpoint, original_manifest=original_manifest)
    recovery._check_authorization(authorization, preliminary)
    common_dir = preliminary["observed_git"]["common_dir"]
    with ss.repository_lock(common_dir) as lock:
        ss.require_repository_lock(lock, common_dir)
        assessment = recovery._assess_recovery(checkpoint, original_manifest=original_manifest, lock=lock)
        recovery._check_authorization(authorization, assessment)
        require(assessment["checkpoint_sha256"] == preliminary["checkpoint_sha256"],
                "Checkpoint changed before lock acquisition")
        path = _check_existing(directory, assessment["original_execution_id"])
        # Repeat all checks immediately before publication, including input and evidence digests.
        final = recovery._assess_recovery(checkpoint, original_manifest=original_manifest, lock=lock)
        recovery._check_authorization(authorization, final)
        require(final["checkpoint_sha256"] == assessment["checkpoint_sha256"],
                "Checkpoint changed before claim creation")
        ss.require_repository_lock(lock, final["observed_git"]["common_dir"])
        require(_parent_directory(checkpoint) == directory, "Parent location changed")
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
        yield ClaimedResume(final, claim, lock)
