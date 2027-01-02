"""V2 claim and binding contracts on disposable repositories."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
import uuid
from unittest.mock import patch

import child_binding as binding
import child_state_store as child
import recovery_verifier as recovery
import resume_claim as claims
import state_store as ss
import test_v2_recovery as fixtures


class V2ClaimBindingTests(unittest.TestCase):
    setUp = fixtures.V2RecoveryTests.setUp
    git = fixtures.V2RecoveryTests.git
    prompt = fixtures.V2RecoveryTests.prompt
    save = fixtures.V2RecoveryTests.save
    run_sequence = fixtures.V2RecoveryTests.run_sequence
    trace = fixtures.V2RecoveryTests.trace
    initial = fixtures.V2RecoveryTests.initial
    between = fixtures.V2RecoveryTests.between
    assess = fixtures.V2RecoveryTests.assess
    auth = fixtures.V2RecoveryTests.auth
    prepare = fixtures.V2RecoveryTests.prepare
    claim = fixtures.V2RecoveryTests.claim
    make_child = fixtures.V2RecoveryTests.make_child
    synthetic_grandchild = fixtures.V2RecoveryTests.synthetic_grandchild
    write_fixture = fixtures.V2RecoveryTests.write_fixture
    execute_child_fixture = fixtures.V2RecoveryTests.execute_child_fixture
    changed = fixtures.V2RecoveryTests.changed

    def eligible(self, path):
        result = self.assess(path)
        self.assertEqual(result["classification"], "ELIGIBLE", result["blocking_reasons"])
        return result

    def test_claim_binding_immediate_parent_and_immutability(self):
        root, path = self.make_child(between=True)
        state = child.load(path)
        store = child.ChildStore(path)
        evidence = store.evidence
        original = path.read_bytes()
        historical = {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}
        assessment = self.eligible(path)
        with (
            patch("child_state_store.initialize_child", side_effect=AssertionError("no initialization")),
            patch("runner.run_task", side_effect=AssertionError("no execution")),
            patch("execution_verifier.verify_task", side_effect=AssertionError("no execution")),
        ):
            with self.claim(path, self.auth(assessment)) as ctx:
                claim_path = path.parent / "resume-claim.json"
                self.assertEqual(ctx.claim["parent_execution_id"], state["execution_id"])
                self.assertNotEqual(ctx.claim["parent_execution_id"], ss.load(root)["execution_id"])
                self.assertEqual(ctx.claim["parent_checkpoint_revision"], state["revision"])
                self.assertEqual(ctx.claim["parent_checkpoint_sha256"], ss.digest(original))
                self.assertEqual(claims.validate_active_claim(ctx, path)[2], ss.ref(claim_path)["sha256"])
                bound = binding.bind_child(ctx, path)
                self.assertEqual(bound["parent_execution_id"], state["execution_id"])
                self.assertEqual(bound["resume_claim_sha256"], ss.ref(claim_path)["sha256"])
                self.assertEqual(binding.validate_durable_binding(ctx, path, bound)[2], bound)
                with self.assertRaises(ValueError):
                    binding.bind_child(ctx, path)
                with self.assertRaises(ValueError):
                    store.save(state, lock=ctx.lock)
                with self.assertRaises(ValueError):
                    evidence("late.json", {}, lock=ctx.lock)
                with self.assertRaises(ValueError):
                    with self.claim(path, self.auth(assessment)):
                        self.fail("duplicate claim")
        self.assertEqual(path.read_bytes(), original)
        for p, raw in historical.items():
            self.assertEqual(p.read_bytes(), raw)
        self.assertFalse((path.parent / "children").exists())
        with self.assertRaises(ValueError):
            claims.validate_active_claim(ctx, path)
        with self.assertRaises(ValueError):
            with self.claim(path, self.auth(assessment)):
                self.fail("claim reused")

    def test_active_context_and_lock_are_required(self):
        _, path = self.make_child()
        with self.claim(path, self.auth(self.eligible(path))) as ctx:
            fake = claims.ClaimedResume(ctx.assessment, ctx.claim, ctx.lock)
            with self.assertRaises(ValueError):
                claims.validate_active_claim(fake, path)
            with patch.object(ctx.lock, "_active", False):
                with self.assertRaises(ValueError):
                    claims.validate_active_claim(ctx, path)
            ctx.assessment["candidate_resume_task_id"] = "wrong"
            with self.assertRaises(ValueError):
                claims.validate_active_claim(ctx, path)
        self.assertFalse((path.parent / "child-binding.json").exists())

    def test_active_claim_rechecks_inputs_evidence_and_repository(self):
        root, path = self.make_child(between=True)
        evidence = Path(ss.load(root)["tasks"][0]["decision"]["evidence_files"][0]["path"])
        with self.claim(path, self.auth(self.eligible(path))) as ctx:
            for file in (self.manifest, self.base / "prompt1.md", evidence, path,
                         path.parent / "resume-claim.json"):
                with self.subTest(file=file), self.changed(file, file.read_bytes() + b" "):
                    with self.assertRaises(ValueError):
                        claims.validate_active_claim(ctx, path)
            self.git("remote", "set-url", "origin", "https://example.invalid/other.git")
            with self.assertRaises(ValueError):
                claims.validate_active_claim(ctx, path)
            self.git("remote", "set-url", "origin", "https://example.invalid/straight.git")
            self.assertEqual(claims.validate_active_claim(ctx, path)[1], ctx.claim)

    def test_stale_revision_authorization_and_alias_rejected(self):
        _, path = self.make_child()
        auth = self.auth(self.eligible(path))
        with self.assertRaises(ValueError):
            with self.claim(path, dict(auth, original_checkpoint_revision=2)):
                self.fail("stale authorization")
        state = child.load(path)
        with self.changed(path, ss.encode(dict(state, revision=2))):
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    self.fail("invalid revision")
        alias = self.base / "alias"
        alias.symlink_to(path.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            with self.claim(alias / "checkpoint.json", auth):
                self.fail("aliased path")
        children = path.parent / "children"
        children.mkdir(mode=0o700)
        try:
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    self.fail("orphan child namespace")
        finally:
            children.rmdir()
        self.assertFalse((path.parent / "resume-claim.json").exists())

    def test_staging_blocks_issuance_and_active_validation(self):
        _, path = self.make_child()
        auth = self.auth(self.eligible(path))
        stage = path.parent / ".resume-claim-partial"
        with self.changed_stage(stage):
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    self.fail("staging must block claim")
        with self.claim(path, auth) as ctx:
            stage = path.parent / ".child-binding-partial"
            with self.changed_stage(stage):
                with self.assertRaises(ValueError):
                    binding.bind_child(ctx, path)
            children = path.parent / "children"
            children.mkdir(mode=0o700)
            try:
                with self.assertRaises(ValueError):
                    claims.validate_active_claim(ctx, path)
            finally:
                children.rmdir()
            self.assertFalse((path.parent / "child-binding.json").exists())

    def changed_stage(self, path):
        from contextlib import contextmanager
        @contextmanager
        def stage():
            path.write_text("{}")
            try:
                yield
            finally:
                path.unlink()
        return stage()

    def test_concurrent_claim_is_rejected(self):
        _, path = self.make_child()
        auth = self.auth(self.eligible(path))
        code = (
            "import json,sys; import resume_claim as rc; "
            "ctx=rc.claim_resume(json.loads(sys.argv[1]),sys.argv[2],original_manifest=sys.argv[3]); "
            "ctx.__enter__(); print('claimed',flush=True); sys.stdin.readline()"
        )
        proc = subprocess.Popen([sys.executable, "-c", code, json.dumps(auth), str(path), str(self.manifest)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), "claimed")
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    self.fail("concurrent claim")
            proc.communicate("\n", timeout=20)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertTrue((path.parent / "resume-claim.json").is_file())

    def test_claim_sync_failure_leaves_published_control(self):
        _, path = self.make_child()
        auth = self.auth(self.eligible(path))
        with patch("resume_claim._sync_directory", side_effect=OSError("fixture sync failure")):
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    self.fail("uncertain claim must not be acknowledged")
        self.assertTrue((path.parent / "resume-claim.json").exists())
        self.assertTrue(list(path.parent.glob(".resume-claim-*")))
        self.assertNotEqual(self.assess(path)["classification"], "ELIGIBLE")

    def test_binding_sync_failure_and_duplicate_attempt(self):
        _, path = self.make_child()
        with self.claim(path, self.auth(self.eligible(path))) as ctx:
            with patch("resume_claim._sync_directory", side_effect=OSError("fixture sync failure")):
                with self.assertRaises(ValueError):
                    binding.bind_child(ctx, path)
            self.assertTrue((path.parent / "child-binding.json").exists())
            self.assertTrue(list(path.parent.glob(".child-binding-*")))
            with self.assertRaises(ValueError):
                binding.bind_child(ctx, path)
        self.assertFalse((path.parent / "children").exists())

    def test_pre_turn_claim_and_binding(self):
        _, path = self.execute_child_fixture(early="usage")
        with self.claim(path, self.auth(self.eligible(path))) as ctx:
            self.assertEqual(ctx.claim["authorized_resume_task_id"], "T-02")
            bound = binding.bind_child(ctx, path)
            self.assertEqual(bound["expected_recovery_head"], child.load(path)["last_verified_head"])
        self.assertFalse((path.parent / "children").exists())

    def test_recursive_v2_ancestor_claim(self):
        root, middle, path = self.synthetic_grandchild()
        state = child.load(path)
        with self.claim(path, self.auth(self.eligible(path))) as ctx:
            self.assertEqual(claims.validate_active_claim(ctx, path)[1]["parent_execution_id"],
                             state["execution_id"])
            bound = binding.bind_child(ctx, path)
            self.assertEqual(bound["parent_execution_id"], state["execution_id"])
            self.assertNotEqual(bound["parent_execution_id"], ss.load(root)["execution_id"])
            evidence = Path(child.load(middle)["tasks"][1]["decision"]["evidence"]["path"])
            with self.changed(evidence, evidence.read_bytes() + b" "):
                with self.assertRaises(ValueError):
                    claims.validate_active_claim(ctx, path)
        self.assertFalse((path.parent / "children").exists())


if __name__ == "__main__":
    unittest.main()
