"""Read-only V2 assessment against disposable repositories and a fake CLI."""
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
import unittest
import uuid

import child_binding as binding
import child_state_store as child
import execution_verifier
import recovery_verifier as recovery
import resume_claim as claims
import state_store as ss
import task_context
import test_lineage_verifier as fixtures


class V2RecoveryTests(unittest.TestCase):
    setUp = fixtures.LineageTests.setUp
    git = fixtures.LineageTests.git
    prompt = fixtures.LineageTests.prompt
    save = fixtures.LineageTests.save
    run_sequence = fixtures.LineageTests.run_sequence
    trace = fixtures.LineageTests.trace
    initial = fixtures.LineageTests.initial
    between = fixtures.LineageTests.between
    assess = fixtures.LineageTests.assess
    auth = fixtures.LineageTests.auth
    prepare = fixtures.LineageTests.prepare
    claim = fixtures.LineageTests.claim
    make_child = fixtures.LineageTests.make_child
    synthetic_grandchild = fixtures.LineageTests.synthetic_grandchild
    write_fixture = fixtures.LineageTests.write_fixture
    changed = fixtures.LineageTests.changed

    def classify(self, path, expected):
        result = self.assess(path)
        self.assertEqual(result["classification"], expected, result["blocking_reasons"])
        return result

    def execute_child_fixture(self, *, early=None, mode="ok"):
        if early:
            self.prompt(2, "early_" + early)
            script = self.fake.read_text()
            injection = """
if mode.startswith("early_"):
    message = {"early_usage": "Usage limit reached", "early_auth": "Authentication failed",
               "early_network": "Network error", "early_approval": "Approval required"}[mode]
    print(json.dumps({"type": "thread.started", "thread_id": "fixture"}), flush=True)
    print(json.dumps({"type": "error", "message": message}), flush=True)
    print(message, file=sys.stderr, flush=True)
    sys.exit(1)
"""
            self.fake.write_text(script.replace('if mode == "timeout":', injection + '\nif mode == "timeout":'))
        elif mode != "ok":
            self.prompt(2, mode)
        root, path = self.make_child(between=True)
        root_state = ss.load(root)
        previous = recovery.read_json(Path(root_state["tasks"][0]["decision"]["evidence"]["path"]))
        context = task_context.prepare_task_context(self.batch, "T-02", predecessor_decision=previous)
        prompts = path.parent / "prompts"
        prompts.mkdir(mode=0o700)
        generated = prompts / "0002.md"
        generated.write_text(task_context.prepare_prompt(context, manifest_directory=self.manifest.parent))
        generated.chmod(0o600)
        effective = deepcopy(context.batch)
        effective["tasks"][0]["prompt_file"] = str(generated)
        store = child.ChildStore(path)
        with ss.repository_lock(self.root / ".git") as lock:
            state = child.load(path)
            started = child.transition(state, "T-02", "RUNNING")
            started["tasks"][1]["generated_prompt"] = ss.ref(generated)
            state = store.save(started, lock=lock)
            decision = execution_verifier.verify_task(
                effective, "T-02", manifest_directory=self.manifest.parent, required_mcp=context.required_mcp,
                evidence_root=path.parent, executable=str(self.fake),
                capabilities={"test-model": {"medium"}}, timeout_seconds=10, verification_timeout=5)
            files = ss.sync_evidence_tree(Path(decision["execution_evidence"]["directory"]).parent, path.parent)
            ref = store.evidence("decision-0002.json", decision, lock=lock)
            state["tasks"][1]["decision"] = dict(
                implementation_verified=decision["implementation_verified"], can_proceed=decision["can_proceed"],
                stop_reasons=decision["stop_reasons"], evidence=ref, evidence_files=files,
                final_head=(decision["final_git"] or {}).get("head"))
            state = store.save(state, lock=lock)
            if decision["can_proceed"]:
                state = child.transition(state, "T-02", "VERIFIED")
                state.update(last_verified_head=decision["final_git"]["head"],
                             last_git=ss.git_record(decision["final_git"]))
                store.save(state, lock=lock)
            else:
                state = store.save(child.transition(state, "T-02", "STOPPED"), lock=lock)
                store.save(dict(state, status="STOPPED", stop_phase="execution",
                                stop_reasons=decision["stop_reasons"]), lock=lock)
        return root, path

    def test_initial_and_inherited_frontier_read_only(self):
        root, path = self.make_child(between=True)
        before = {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}
        index = (self.root / ".git/index").read_bytes()
        trace = self.trace()
        result = self.classify(path, "ELIGIBLE")
        self.assertEqual(result["verified_completed_prefix"], ["T-01"])
        self.assertEqual(result["candidate_resume_task_id"], "T-02")
        self.assertEqual(result["original_execution_id"], child.load(path)["execution_id"])
        self.assertNotEqual(result["original_execution_id"], ss.load(root)["execution_id"])
        auth = self.auth(result)
        self.assertEqual(recovery.validate_resume_authorization(auth, path, original_manifest=self.manifest), result)
        for key in auth:
            bad = dict(auth)
            bad[key] = False if key == "resume_authorized" else (
                auth[key] + 1 if key == "original_checkpoint_revision" else "wrong")
            with self.subTest(key=key), self.assertRaises(ValueError):
                recovery.validate_resume_authorization(bad, path, original_manifest=self.manifest)
        self.assertEqual(before, {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()})
        self.assertEqual(index, (self.root / ".git/index").read_bytes())
        self.assertEqual(trace, self.trace())
        self.assertFalse((path.parent / "resume-claim.json").exists())
        self.assertFalse((path.parent / "child-binding.json").exists())

    def test_empty_prefix_and_lock_reuse(self):
        _, path = self.make_child()
        self.assertEqual(self.classify(path, "ELIGIBLE")["candidate_resume_task_id"], "T-01")
        with ss.repository_lock(self.root / ".git") as lock:
            with patch("state_store.repository_lock", side_effect=AssertionError("nested lock")):
                result = recovery._assess_recovery(path, original_manifest=self.manifest, lock=lock)
            self.assertEqual(result["classification"], "ELIGIBLE", result)
            self.classify(path, "ACTIVE_EXECUTION")
        result = recovery._assess_recovery(path, original_manifest=self.manifest, lock=lock)
        self.assertEqual(result["classification"], "ACTIVE_EXECUTION")

    def test_inherited_and_newly_verified(self):
        _, path = self.execute_child_fixture()
        result = self.classify(path, "ELIGIBLE")
        self.assertEqual(result["verified_completed_prefix"], ["T-01", "T-02"])
        self.assertEqual(result["candidate_resume_task_id"], "T-03")

    def test_dirty_verified_predecessor_blocks(self):
        _, path = self.execute_child_fixture(mode="dirty")
        self.assertEqual(child.load(path)["tasks"][1]["status"], "VERIFIED")
        result = self.assess(path)
        self.assertNotEqual(result["classification"], "ELIGIBLE", result)
        self.assertTrue(result["blocking_reasons"])

    def test_recursive_lineage_and_claimed_parent(self):
        _, middle, path = self.synthetic_grandchild()
        self.assertEqual(self.classify(path, "ELIGIBLE")["candidate_resume_task_id"], "T-03")
        self.classify(middle, "PM_REVIEW_REQUIRED")

    def test_revision_inputs_and_ancestor_evidence(self):
        root, path = self.make_child(between=True)
        state = child.load(path)
        with self.changed(path, ss.encode(dict(state, revision=2))):
            self.classify(path, "INVALID_STATE")
        with self.changed(path, ss.encode(dict(state, execution_id=str(uuid.uuid4())))):
            self.classify(path, "INVALID_STATE")
        for file in (self.manifest, self.base / "prompt1.md"):
            with self.changed(file, file.read_bytes() + b" "):
                self.classify(path, "INPUT_MISMATCH")
        evidence = Path(ss.load(root)["tasks"][0]["decision"]["evidence_files"][0]["path"])
        with self.changed(evidence, evidence.read_bytes() + b" "):
            self.classify(path, "EVIDENCE_MISMATCH")
        with self.changed(root, root.read_bytes() + b" "):
            self.classify(path, "EVIDENCE_MISMATCH")

    def test_live_repository_mismatches(self):
        _, path = self.make_child()
        self.git("remote", "set-url", "origin", "https://example.invalid/other.git")
        self.classify(path, "REPOSITORY_MISMATCH")
        self.git("remote", "set-url", "origin", "https://example.invalid/straight.git")
        self.git("switch", "-q", "-c", "fixture-other")
        self.classify(path, "REPOSITORY_MISMATCH")
        self.git("switch", "-q", "main")
        dirty = self.root / "untracked"
        dirty.write_text("fixture")
        self.classify(path, "REPOSITORY_MISMATCH")
        dirty.unlink()
        tracked = self.root / "src1/a.txt"
        tracked.write_text("fixture")
        self.classify(path, "REPOSITORY_MISMATCH")
        self.git("add", "src1/a.txt")
        self.classify(path, "REPOSITORY_MISMATCH")
        self.git("commit", "-q", "-m", "fixture changed head")
        self.classify(path, "REPOSITORY_MISMATCH")

    def test_running_unknown_and_staging(self):
        _, path = self.make_child()
        state = child.load(path)
        state["tasks"][0].update(status="RUNNING", generated_prompt=state["prompts"][0]["reference"])
        state.update(current_task_id="T-01", revision=2)
        with self.changed(path, ss.encode(state)):
            self.classify(path, "UNKNOWN_TASK_OUTCOME")
        state["tasks"][0]["status"] = "UNKNOWN"
        state["revision"] = 3
        with self.changed(path, ss.encode(state)):
            self.classify(path, "UNKNOWN_TASK_OUTCOME")
        stage = path.parent / ".resume-claim-partial"
        stage.write_text("{}")
        try:
            self.classify(path, "PM_REVIEW_REQUIRED")
        finally:
            stage.unlink()

    def test_supported_pre_turn_usage(self):
        _, path = self.execute_child_fixture(early="usage")
        self.assertEqual(self.classify(path, "ELIGIBLE")["candidate_resume_task_id"], "T-02")

    def test_supported_pre_turn_authentication(self):
        _, path = self.execute_child_fixture(early="auth")
        self.classify(path, "ELIGIBLE")

    def test_supported_pre_turn_network(self):
        _, path = self.execute_child_fixture(early="network")
        self.classify(path, "ELIGIBLE")

    def test_unsupported_pre_turn(self):
        _, path = self.execute_child_fixture(early="approval")
        self.classify(path, "PM_REVIEW_REQUIRED")

    def test_completed(self):
        _, path = self.execute_child_fixture()
        self.classify(path, "ELIGIBLE")
        state = child.load(path)
        previous = recovery.read_json(Path(state["tasks"][1]["decision"]["evidence"]["path"]))
        context = task_context.prepare_task_context(self.batch, "T-03", predecessor_decision=previous)
        generated = path.parent / "prompts" / "0003.md"
        generated.write_text(task_context.prepare_prompt(context, manifest_directory=self.manifest.parent))
        generated.chmod(0o600)
        effective = deepcopy(context.batch)
        effective["tasks"][0]["prompt_file"] = str(generated)
        store = child.ChildStore(path)
        with ss.repository_lock(self.root / ".git") as lock:
            state = child.transition(state, "T-03", "RUNNING")
            state["tasks"][2]["generated_prompt"] = ss.ref(generated)
            state = store.save(state, lock=lock)
            decision = execution_verifier.verify_task(
                effective, "T-03", manifest_directory=self.manifest.parent, required_mcp=context.required_mcp,
                evidence_root=path.parent, executable=str(self.fake), capabilities={"test-model": {"medium"}},
                timeout_seconds=10, verification_timeout=5)
            self.assertTrue(decision["can_proceed"], decision["stop_reasons"])
            files = ss.sync_evidence_tree(Path(decision["execution_evidence"]["directory"]).parent, path.parent)
            ref = store.evidence("decision-0003.json", decision, lock=lock)
            state["tasks"][2]["decision"] = dict(implementation_verified=True, can_proceed=True,
                stop_reasons=[], evidence=ref, evidence_files=files, final_head=decision["final_git"]["head"])
            state = store.save(state, lock=lock)
            state = child.transition(state, "T-03", "VERIFIED")
            state.update(last_verified_head=decision["final_git"]["head"], last_git=ss.git_record(decision["final_git"]))
            state = store.save(state, lock=lock)
            store.save(dict(state, status="COMPLETE"), lock=lock)
        self.classify(path, "ALREADY_COMPLETE")

    def test_v2_claim_blocks_further_eligibility(self):
        _, path = self.make_child()
        result = self.classify(path, "ELIGIBLE")
        with (
            patch("child_state_store.initialize_child", side_effect=AssertionError("no initialization")),
            patch("runner.run_task", side_effect=AssertionError("no execution")),
        ):
            with claims.claim_resume(self.auth(result), path, original_manifest=self.manifest) as ctx:
                binding.bind_child(ctx, path)
                self.assertNotEqual(recovery._assess_recovery(
                    path, original_manifest=self.manifest, lock=ctx.lock)["classification"], "ELIGIBLE")
            self.classify(path, "PM_REVIEW_REQUIRED")
        self.assertFalse((path.parent / "children").exists())


if __name__ == "__main__":
    unittest.main()
