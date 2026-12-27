from contextlib import contextmanager
from copy import deepcopy
import json
import os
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

    def test_initial_empty_prefix_and_identity(self):
        with self.ready() as (parent, ctx, bound):
            path, state = self.initialize(parent, ctx, bound)
            self.assertEqual(path, parent.parent / "children" / bound["child_execution_id"] / "checkpoint.json")
            self.assertEqual(child.load(path), state)
            self.assertEqual(state["execution_id"], bound["child_execution_id"])
            self.assertEqual(state["schema_version"], 2)
            self.assertEqual(state["revision"], 1)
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
            verified = child.transition(saved, "T-01", "VERIFIED")
            verified["tasks"][0]["decision"] = dict(implementation_verified=True, can_proceed=True,
                stop_reasons=[], evidence=decision_ref, evidence_files=[decision_ref],
                final_head=state["resume_head"])
            saved = store.save(verified, lock=ctx.lock)
            successor = child.transition(saved, "T-02", "RUNNING")
            successor["tasks"][1]["generated_prompt"] = store.evidence("prompt2.json", {}, lock=ctx.lock)
            self.assertEqual(store.save(successor, lock=ctx.lock)["revision"], 4)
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
            stopped.update(status="STOPPED", stop_phase="test", stop_reasons=["fixture"])
            stopped = store.save(stopped, lock=ctx.lock)
            with self.assertRaises(ss.StateError):
                store.save(stopped, lock=ctx.lock)
            with self.assertRaises(ss.StateError):
                store.evidence("late.json", {}, lock=ctx.lock)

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
            with patch("child_state_store.os.replace", side_effect=OSError("fixture failure")):
                with self.assertRaises(ss.StateError):
                    store.save(state, lock=ctx.lock)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue((path.parent / ".child-update-pending").exists())
            with self.assertRaises(ss.StateError):
                store.save(state, lock=ctx.lock)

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


if __name__ == "__main__":
    unittest.main()
