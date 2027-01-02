"""Exclusive child identity reservation. No child checkpoint or execution is created."""
from datetime import datetime, timezone
import os
import uuid

import resume_claim as rc
import state_store as ss


class BindingError(ValueError):
    """Binding is invalid, already reserved, or persistence is uncertain."""


def require(condition, message):
    if not condition:
        raise BindingError(message)


def validate_binding(binding):
    """Validate the complete version 1 binding record without modifying storage."""
    try:
        ss.fields(binding, "schema_version binding_id parent_execution_id parent_checkpoint_revision "
                  "parent_checkpoint_sha256 resume_claim_id resume_claim_sha256 authorization_sha256 "
                  "child_execution_id batch_id authorized_resume_task_id expected_recovery_head "
                  "approved_manifest_digest repository created_at")
        require(type(binding["schema_version"]) is int and binding["schema_version"] == 1,
                "Unsupported binding schema")
        for key in ("binding_id", "parent_execution_id", "resume_claim_id", "child_execution_id"):
            require(type(binding[key]) is str and str(uuid.UUID(binding[key])) == binding[key],
                    "Invalid binding ID")
        require(binding["child_execution_id"] != binding["parent_execution_id"], "Invalid child ID")
        require(type(binding["parent_checkpoint_revision"]) is int and
                binding["parent_checkpoint_revision"] >= 1, "Invalid checkpoint revision")
        require(all(ss.hash_ok(binding[k]) for k in ("parent_checkpoint_sha256", "resume_claim_sha256",
                "authorization_sha256", "approved_manifest_digest")) and
                ss.head_ok(binding["expected_recovery_head"]), "Invalid binding digest or HEAD")
        require(ss.text(binding["batch_id"]) and ss.text(binding["authorized_resume_task_id"]),
                "Invalid task identity")
        repo = binding["repository"]
        ss.fields(repo, "root git_dir common_dir identity origin_digest")
        require(all(ss.absolute(repo[k]) for k in ("root", "git_dir", "common_dir"))
                and ss.hash_ok(repo["origin_digest"]), "Invalid repository identity")
        identity = repo["identity"]
        require(type(identity) is list and len(identity) == 3 and all(
            type(pair) is list and len(pair) == 2 and all(type(n) is int and n >= 0 for n in pair)
            for pair in identity), "Invalid repository identity")
        stamp = datetime.fromisoformat(binding["created_at"])
        require(stamp.utcoffset() == timezone.utc.utcoffset(stamp), "Invalid binding timestamp")
        return binding
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise BindingError(f"Invalid binding: {exc}") from exc


def bind_child(context, checkpoint):
    """Reserve one internally generated child identity for a live consumed claim.

    The only namespace is the canonical V1 or V2 parent directory. The
    returned record reserves an identity and does not establish a checkpoint.
    """
    try:
        directory, _, _ = rc.validate_active_claim(context, checkpoint)
        with ss.parent_record_lock(directory, lock=context.lock) as root:
            require(root == directory, "Parent record root changed")
            directory, claim, claim_digest = rc.validate_active_claim(context, checkpoint)
            require(claim["parent_execution_id"] == context.assessment["original_execution_id"]
                    and claim["parent_checkpoint_revision"] == context.assessment["checkpoint_revision"]
                    and claim["parent_checkpoint_sha256"] == context.assessment["checkpoint_sha256"],
                    "Binding parent differs from the active assessment")
            path = directory / "child-binding.json"
            require(not os.path.lexists(path) and not any(directory.glob(".child-binding-*")),
                    "Existing or incomplete child binding; Main PM review required")
            binding = validate_binding(dict(
                schema_version=1, binding_id=str(uuid.uuid4()),
                parent_execution_id=claim["parent_execution_id"],
                parent_checkpoint_revision=claim["parent_checkpoint_revision"],
                parent_checkpoint_sha256=claim["parent_checkpoint_sha256"],
                resume_claim_id=claim["claim_id"], resume_claim_sha256=claim_digest,
                authorization_sha256=claim["authorization_sha256"], child_execution_id=str(uuid.uuid4()),
                batch_id=claim["batch_id"], authorized_resume_task_id=claim["authorized_resume_task_id"],
                expected_recovery_head=claim["expected_recovery_head"],
                approved_manifest_digest=claim["approved_manifest_digest"], repository=claim["repository"],
                created_at=datetime.now(timezone.utc).isoformat(),
            ))
            rc._begin_binding_attempt(context)
            rc._publish_exclusive(path, ss.encode(binding), staging_prefix=".child-binding-")
            return binding
    except BindingError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise BindingError(f"Child binding unavailable or uncertain: {exc}") from exc


def validate_durable_binding(context, checkpoint, binding):
    """Check a supplied reservation against its canonical durable record and claim."""
    try:
        directory, claim, _ = rc.validate_active_claim(context, checkpoint)
        path = directory / "child-binding.json"
        require(not any(directory.glob(".child-binding-*")), "Unresolved binding staging record")
        rc.recovery.regular(path, within=directory, private=True)
        raw = path.read_bytes()
        stored = validate_binding(rc.contracts.parse_json(raw.decode("utf-8")))
        validate_binding(binding)
        require(raw == ss.encode(stored) and rc._snapshot(stored) == rc._snapshot(binding),
                "Binding differs from durable record")
        for key in ("parent_execution_id", "parent_checkpoint_revision", "parent_checkpoint_sha256",
                    "authorization_sha256", "batch_id", "authorized_resume_task_id",
                    "expected_recovery_head", "approved_manifest_digest", "repository"):
            require(stored[key] == claim[key], "Binding and claim disagree")
        require(stored["resume_claim_id"] == claim["claim_id"] and
                stored["resume_claim_sha256"] == ss.digest((directory / "resume-claim.json").read_bytes()),
                "Binding claim digest mismatch")
        return directory, claim, stored
    except BindingError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise BindingError(f"Invalid durable binding: {exc}") from exc
