import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import child_binding as cb
import resume_claim as rc
import state_store as ss
import test_resume_claim as claim_fixtures


class ChildBindingTests(unittest.TestCase):
    setUp = claim_fixtures.ResumeClaimTests.setUp
    git = claim_fixtures.ResumeClaimTests.git
    prompt = claim_fixtures.ResumeClaimTests.prompt
    save = claim_fixtures.ResumeClaimTests.save
    run_sequence = claim_fixtures.ResumeClaimTests.run_sequence
    trace = claim_fixtures.ResumeClaimTests.trace
    initial = claim_fixtures.ResumeClaimTests.initial
    between = claim_fixtures.ResumeClaimTests.between
    assess = claim_fixtures.ResumeClaimTests.assess
    auth = claim_fixtures.ResumeClaimTests.auth
    prepare = claim_fixtures.ResumeClaimTests.prepare
    claim = claim_fixtures.ResumeClaimTests.claim

    def test_binding_and_digests(self):
        path, auth = self.prepare(between=True)
        before = {p: p.read_bytes() for p in path.parent.rglob("*") if p.is_file()}
        with self.claim(path, auth) as ctx:
            bound = cb.bind_child(ctx, path)
            record = path.parent / "child-binding.json"
            self.assertEqual(json.loads(record.read_text()), bound)
            self.assertEqual(record.stat().st_mode & 0o777, 0o600)
            self.assertEqual(cb.validate_binding(bound), bound)
            claim_path = path.parent / "resume-claim.json"
            self.assertEqual(bound["resume_claim_sha256"], ss.digest(claim_path.read_bytes()))
            for key in ("parent_execution_id", "parent_checkpoint_revision", "parent_checkpoint_sha256",
                        "authorization_sha256", "batch_id", "authorized_resume_task_id",
                        "expected_recovery_head", "approved_manifest_digest", "repository"):
                self.assertEqual(bound[key], ctx.claim[key])
            self.assertEqual(bound["resume_claim_id"], ctx.claim["claim_id"])
            self.assertNotEqual(bound["child_execution_id"], bound["parent_execution_id"])
            self.assertEqual(bound["authorized_resume_task_id"], "T-02")
        for p, raw in before.items():
            self.assertEqual(p.read_bytes(), raw)

    def test_strict_schema(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            binding = cb.bind_child(ctx, path)
        for edit in (lambda b: b.update(schema_version=True), lambda b: b.update(extra=1),
                     lambda b: b.update(parent_checkpoint_revision=True),
                     lambda b: b.update(child_execution_id=b["parent_execution_id"]),
                     lambda b: b.update(resume_claim_sha256="bad"),
                     lambda b: b.update(created_at="2020-01-01"),
                     lambda b: b["repository"].update(identity=[])):
            bad = copy.deepcopy(binding)
            edit(bad)
            with self.assertRaises(cb.BindingError):
                cb.validate_binding(bad)

    def test_duplicate_and_alternate_root(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            cb.bind_child(ctx, path)
            with self.assertRaises(cb.BindingError):
                cb.bind_child(ctx, path)
            with self.assertRaises(TypeError):
                cb.bind_child(ctx, path, state_root=self.base / "other")
            with self.assertRaises(TypeError):
                cb.bind_child(ctx, path, child_execution_id="chosen")

    def test_released_and_fabricated_context(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            fake = rc.ClaimedResume(ctx.assessment, ctx.claim, ctx.lock)
            with self.assertRaises(cb.BindingError):
                cb.bind_child(fake, path)
        with self.assertRaises(cb.BindingError):
            cb.bind_child(ctx, path)
        self.assertFalse((path.parent / "child-binding.json").exists())

    def test_invalid_lock_rejected(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            with patch.object(ctx.lock, "_active", False):
                with self.assertRaises(cb.BindingError):
                    cb.bind_child(ctx, path)

    def test_mutated_context_claim_or_assessment(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            for value in (ctx.claim, ctx.assessment):
                value["unexpected"] = True
                try:
                    with self.assertRaises(cb.BindingError):
                        cb.bind_child(ctx, path)
                finally:
                    del value["unexpected"]
            self.assertFalse((path.parent / "child-binding.json").exists())

    def test_changed_checkpoint_or_durable_claim(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            for target in (path, path.parent / "resume-claim.json"):
                original = target.read_bytes()
                target.write_bytes(original + b" ")
                try:
                    with self.assertRaises(cb.BindingError):
                        cb.bind_child(ctx, path)
                finally:
                    target.write_bytes(original)
            self.assertFalse((path.parent / "child-binding.json").exists())

    def test_changed_input_and_evidence(self):
        path, auth = self.prepare(between=True)
        evidence = next(path.parent.glob("decision-*.json"))
        with self.claim(path, auth) as ctx:
            for target in (self.manifest, evidence):
                original = target.read_bytes()
                target.write_bytes(original + b" ")
                try:
                    with self.assertRaises(cb.BindingError):
                        cb.bind_child(ctx, path)
                finally:
                    target.write_bytes(original)
            self.assertFalse((path.parent / "child-binding.json").exists())

    def test_active_parent_save_and_evidence_protected(self):
        path, auth = self.prepare()
        store = ss.Store(path.parent)
        before = path.read_bytes()
        with self.claim(path, auth) as ctx:
            with self.assertRaises(ss.StateError):
                store.save(ss.load(path))
            for name in ("checkpoint.json", "resume-claim.json", "child-binding.json",
                         ".resume-claim-any", ".child-binding-any", ".checkpoint-any",
                         "RESUME-CLAIM.JSON", "CHILD-BINDING.JSON", "CHECKPOINT.JSON",
                         "approved-inputs.json"):
                with self.subTest(name=name), self.assertRaises(ss.StateError):
                    store.evidence(name, {})
            with self.assertRaises(ss.StateError):
                ss.atomic_write(path.parent / "approved-inputs.json", b"changed")
            cb.bind_child(ctx, path)
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(ss.StateError):
            store.save(ss.load(path))

    def test_nested_evidence_and_alias_protected(self):
        path, auth = self.prepare(between=True)
        alias = self.base / "alias"
        alias.symlink_to(path.parent, target_is_directory=True)
        with self.claim(path, auth):
            with self.assertRaises(ss.StateError):
                ss.atomic_write(alias / "prompts" / "0001.md", b"changed")
            with self.assertRaises(ss.StateError):
                ss.Store(path.parent / "prompts").evidence("0001.md", {})
            with self.assertRaises(cb.BindingError):
                # Canonical parent path is mandatory for binding.
                cb.bind_child(rc.ClaimedResume({}, {}, None), alias / path.name)

    def test_malformed_claim_and_staging_block_writes(self):
        path, auth = self.prepare()
        store = ss.Store(path.parent)
        for name in ("resume-claim.json", ".resume-claim-partial", "child-binding.json",
                     ".child-binding-partial"):
            target = path.parent / name
            target.write_text("{}")
            try:
                with self.assertRaises(ss.StateError):
                    store.save(ss.load(path))
                with self.assertRaises(ss.StateError):
                    store.evidence("new.json", {})
                with self.assertRaises(rc.ClaimError):
                    with self.claim(path, auth):
                        pass
            finally:
                target.unlink()

    def test_unresolved_stages_and_binding_block(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            for name in (".resume-claim-partial", ".child-binding-partial", "child-binding.json"):
                target = path.parent / name
                target.write_text("{}")
                try:
                    with self.assertRaises(cb.BindingError):
                        cb.bind_child(ctx, path)
                finally:
                    target.unlink()

    def test_link_failure_preserves_stage_and_claim(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            claim = (path.parent / "resume-claim.json").read_bytes()
            with patch("resume_claim.os.link", side_effect=OSError("fixture failure")):
                with self.assertRaises(cb.BindingError):
                    cb.bind_child(ctx, path)
            self.assertTrue(list(path.parent.glob(".child-binding-*")))
            self.assertEqual((path.parent / "resume-claim.json").read_bytes(), claim)
            with self.assertRaises(cb.BindingError):
                cb.bind_child(ctx, path)

    def test_sync_failure_preserves_published_binding(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            with patch("resume_claim._sync_directory", side_effect=OSError("fixture failure")):
                with self.assertRaises(cb.BindingError):
                    cb.bind_child(ctx, path)
            self.assertTrue((path.parent / "child-binding.json").exists())
            self.assertTrue(list(path.parent.glob(".child-binding-*")))
            with self.assertRaises(cb.BindingError):
                cb.bind_child(ctx, path)

    def test_process_exit_preserves_binding(self):
        path, auth = self.prepare()
        code = (
            "import json,sys,os; import resume_claim as rc; import child_binding as cb; "
            "ctx=rc.claim_resume(json.loads(sys.argv[1]),sys.argv[2],original_manifest=sys.argv[3]); "
            "owner=ctx.__enter__(); cb.bind_child(owner,sys.argv[2]); os._exit(0)"
        )
        proc = subprocess.run([sys.executable, "-c", code, json.dumps(auth), str(path), str(self.manifest)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((path.parent / "child-binding.json").is_file())
        with self.assertRaises(rc.ClaimError):
            with self.claim(path, auth):
                pass

    def test_unclaimed_v1_and_existing_evidence(self):
        path, _ = self.prepare()
        store = ss.Store(path.parent)
        original = ss.load(path)
        updated = store.save(original)
        self.assertEqual(updated["schema_version"], 1)
        self.assertEqual(updated["revision"], original["revision"] + 1)
        store.evidence("fixture.json", {"value": 1})
        with self.assertRaises(ss.StateError):
            store.evidence("fixture.json", {"value": 2})

    def test_failed_initial_publication_cannot_retry_in_context(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as ctx:
            with patch("resume_claim.tempfile.mkstemp", side_effect=OSError("fixture failure")):
                with self.assertRaises(cb.BindingError):
                    cb.bind_child(ctx, path)
            with self.assertRaises(cb.BindingError):
                cb.bind_child(ctx, path)


if __name__ == "__main__":
    unittest.main()
