import hashlib
import json
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

import recovery_verifier as rv
import sequence_runner
import state_store as ss
import test_sequence_runner as fixtures


class RecoveryTests(unittest.TestCase):
    git = fixtures.SequenceRunnerTests.git
    prompt = fixtures.SequenceRunnerTests.prompt
    save = fixtures.SequenceRunnerTests.save
    run_sequence = fixtures.SequenceRunnerTests.run_sequence
    trace = fixtures.SequenceRunnerTests.trace

    def setUp(self):
        fixtures.SequenceRunnerTests.setUp(self)
        self.base = self.base.resolve()
        self.root = self.root.resolve()
        self.manifest = self.manifest.resolve()
        self.fake = self.fake.resolve()
        self.batch["project_directory"] = str(self.root)
        self.batch["tasks"] = self.batch["tasks"][:2]
        self.save()

    def initial(self):
        real = ss.Store.save
        def stop(store, state):
            saved = real(store, state)
            if saved["revision"] == 1:
                raise SystemExit("simulated abrupt exit")
            return saved
        with patch.object(ss.Store, "save", stop):
            with self.assertRaises(SystemExit):
                self.run_sequence()
        return next((self.base / "evidence").glob("straight-batch-*/checkpoint.json"))

    def between(self):
        real = sequence_runner.task_context.prepare_task_context
        def stop(batch, task_id, **kwargs):
            if task_id == "T-02":
                raise RuntimeError("fixture stop before successor")
            return real(batch, task_id, **kwargs)
        with patch("sequence_runner.task_context.prepare_task_context", side_effect=stop):
            result = self.run_sequence()
        return Path(result["execution_directory"]) / "checkpoint.json"

    def attempt(self, mode="early_usage", mutate=""):
        script = self.fake.read_text()
        marker = 'if mode == "timeout":'
        early = '''
if mode.startswith("early_"):
    message = {"early_usage": "Usage limit reached", "early_auth": "Authentication failed",
               "early_network": "Network error", "early_approval": "Approval required"}[mode]
    print(json.dumps({"type": "thread.started", "thread_id": "fixture"}), flush=True)
    EXTRA
    print(json.dumps({"type": "error", "message": message}), flush=True)
    print(message, file=sys.stderr, flush=True)
    sys.exit(1)
'''
        script = script.replace(marker, early.replace("EXTRA", mutate or "pass") + "\n" + marker)
        self.fake.write_text(script)
        self.prompt(2, mode)
        result = self.run_sequence()
        return Path(result["execution_directory"]) / "checkpoint.json"

    def assess(self, path):
        with patch("runner.run_task", side_effect=AssertionError("must not launch")), patch(
                "execution_verifier.verify_task", side_effect=AssertionError("must not verify")):
            return rv.assess_recovery(path, original_manifest=self.manifest)

    def assertClass(self, path, expected):
        result = self.assess(path)
        self.assertEqual(result["classification"], expected, result["blocking_reasons"])
        return result

    def state(self, path):
        return json.loads(path.read_text())

    def write_state(self, path, state):
        path.write_text(json.dumps(state, indent=2) + "\n")

    def change_decision(self, path, edit):
        state = self.state(path)
        ref = state["tasks"][0]["decision"]["evidence"]
        archive = Path(ref["path"])
        decision = json.loads(archive.read_text())
        edit(decision)
        archive.write_text(json.dumps(decision))
        ref["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.write_state(path, state)

    def auth(self, assessment):
        return dict(original_execution_id=assessment["original_execution_id"],
                    original_checkpoint_revision=assessment["checkpoint_revision"],
                    original_checkpoint_sha256=assessment["checkpoint_sha256"],
                    batch_id=assessment["batch_id"],
                    authorized_resume_task_id=assessment["candidate_resume_task_id"],
                    expected_recovery_head=assessment["expected_recovery_head"],
                    approved_manifest_digest=assessment["approved_manifest_digest"], resume_authorized=True)

    def test_initial_checkpoint_eligible(self):
        path = self.initial()
        result = self.assertClass(path, "ELIGIBLE")
        self.assertEqual(result["candidate_resume_task_id"], "T-01")
        self.assertEqual(result["verified_completed_prefix"], [])
        self.assertTrue(result["explicit_authorization_required"])
        self.assertEqual(self.trace(), [])

    def test_verified_prefix_and_immutability(self):
        path = self.between()
        directory = path.parent
        before = {str(p): p.read_bytes() for p in directory.rglob("*") if p.is_file()}
        trace = self.trace()
        index = (self.root / ".git/index").read_bytes()
        result = self.assertClass(path, "ELIGIBLE")
        self.assertEqual(index, (self.root / ".git/index").read_bytes())
        self.assertEqual(result["verified_completed_prefix"], ["T-01"])
        self.assertEqual(result["remaining_task_order"], ["T-02"])
        self.assertEqual(result["candidate_resume_task_id"], "T-02")
        self.assertEqual(result["expected_recovery_head"], self.git("rev-parse", "HEAD").strip())
        self.assertEqual(before, {str(p): p.read_bytes() for p in directory.rglob("*") if p.is_file()})
        self.assertEqual(trace, self.trace())
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_complete_rejected(self):
        result = self.run_sequence()
        self.assertEqual(result["status"], "COMPLETE", result["stop_reasons"])
        self.assertClass(Path(result["execution_directory"]) / "checkpoint.json", "ALREADY_COMPLETE")

    def test_noncontiguous_and_revision_invalid(self):
        path = self.between()
        state = self.state(path)
        state["tasks"][0]["status"] = "NOT_STARTED"
        self.write_state(path, state)
        self.assertClass(path, "INVALID_STATE")

    def test_revision_mismatch(self):
        path = self.initial()
        state = self.state(path)
        state["revision"] = 999
        self.write_state(path, state)
        self.assertClass(path, "INVALID_STATE")

    def test_historical_head_chain_mismatch(self):
        path = self.between()
        self.change_decision(path, lambda d: d["pre_git"]["state"].update(head="a" * 40))
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_changed_original_manifest(self):
        path = self.initial()
        self.manifest.write_bytes(self.manifest.read_bytes() + b"\n")
        self.assertClass(path, "INPUT_MISMATCH")

    def test_changed_original_prompt(self):
        path = self.initial()
        self.prompt(1, "different")
        self.assertClass(path, "INPUT_MISMATCH")

    def test_changed_archived_manifest(self):
        path = self.initial()
        archive = path.parent / "approved-manifest.json"
        archive.write_bytes(archive.read_bytes() + b" ")
        self.assertClass(path, "INPUT_MISMATCH")

    def test_changed_archived_prompt(self):
        path = self.initial()
        (path.parent / "approved-prompts/0001.md").write_text("changed")
        self.assertClass(path, "INPUT_MISMATCH")

    def test_original_reference_must_match_trusted_path(self):
        path = self.initial()
        alternate = self.base / "copy.json"
        alternate.write_bytes(self.manifest.read_bytes())
        result = rv.assess_recovery(path, original_manifest=alternate)
        self.assertEqual(result["classification"], "INPUT_MISMATCH")

    def test_missing_decision_archive(self):
        path = self.between()
        (path.parent / "decision-0001.json").unlink()
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_modified_decision_archive(self):
        path = self.between()
        (path.parent / "decision-0001.json").write_text("{}")
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_modified_generated_prompt(self):
        path = self.between()
        (path.parent / "prompts/0001.md").write_text("changed")
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_missing_execution_evidence(self):
        path = self.between()
        state = self.state(path)
        ref = state["tasks"][0]["decision"]["evidence_files"][0]
        Path(ref["path"]).unlink()
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_modified_execution_evidence(self):
        path = self.between()
        state = self.state(path)
        ref = state["tasks"][0]["decision"]["evidence_files"][0]
        Path(ref["path"]).write_bytes(b"changed")
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_symlink_and_escape_rejected(self):
        path = self.between()
        state = self.state(path)
        ref = state["tasks"][0]["decision"]["evidence_files"][0]
        original = Path(ref["path"])
        outside = self.base / "outside"
        outside.write_bytes(original.read_bytes())
        original.unlink()
        original.symlink_to(outside)
        self.assertClass(path, "EVIDENCE_MISMATCH")
        ref["path"] = str(outside)
        self.write_state(path, state)
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_contradictory_verified_and_mcp(self):
        path = self.between()
        self.change_decision(path, lambda d: d.update(can_proceed=False))
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_required_mcp_revalidated(self):
        path = self.between()
        state = self.state(path)
        # A different approved task contract cannot be substituted in the archive.
        archive = path.parent / "approved-manifest.json"
        batch = json.loads(archive.read_text())
        batch["tasks"][0]["required_mcp"] = ["missing"]
        archive.write_text(json.dumps(batch))
        self.assertClass(path, "INPUT_MISMATCH")

    def test_required_mcp_event_rejected_after_inventory_rehash(self):
        path = self.between()
        state = self.state(path)
        refs = state["tasks"][0]["decision"]["evidence_files"]
        ref = next(r for r in refs if r["path"].endswith("/events.jsonl"))
        events = Path(ref["path"])
        events.write_bytes(events.read_bytes().replace(b'"server1"', b'"other_server"'))
        ref["sha256"] = hashlib.sha256(events.read_bytes()).hexdigest()
        self.write_state(path, state)
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_verification_command_contract_rechecked(self):
        path = self.between()
        self.change_decision(path, lambda d: d["verification_commands"][0].update(argv=["false"]))
        self.assertClass(path, "EVIDENCE_MISMATCH")

    def test_original_prompt_symlink_rejected(self):
        path = self.initial()
        prompt = self.base / "prompt1.md"
        copy = self.base / "other.md"
        copy.write_bytes(prompt.read_bytes())
        prompt.unlink()
        prompt.symlink_to(copy)
        self.assertClass(path, "INPUT_MISMATCH")

    def test_repository_dirty_and_head_changed(self):
        path = self.between()
        (self.root / "untracked").write_text("dirty")
        self.assertClass(path, "REPOSITORY_MISMATCH")
        (self.root / "untracked").unlink()
        self.git("commit", "-q", "--allow-empty", "-m", "fixture change")
        self.assertClass(path, "REPOSITORY_MISMATCH")

    def test_origin_and_branch_changed(self):
        path = self.between()
        self.git("remote", "set-url", "origin", "https://example.invalid/other.git")
        self.assertClass(path, "REPOSITORY_MISMATCH")
        self.git("remote", "set-url", "origin", "https://example.invalid/straight.git")
        self.git("checkout", "-q", "-b", "other")
        self.assertClass(path, "REPOSITORY_MISMATCH")

    def test_unfinished_operation(self):
        path = self.initial()
        (self.root / ".git/MERGE_HEAD").write_text(self.head + "\n")
        self.assertClass(path, "REPOSITORY_MISMATCH")

    def test_partial_clone_requires_manual_review(self):
        path = self.initial()
        self.git("config", "remote.origin.promisor", "true")
        self.assertClass(path, "UNSUPPORTED_RECOVERY")

    def test_content_filter_never_invoked(self):
        path = self.initial()
        marker = self.base / "filter-ran"
        self.git("config", "filter.fixture.clean", f"touch {marker}; cat")
        (self.root / ".git/info/attributes").write_text("src1/a.txt filter=fixture\n")
        self.assertClass(path, "UNSUPPORTED_RECOVERY")
        self.assertFalse(marker.exists())

    def test_generic_failure_not_recoverable(self):
        self.prompt(2, "nonzero")
        result = self.run_sequence()
        self.assertClass(Path(result["execution_directory"]) / "checkpoint.json", "PM_REVIEW_REQUIRED")

    def test_active_lock(self):
        path = self.initial()
        with ss.repository_lock(self.root / ".git"):
            self.assertClass(path, "ACTIVE_EXECUTION")

    def test_running_and_unknown_never_eligible(self):
        path = self.initial()
        state = self.state(path)
        state = ss.transition(state, "T-01", "RUNNING")
        state["tasks"][0]["generated_prompt"] = {"path": str(path.parent / "prompts/0001.md"), "sha256": "a" * 64}
        state["revision"] = 2
        self.write_state(path, state)
        self.assertClass(path, "UNKNOWN_TASK_OUTCOME")
        state = ss.transition(state, "T-01", "UNKNOWN")
        state.update(status="STOPPED", stop_phase="execution", stop_reasons=["unknown"], revision=3)
        self.write_state(path, state)
        self.assertClass(path, "UNKNOWN_TASK_OUTCOME")

    def test_supported_pre_turn_interruptions(self):
        for mode in ("early_usage", "early_auth", "early_network"):
            with self.subTest(mode=mode):
                path = self.attempt(mode)
                result = self.assertClass(path, "ELIGIBLE")
                self.assertEqual(result["candidate_resume_task_id"], "T-02")
                # Restore the disposable repository for the next independent run.
                self.git("reset", "--hard", self.head)
                self.fake.write_text("#!" + sys.executable + "\n" + fixtures.FAKE)

    def test_approval_and_side_effects_not_recoverable(self):
        path = self.attempt("early_approval")
        self.assertClass(path, "PM_REVIEW_REQUIRED")

    def test_tool_activity_not_recoverable_even_when_clean(self):
        path = self.attempt("early_usage", 'print(json.dumps({"type": "turn.started"}), flush=True)')
        self.assertClass(path, "PM_REVIEW_REQUIRED")

    def test_authorization_bound_to_fresh_assessment(self):
        path = self.between()
        auth = self.auth(self.assertClass(path, "ELIGIBLE"))
        self.assertEqual(rv.validate_resume_authorization(auth, path, original_manifest=self.manifest)
                         ["classification"], "ELIGIBLE")
        for key, value in (("resume_authorized", 1), ("resume_authorized", False),
                           ("original_checkpoint_revision", True), ("original_checkpoint_sha256", "a" * 64),
                           ("authorized_resume_task_id", "T-01"), ("expected_recovery_head", "b" * 40)):
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    rv.validate_resume_authorization(dict(auth, **{key: value}), path,
                                                     original_manifest=self.manifest)
        (self.root / "dirty").write_text("x")
        with self.assertRaises(ValueError):
            rv.validate_resume_authorization(auth, path, original_manifest=self.manifest)


if __name__ == "__main__":
    unittest.main()
