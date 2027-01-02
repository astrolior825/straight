from contextlib import contextmanager
from copy import deepcopy
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
import unittest
from unittest.mock import patch

import child_binding as binding
import child_state_store as child
import resume_claim as claim
import state_store as ss
import test_resume_claim as fixtures


class ChildStateTests(unittest.TestCase):
    setUp = fixtures.ResumeClaimTests.setUp
    git = fixtures.ResumeClaimTests.git
    prompt = fixtures.ResumeClaimTests.prompt
    save = fixtures.ResumeClaimTests.save
    run_sequence = fixtures.ResumeClaimTests.run_sequence
    trace = fixtures.ResumeClaimTests.trace
    initial = fixtures.ResumeClaimTests.initial
    between = fixtures.ResumeClaimTests.between
    assess = fixtures.ResumeClaimTests.assess
    auth = fixtures.ResumeClaimTests.auth
    prepare = fixtures.ResumeClaimTests.prepare
    claim = fixtures.ResumeClaimTests.claim

    @contextmanager
    def ready(self, between=False):
        parent, auth = self.prepare(between=between)
        with self.claim(parent, auth) as context:
            bound = binding.bind_child(context, parent)
            yield parent, context, bound

    def initialize(self, parent, context, bound):
        return child.initialize_child(context, parent, bound, original_manifest=self.manifest)

    def start_candidate(self, store, state, lock, index=0):
        task_id = state["task_order"][index]
        candidate = child.transition(state, task_id, "RUNNING")
        candidate["tasks"][index]["generated_prompt"] = store.evidence(
            f"prompt-{index}.json", {"fixture": task_id}, lock=lock)
        return candidate

    def test_initial_empty_prefix_and_identity(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            self.assertEqual(path, parent.parent / "children" / bound["child_execution_id"] / "checkpoint.json")
            self.assertEqual(child.load(path), state)
            self.assertEqual(state["execution_id"], bound["child_execution_id"])
            self.assertEqual(state["schema_version"], 2)
            self.assertEqual(state["revision"], 1)
            self.assertEqual(child.validate_revision(state), 1)
            self.assertEqual(state["status"], "ACTIVE")
            self.assertEqual(state["resume_head"], bound["expected_recovery_head"])
            self.assertEqual(state["last_verified_head"], state["resume_head"])
            self.assertTrue(all(t["status"] == "NOT_STARTED" for t in state["tasks"]))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            alias = self.base / "child-alias"
            alias.symlink_to(path.parent, target_is_directory=True)
            with self.assertRaises(ValueError):
                child.ChildStore(alias / "checkpoint.json").save(state, lock=ctx.lock)

    def test_inherited_evidence_and_original_inputs(self):
        with self.ready(between=True) as (parent, ctx, bound):
            original = ss.load(parent)
            files = {p: p.read_bytes() for p in parent.parent.rglob("*") if p.is_file()}
            path, state = self.initialize(parent, ctx, bound)
            self.assertEqual(state["initial_head"], original["initial_head"])
            self.assertEqual(state["manifest"], original["manifest"])
            self.assertEqual(state["prompts"], original["prompts"])
            self.assertEqual(state["original_manifest"], ss.ref(self.manifest))
            self.assertEqual(state["resume_head"], original["last_verified_head"])
            first = state["tasks"][0]
            self.assertEqual(first["status"], "INHERITED")
            self.assertEqual(first["generated_prompt"], original["tasks"][0]["generated_prompt"])
            self.assertEqual(first["decision"], original["tasks"][0]["decision"])
            self.assertEqual(first["inheritance"], dict(source_execution_id=original["execution_id"],
                source_checkpoint=ss.ref(parent), source_task_id="T-01",
                verified_decision=first["decision"]["evidence"], verified_final_head=state["resume_head"]))
            self.assertEqual(state["tasks"][1]["status"], "NOT_STARTED")
            self.assertEqual(child.validate_revision(state), 1)
            for p, raw in files.items():
                self.assertEqual(p.read_bytes(), raw)
            self.assertEqual(child.load(path), state)

    def test_initial_head_distinct_from_resume_head(self):
        with self.ready(between=True) as (parent, ctx, bound):
            _, state = self.initialize(parent, ctx, bound)
            original = ss.load(parent)
            self.assertNotEqual(original["initial_head"], original["last_verified_head"])
            self.assertEqual(state["initial_head"], original["initial_head"])
            self.assertEqual(state["resume_head"], original["last_verified_head"])

    def test_strict_schema(self):
        with self.ready(between=True) as (parent, ctx, bound):
            _, state = self.initialize(parent, ctx, bound)
            for edit in (lambda s: s.update(schema_version=True), lambda s: s.update(extra=1),
                         lambda s: s.update(revision=True), lambda s: s.update(execution_id="bad"),
                         lambda s: s.update(resume_head="a" * 40),
                         lambda s: s["lineage"].update(parent_revision=True),
                         lambda s: s["tasks"][0]["inheritance"].update(extra=True),
                         lambda s: s["original_prompts"].reverse()):
                bad = deepcopy(state)
                edit(bad)
                with self.assertRaises((ss.StateError, KeyError)):
                    child.validate(bad)

    def test_inherited_order_and_authorized_task(self):
        with self.ready(between=True) as (parent, ctx, bound):
            _, state = self.initialize(parent, ctx, bound)
            bad = deepcopy(state)
            bad["lineage"]["authorized_resume_task_id"] = "T-01"
            with self.assertRaises(ss.StateError):
                child.validate(bad)
            bad = deepcopy(state)
            bad["tasks"][1] = deepcopy(bad["tasks"][0])
            bad["tasks"][1]["task_id"] = "T-02"
            bad["tasks"][1]["inheritance"]["source_task_id"] = "T-02"
            with self.assertRaises(ss.StateError):
                child.validate(bad)
            with self.assertRaises(ss.StateError):
                child.transition(state, "T-01", "RUNNING")

    def test_inherited_evidence_immutable(self):
        with self.ready(between=True) as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            bad = deepcopy(state)
            bad["tasks"][0]["inheritance"]["source_execution_id"] = bound["child_execution_id"]
            with self.assertRaises(ss.StateError):
                child.ChildStore(path).save(bad, lock=ctx.lock)
            self.assertEqual(child.load(path), state)

    def test_transitions_and_stale_revision(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            running = child.transition(state, "T-01", "RUNNING")
            running["tasks"][0]["generated_prompt"] = store.evidence("prompt.json", {"fixture": 1}, lock=ctx.lock)
            saved = store.save(running, lock=ctx.lock)
            self.assertEqual(saved["revision"], 2)
            with self.assertRaises(ss.StateError):
                store.save(running, lock=ctx.lock)
            decision_ref = store.evidence("decision.json", {"fixture": 2}, lock=ctx.lock)
            decided = deepcopy(saved)
            decided["tasks"][0]["decision"] = dict(implementation_verified=True, can_proceed=True,
                stop_reasons=[], evidence=decision_ref, evidence_files=[decision_ref],
                final_head=state["resume_head"])
            decided = store.save(decided, lock=ctx.lock)
            self.assertEqual(child.validate_revision(decided), 3)
            verified = child.transition(decided, "T-01", "VERIFIED")
            saved = store.save(verified, lock=ctx.lock)
            self.assertEqual(child.validate_revision(saved), 4)
            successor = child.transition(saved, "T-02", "RUNNING")
            successor["tasks"][1]["generated_prompt"] = store.evidence("prompt2.json", {}, lock=ctx.lock)
            self.assertEqual(store.save(successor, lock=ctx.lock)["revision"], 5)
            with self.assertRaises(ss.StateError):
                store.save(dict(state, revision=4, current_task_id="T-02"), lock=ctx.lock)

    def test_terminal_batch_and_evidence_immutable(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            running = child.transition(state, "T-01", "RUNNING")
            running["tasks"][0]["generated_prompt"] = store.evidence("prompt.json", {}, lock=ctx.lock)
            running = store.save(running, lock=ctx.lock)
            stopped = child.transition(running, "T-01", "STOPPED")
            stopped = store.save(stopped, lock=ctx.lock)
            self.assertEqual(child.validate_revision(stopped), 3)
            stopped.update(status="STOPPED", stop_phase="test", stop_reasons=["fixture"])
            stopped = store.save(stopped, lock=ctx.lock)
            self.assertEqual(child.validate_revision(stopped), 4)
            with self.assertRaises(ss.StateError):
                store.save(stopped, lock=ctx.lock)
            with self.assertRaises(ss.StateError):
                store.evidence("late.json", {}, lock=ctx.lock)

    def test_exact_revision_and_separate_events(self):
        with self.ready(between=True) as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            self.assertEqual(child.validate_revision(state), 1)
            for revision in (0, 2, 10):
                with self.assertRaises(ss.StateError):
                    child.validate_revision(dict(state, revision=revision))
            for candidate in (state, dict(state, updated_at=ss.now())):
                with self.assertRaises(ss.StateError):
                    store.save(candidate, lock=ctx.lock)
            started = self.start_candidate(store, state, ctx.lock, index=1)
            bad = deepcopy(started)
            bad["model"] = "changed"
            with self.assertRaises(ss.StateError):
                store.save(bad, lock=ctx.lock)
            started = store.save(started, lock=ctx.lock)
            self.assertEqual(child.validate_revision(started), 2)
            ref = store.evidence("decision.json", {}, lock=ctx.lock)
            decision = dict(implementation_verified=True, can_proceed=True, stop_reasons=[],
                            evidence=ref, evidence_files=[ref], final_head=state["resume_head"])
            skipped = child.transition(started, "T-02", "VERIFIED")
            skipped["tasks"][1]["decision"] = decision
            with self.assertRaises(ss.StateError):
                store.save(skipped, lock=ctx.lock)
            decided = deepcopy(started)
            decided["tasks"][1]["decision"] = decision
            decided = store.save(decided, lock=ctx.lock)
            self.assertEqual(child.validate_revision(decided), 3)
            with self.assertRaises(ss.StateError):
                store.save(decided, lock=ctx.lock)
            with self.assertRaises(ss.StateError):
                store.save(started, lock=ctx.lock)
            verified = store.save(child.transition(decided, "T-02", "VERIFIED"), lock=ctx.lock)
            self.assertEqual(child.validate_revision(verified), 4)
            complete = store.save(dict(verified, status="COMPLETE"), lock=ctx.lock)
            self.assertEqual(child.validate_revision(complete), 5)
            with self.assertRaises(ss.StateError):
                child.validate_revision(dict(complete, revision=4))
            with self.assertRaises(ss.StateError):
                store.save(complete, lock=ctx.lock)

    def test_multiple_local_verified_tasks(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            for index, task_id in enumerate(state["task_order"]):
                state = store.save(self.start_candidate(store, state, ctx.lock, index), lock=ctx.lock)
                ref = store.evidence(f"decision-{index}.json", {}, lock=ctx.lock)
                state["tasks"][index]["decision"] = dict(implementation_verified=True, can_proceed=True,
                    stop_reasons=[], evidence=ref, evidence_files=[ref], final_head=state["last_verified_head"])
                state = store.save(state, lock=ctx.lock)
                state = store.save(child.transition(state, task_id, "VERIFIED"), lock=ctx.lock)
                self.assertEqual(child.validate_revision(state), 1 + 3 * (index + 1))
            state = store.save(dict(state, status="COMPLETE"), lock=ctx.lock)
            self.assertEqual(child.validate_revision(state), 8)

    def check_interruption_sequence(self, task_status, batch_status, record_decision):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            running = store.save(self.start_candidate(store, state, ctx.lock), lock=ctx.lock)
            if record_decision:
                ref = store.evidence("failed-decision.json", {}, lock=ctx.lock)
                running["tasks"][0]["decision"] = dict(implementation_verified=False, can_proceed=False,
                    stop_reasons=["fixture"], evidence=ref, evidence_files=[ref], final_head=None)
                running = store.save(running, lock=ctx.lock)
            stopped = child.transition(running, "T-01", task_status)
            with self.assertRaises(ss.StateError):
                store.save(dict(stopped, status=batch_status, stop_phase="test",
                                stop_reasons=["fixture"]), lock=ctx.lock)
            stopped = store.save(stopped, lock=ctx.lock)
            self.assertEqual(child.validate_revision(stopped), 3 + int(record_decision))
            wrong = "STOPPED" if batch_status == "INTERRUPTED" else "INTERRUPTED"
            with self.assertRaises(ss.StateError):
                store.save(dict(stopped, status=wrong, stop_phase="test",
                                stop_reasons=["fixture"]), lock=ctx.lock)
            terminal = store.save(dict(stopped, status=batch_status, stop_phase="test",
                                       stop_reasons=["fixture"]), lock=ctx.lock)
            self.assertEqual(child.validate_revision(terminal), 4 + int(record_decision))
            with self.assertRaises(ss.StateError):
                child.validate_revision(dict(terminal, revision=terminal["revision"] + 1))

    def test_interrupted_without_decision(self):
        self.check_interruption_sequence("INTERRUPTED", "INTERRUPTED", False)

    def test_stopped_with_decision(self):
        self.check_interruption_sequence("STOPPED", "STOPPED", True)

    def test_unknown_without_decision(self):
        self.check_interruption_sequence("UNKNOWN", "STOPPED", False)

    def test_boundary_stop_and_legacy_revision_rejection(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            candidate = self.start_candidate(store, state, ctx.lock)
            original = path.read_bytes()
            path.write_bytes(ss.encode(dict(state, revision=2)))
            try:
                with self.assertRaises(ss.StateError):
                    store.save(dict(candidate, revision=2), lock=ctx.lock)
                self.assertEqual(child.load(path)["revision"], 2)
            finally:
                path.write_bytes(original)
            stopped = store.save(dict(state, status="STOPPED", stop_phase="preflight",
                                      stop_reasons=["fixture"]), lock=ctx.lock)
            self.assertEqual(child.validate_revision(stopped), 2)
            with self.assertRaises(ss.StateError):
                child.validate_revision(dict(stopped, revision=3))

    def test_cannot_skip_predecessor_or_change_identity(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            with self.assertRaises(ss.StateError):
                child.validate(child.transition(state, "T-02", "RUNNING"))
            bad = deepcopy(state)
            bad["model"] = "changed"
            with self.assertRaises(ss.StateError):
                child.ChildStore(path).save(bad, lock=ctx.lock)

    def test_invalid_or_released_lock(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            with self.assertRaises(ss.StateError):
                child.ChildStore(path).save(state, lock=object())
            lock = ctx.lock
        with self.assertRaises(ss.StateError):
            child.ChildStore(path).save(state, lock=lock)
        with self.assertRaises(ss.StateError):
            self.initialize(parent, ctx, bound)

    def test_changed_parent_claim_binding_and_context(self):
        with self.ready() as (parent, ctx, bound):
            for target in (parent, parent.parent / "resume-claim.json", parent.parent / "child-binding.json"):
                original = target.read_bytes()
                target.write_bytes(original + b" ")
                try:
                    with self.assertRaises(ss.StateError):
                        self.initialize(parent, ctx, bound)
                finally:
                    target.write_bytes(original)
            for value in (ctx.claim, ctx.assessment, bound):
                value["changed"] = True
                try:
                    with self.assertRaises(ss.StateError):
                        self.initialize(parent, ctx, bound)
                finally:
                    del value["changed"]
            self.assertFalse((parent.parent / "children").exists())

    def test_changed_original_inputs_and_evidence(self):
        with self.ready(between=True) as (parent, ctx, bound):
            evidence = next(parent.parent.glob("decision-*.json"))
            for target in (self.manifest, evidence):
                original = target.read_bytes()
                target.write_bytes(original + b" ")
                try:
                    with self.assertRaises(ss.StateError):
                        self.initialize(parent, ctx, bound)
                finally:
                    target.write_bytes(original)

    def test_wrong_original_manifest_rejected(self):
        with self.ready() as (parent, ctx, bound):
            other = self.base / "other-manifest.json"
            other.write_bytes(self.manifest.read_bytes())
            with self.assertRaises(ss.StateError):
                child.initialize_child(ctx, parent, bound, original_manifest=other)

    def test_duplicate_initialization(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            with self.assertRaises(ss.StateError):
                self.initialize(parent, ctx, bound)
            self.assertEqual(child.load(path), state)

    def test_incomplete_directory_blocks_initialization(self):
        with self.ready() as (parent, ctx, bound):
            directory = parent.parent / "children" / bound["child_execution_id"]
            directory.mkdir(mode=0o700, parents=True)
            with self.assertRaises(ss.StateError):
                self.initialize(parent, ctx, bound)
            self.assertTrue(directory.is_dir())
            self.assertFalse((directory / "checkpoint.json").exists())

    def test_symlink_and_alternate_paths_rejected(self):
        with self.ready() as (parent, ctx, bound):
            alias = self.base / "alias"
            alias.symlink_to(parent.parent, target_is_directory=True)
            with self.assertRaises(ss.StateError):
                self.initialize(alias / "checkpoint.json", ctx, bound)
            children = parent.parent / "children"
            children.symlink_to(self.base, target_is_directory=True)
            with self.assertRaises(ss.StateError):
                self.initialize(parent, ctx, bound)
            children.unlink()
            # An initialization attempt that reached storage cannot be retried.
            with self.assertRaises(ss.StateError):
                self.initialize(parent, ctx, bound)
            with self.assertRaises(TypeError):
                child.initialize_child(ctx, parent, bound, original_manifest=self.manifest, state_root=self.base)

    def test_initial_link_failure_preserves_partial_directory(self):
        with self.ready() as (parent, ctx, bound):
            with patch("resume_claim.os.link", side_effect=OSError("fixture failure")):
                with self.assertRaises(ss.StateError):
                    self.initialize(parent, ctx, bound)
            directory = parent.parent / "children" / bound["child_execution_id"]
            self.assertTrue(list(directory.glob(".child-checkpoint-*")))
            self.assertTrue((parent.parent / "resume-claim.json").exists())
            self.assertTrue((parent.parent / "child-binding.json").exists())
            with self.assertRaises(ss.StateError):
                self.initialize(parent, ctx, bound)

    def test_initial_sync_failure_preserves_published_record(self):
        with self.ready() as (parent, ctx, bound):
            children = parent.parent / "children"
            children.mkdir(mode=0o700)
            real = claim._sync_directory
            def fail_checkpoint(directory):
                if (Path(directory) / "checkpoint.json").exists():
                    raise OSError("fixture failure")
                return real(directory)
            with patch("resume_claim._sync_directory", side_effect=fail_checkpoint):
                with self.assertRaises(ss.StateError):
                    self.initialize(parent, ctx, bound)
            directory = children / bound["child_execution_id"]
            self.assertTrue((directory / "checkpoint.json").exists())
            self.assertTrue(list(directory.glob(".child-checkpoint-*")))
            with self.assertRaises(ss.StateError):
                self.initialize(parent, ctx, bound)

    def test_update_failure_blocks_further_writes(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            before = path.read_bytes()
            candidate = self.start_candidate(store, state, ctx.lock)
            with patch("child_state_store.os.replace", side_effect=OSError("fixture failure")):
                with self.assertRaises(ss.StateError):
                    store.save(candidate, lock=ctx.lock)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue((path.parent / ".child-update-pending").exists())
            with self.assertRaises(ss.StateError):
                store.save(candidate, lock=ctx.lock)

    def test_exclusive_evidence_and_parent_controls(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            ref = store.evidence("evidence.json", {"x": 1}, lock=ctx.lock)
            with self.assertRaises(ss.StateError):
                store.evidence("evidence.json", {"x": 2}, lock=ctx.lock)
            for name in ("checkpoint.json", "resume-claim.json", "child-binding.json", ".child-update-pending"):
                with self.assertRaises(ss.StateError):
                    store.evidence(name, {}, lock=ctx.lock)
            self.assertEqual(ss.ref(ref["path"]), ref)
            with self.assertRaises(ss.StateError):
                ss.Store(parent.parent).save(ss.load(parent))

    def test_v1_remains_separate(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            self.assertEqual(ss.load(parent)["schema_version"], 1)
            with self.assertRaises(ss.StateError):
                ss.load(path)
            with self.assertRaises(ss.StateError):
                child.load(parent)
            self.assertNotEqual(self.assess(path)["classification"], "ELIGIBLE")

    def test_record_resolution_and_distinct_locks(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            evidence = path.parent / "prompts" / "children" / str(uuid.uuid4())
            evidence.mkdir(mode=0o700, parents=True)
            self.assertEqual(ss.resolve_execution_record(parent.parent), parent.parent)
            self.assertEqual(ss.resolve_execution_record(evidence), path.parent)
            self.assertEqual(ss.resolve_execution_record(path.parent), path.parent)
            with ss.parent_record_lock(parent.parent, lock=ctx.lock) as root:
                self.assertEqual(root, parent.parent)
                with ss.parent_record_lock(evidence, lock=ctx.lock) as owner:
                    self.assertEqual(owner, path.parent)
                    with self.assertRaises(ss.StateError):
                        with ss.parent_record_lock(path.parent, lock=ctx.lock):
                            pass
            with self.assertRaises(ss.StateError):
                with ss.parent_record_lock(path.parent, lock=object()):
                    pass
            other = self.base / "other-repository"
            other.mkdir()
            with ss.repository_lock(other) as wrong:
                with self.assertRaises(ss.StateError):
                    with ss.parent_record_lock(path.parent, lock=wrong):
                        pass
            lock = ctx.lock
        with self.assertRaises(ss.StateError):
            with ss.parent_record_lock(path.parent, lock=lock):
                pass

    def test_nested_record_resolution_is_structural(self):
        # Synthetic headers only. No V2 claim or grandchild is issued.
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            nested_id = str(uuid.uuid4())
            nested = path.parent / "children" / nested_id
            nested.mkdir(mode=0o700, parents=True)
            nested.parent.chmod(0o700)
            header = deepcopy(state)
            header["execution_id"] = nested_id
            header["lineage"]["parent_execution_id"] = state["execution_id"]
            header["lineage"]["parent_checkpoint"] = ss.ref(path)
            checkpoint = nested / "checkpoint.json"
            checkpoint.write_bytes(ss.encode(header))
            checkpoint.chmod(0o600)
            evidence = nested / "straight-verify-fixture" / "children" / "not-an-execution"
            evidence.mkdir(mode=0o700, parents=True)
            self.assertEqual(ss.resolve_execution_record(evidence), nested)
            self.assertEqual(ss.resolve_execution_record(path.parent), path.parent)

    def test_malformed_record_boundaries_and_aliases(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            bad = path.parent / "children" / "invalid"
            bad.mkdir(mode=0o700, parents=True)
            bad.parent.chmod(0o700)
            with self.assertRaises(ss.StateError):
                ss.resolve_execution_record(bad)
            missing = bad.parent / str(uuid.uuid4())
            missing.mkdir(mode=0o700)
            with self.assertRaises(ss.StateError):
                ss.resolve_execution_record(missing)
            malformed = missing / "checkpoint.json"
            malformed.write_bytes(ss.encode({"schema_version": 2, "execution_id": missing.name}))
            malformed.chmod(0o600)
            with self.assertRaises(ss.StateError):
                ss.resolve_execution_record(missing)
            alias = self.base / "record-alias"
            alias.symlink_to(path.parent, target_is_directory=True)
            with self.assertRaises(ss.StateError):
                ss.resolve_execution_record(alias)
            with self.assertRaises(ss.StateError):
                ss.resolve_execution_record(path.parent / ".." / path.parent.name)

    def test_claimed_active_child_and_controls_are_immutable(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            store = child.ChildStore(path)
            store.evidence("historical.json", {"fixture": 1}, lock=ctx.lock)
            candidate = self.start_candidate(store, state, ctx.lock)
            before = path.read_bytes()
            historical = (path.parent / "historical.json").read_bytes()
            # Synthetic control records exercise sealing without issuing a V2 claim.
            for name in ("resume-claim.json", "child-binding.json", ".resume-claim-partial",
                         ".child-binding-partial", ".child-update-pending", ".child-evidence-partial",
                         ".child-checkpoint-partial", "RESUME-CLAIM.JSON"):
                control = path.parent / name
                control.write_text("{}")
                try:
                    with self.subTest(name=name):
                        with self.assertRaises(ss.StateError):
                            store.save(candidate, lock=ctx.lock)
                        with self.assertRaises(ss.StateError):
                            store.evidence("new.json", {}, lock=ctx.lock)
                        with self.assertRaises(ss.StateError):
                            ss.atomic_write(path.parent / "historical.json", b"changed")
                        with self.assertRaises(ss.StateError):
                            ss.Store(path.parent).evidence("new.json", {})
                finally:
                    control.unlink()
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual((path.parent / "historical.json").read_bytes(), historical)

    def test_published_synthetic_claim_seals_active_child(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            candidate = self.start_candidate(child.ChildStore(path), state, ctx.lock)
            # A valid synthetic claim is written only to the isolated fixture.
            c = dict(schema_version=1, claim_id=str(uuid.uuid4()), parent_execution_id=state["execution_id"],
                     parent_checkpoint_revision=state["revision"], parent_checkpoint_sha256=ss.ref(path)["sha256"],
                     batch_id=state["batch_id"], authorized_resume_task_id=state["task_order"][0],
                     expected_recovery_head=state["last_verified_head"],
                     approved_manifest_digest=state["manifest"]["sha256"], repository=state["repository"],
                     created_at=ss.now())
            c["authorization_sha256"] = claim.authorization_digest(claim.authorization_from_claim(c))
            claim.validate_claim(c)
            control = path.parent / "resume-claim.json"
            control.write_bytes(ss.encode(c))
            control.chmod(0o600)
            with self.assertRaises(ss.StateError):
                child.ChildStore(path).save(candidate, lock=ctx.lock)
            with self.assertRaises(ss.StateError):
                child.ChildStore(path).evidence("new.json", {}, lock=ctx.lock)
            b = dict(schema_version=1, binding_id=str(uuid.uuid4()),
                     parent_execution_id=c["parent_execution_id"],
                     parent_checkpoint_revision=c["parent_checkpoint_revision"],
                     parent_checkpoint_sha256=c["parent_checkpoint_sha256"],
                     resume_claim_id=c["claim_id"], resume_claim_sha256=ss.ref(control)["sha256"],
                     authorization_sha256=c["authorization_sha256"], child_execution_id=str(uuid.uuid4()),
                     batch_id=c["batch_id"], authorized_resume_task_id=c["authorized_resume_task_id"],
                     expected_recovery_head=c["expected_recovery_head"],
                     approved_manifest_digest=c["approved_manifest_digest"], repository=c["repository"],
                     created_at=ss.now())
            binding.validate_binding(b)
            binding_path = path.parent / "child-binding.json"
            binding_path.write_bytes(ss.encode(b))
            binding_path.chmod(0o600)
            control.unlink()
            with self.assertRaises(ss.StateError):
                child.ChildStore(path).save(candidate, lock=ctx.lock)
            with self.assertRaises(ss.StateError):
                child.ChildStore(path).evidence("new.json", {}, lock=ctx.lock)

    def test_record_lock_process_contention(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            candidate = self.start_candidate(child.ChildStore(path), state, ctx.lock)
            code = ("import fcntl,os,sys; fd=os.open(sys.argv[1],os.O_RDONLY); "
                    "fcntl.flock(fd,fcntl.LOCK_EX); print('locked',flush=True); sys.stdin.readline()")
            proc = subprocess.Popen([sys.executable, "-c", code, str(path.parent)], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(proc.stdout.readline().strip(), "locked")
                with self.assertRaises(ss.StateError):
                    child.ChildStore(path).save(candidate, lock=ctx.lock)
                with self.assertRaises(ss.StateError):
                    child.ChildStore(path).evidence("new.json", {}, lock=ctx.lock)
                proc.communicate("\n", timeout=10)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(child.ChildStore(path).save(candidate, lock=ctx.lock)["revision"], 2)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_v2_binding_reserves_identity_without_initialization(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
        assessment = self.assess(path)
        self.assertEqual(assessment["classification"], "ELIGIBLE", assessment["blocking_reasons"])
        with patch("child_state_store.initialize_child", side_effect=AssertionError("no initialization")):
            with self.claim(path, self.auth(assessment)) as ctx:
                bound = binding.bind_child(ctx, path)
                self.assertEqual(bound["parent_execution_id"], state["execution_id"])
        self.assertFalse((path.parent / "children").exists())


if __name__ == "__main__":
    unittest.main()
