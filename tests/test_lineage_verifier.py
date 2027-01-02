"""Read-only lineage tests. Multigeneration records are synthetic test fixtures only."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid

import child_binding as binding
import child_state_store as child
import execution_verifier
import lineage_verifier as lineage
import resume_claim as claims
import state_store as ss
import task_context
import test_resume_claim as fixtures
import test_sequence_runner as sequence_fixtures


class LineageTests(unittest.TestCase):
    git = sequence_fixtures.SequenceRunnerTests.git
    prompt = sequence_fixtures.SequenceRunnerTests.prompt
    save = sequence_fixtures.SequenceRunnerTests.save
    run_sequence = sequence_fixtures.SequenceRunnerTests.run_sequence
    trace = sequence_fixtures.SequenceRunnerTests.trace
    initial = fixtures.ResumeClaimTests.initial
    between = fixtures.ResumeClaimTests.between
    assess = fixtures.ResumeClaimTests.assess
    auth = fixtures.ResumeClaimTests.auth
    prepare = fixtures.ResumeClaimTests.prepare
    claim = fixtures.ResumeClaimTests.claim

    def setUp(self):
        sequence_fixtures.SequenceRunnerTests.setUp(self)
        self.base = self.base.resolve()
        self.root = self.root.resolve()
        self.manifest = self.manifest.resolve()
        self.fake = self.fake.resolve()
        self.batch["project_directory"] = str(self.root)
        self.save()

    def make_child(self, between=False):
        parent, auth = self.prepare(between=between)
        with self.claim(parent, auth) as ctx:
            bound = binding.bind_child(ctx, parent)
            path, _ = child.initialize_child(ctx, parent, bound, original_manifest=self.manifest)
        return parent, path

    def verify(self, path, **kwargs):
        return lineage.verify_lineage(path, original_manifest=self.manifest, **kwargs)

    def good(self, path):
        result = self.verify(path)
        self.assertEqual(result["status"], "VERIFIED", result["blocking_reasons"])
        return result

    def blocked(self, path, kind=None):
        result = self.verify(path)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertTrue(result["blocking_reasons"])
        self.assertEqual(result["verified_completed_prefix"], [])
        if kind:
            self.assertEqual(result["classification"], kind, result)
        return result

    @contextmanager
    def changed(self, path, raw):
        before = path.read_bytes()
        path.write_bytes(raw)
        try:
            yield
        finally:
            path.write_bytes(before)

    def write_fixture(self, path, value):
        path.write_bytes(ss.encode(value))
        path.chmod(0o600)

    def synthetic_grandchild(self):
        """Create fixture-only child evidence and a second edge. No production V2 resume API."""
        root, path = self.make_child(between=True)
        state = child.load(path)
        root_state = ss.load(root)
        first_decision = json.loads(Path(root_state["tasks"][0]["decision"]["evidence"]["path"]).read_text())
        ctx = task_context.prepare_task_context(self.batch, "T-02", predecessor_decision=first_decision)
        prompts = path.parent / "prompts"
        prompts.mkdir(mode=0o700)
        generated = prompts / "0002.md"
        generated.write_text(task_context.prepare_prompt(ctx, manifest_directory=self.manifest.parent))
        generated.chmod(0o600)
        effective = deepcopy(ctx.batch)
        effective["tasks"][0]["prompt_file"] = str(generated)
        decision = execution_verifier.verify_task(effective, "T-02", manifest_directory=self.manifest.parent,
            required_mcp=ctx.required_mcp, evidence_root=path.parent, executable=str(self.fake),
            capabilities={"test-model": {"medium"}}, timeout_seconds=10, verification_timeout=5)
        self.assertTrue(decision["can_proceed"], decision["stop_reasons"])
        archive = path.parent / "decision-0002.json"
        self.write_fixture(archive, decision)
        files = ss.sync_evidence_tree(Path(decision["execution_evidence"]["directory"]).parent, path.parent)
        state["tasks"][1] = dict(task_id="T-02", status="VERIFIED", generated_prompt=ss.ref(generated),
            decision=dict(implementation_verified=True, can_proceed=True, stop_reasons=[],
                          evidence=ss.ref(archive), evidence_files=files, final_head=decision["final_git"]["head"]),
            inheritance=None)
        state.update(last_verified_head=decision["final_git"]["head"], last_git=ss.git_record(decision["final_git"]),
                     current_task_id="T-02", revision=4)
        child.validate(state)
        self.write_fixture(path, state)
        # The next claim and binding are synthetic records, never issued by production code.
        claim_id, binding_id, child_id = (str(uuid.uuid4()) for _ in range(3))
        parent_ref = ss.ref(path)
        c = dict(schema_version=1, claim_id=claim_id, parent_execution_id=state["execution_id"],
            parent_checkpoint_revision=state["revision"], parent_checkpoint_sha256=parent_ref["sha256"],
            batch_id=state["batch_id"], authorized_resume_task_id="T-03",
            expected_recovery_head=state["last_verified_head"], approved_manifest_digest=state["manifest"]["sha256"],
            repository=state["repository"], created_at=ss.now())
        c["authorization_sha256"] = claims.authorization_digest(claims.authorization_from_claim(c))
        claims.validate_claim(c)
        cp = path.parent / "resume-claim.json"
        self.write_fixture(cp, c)
        b = dict(schema_version=1, binding_id=binding_id, parent_execution_id=c["parent_execution_id"],
            parent_checkpoint_revision=c["parent_checkpoint_revision"], parent_checkpoint_sha256=c["parent_checkpoint_sha256"],
            resume_claim_id=claim_id, resume_claim_sha256=ss.ref(cp)["sha256"],
            authorization_sha256=c["authorization_sha256"], child_execution_id=child_id,
            batch_id=c["batch_id"], authorized_resume_task_id="T-03", expected_recovery_head=c["expected_recovery_head"],
            approved_manifest_digest=c["approved_manifest_digest"], repository=c["repository"], created_at=ss.now())
        binding.validate_binding(b)
        bp = path.parent / "child-binding.json"
        self.write_fixture(bp, b)
        grand = deepcopy(state)
        grand.update(execution_id=child_id, resume_head=state["last_verified_head"], revision=1)
        grand["lineage"] = dict(parent_execution_id=state["execution_id"], parent_checkpoint=parent_ref,
            parent_revision=state["revision"], resume_claim=ss.ref(cp), resume_claim_id=claim_id,
            child_binding=ss.ref(bp), child_binding_id=binding_id, authorized_resume_task_id="T-03",
            authorization_sha256=c["authorization_sha256"])
        grand["tasks"][1]["status"] = "INHERITED"
        grand["tasks"][1]["inheritance"] = dict(source_execution_id=state["execution_id"],
            source_checkpoint=parent_ref, source_task_id="T-02",
            verified_decision=state["tasks"][1]["decision"]["evidence"],
            verified_final_head=state["last_verified_head"])
        child.validate(grand)
        directory = path.parent / "children" / child_id
        directory.mkdir(mode=0o700, parents=True)
        directory.parent.chmod(0o700)
        grand_path = directory / "checkpoint.json"
        self.write_fixture(grand_path, grand)
        return root, path, grand_path

    def test_empty_prefix(self):
        root, path = self.make_child()
        result = self.good(path)
        self.assertEqual(result["root_execution_id"], ss.load(root)["execution_id"])
        self.assertEqual(result["verified_completed_prefix"], [])
        self.assertEqual(len(result["ancestry"]), 2)

    def test_nonempty_prefix_historical_head(self):
        root, path = self.make_child(between=True)
        result = self.good(path)
        self.assertEqual(result["verified_completed_prefix"], ["T-01"])
        self.assertEqual(result["inherited_task_sources"][0]["source_execution_id"], ss.load(root)["execution_id"])
        # A later unrelated commit must not invalidate historical HEAD continuity.
        (self.root / "later").write_text("later")
        self.git("add", "later")
        self.git("commit", "-q", "-m", "fixture later")
        self.assertEqual(self.good(path)["last_verified_head"], result["last_verified_head"])

    def test_multigeneration_distinct_sources(self):
        root, middle, path = self.synthetic_grandchild()
        result = self.good(path)
        self.assertEqual([a["checkpoint"] for a in result["ancestry"]], list(map(str, (root, middle, path))))
        self.assertEqual(result["verified_completed_prefix"], ["T-01", "T-02"])
        current = child.load(path)["execution_id"]
        sources = [r["source_execution_id"] for r in result["inherited_task_sources"] if r["execution_id"] == current]
        self.assertEqual(sources, [ss.load(root)["execution_id"], child.load(middle)["execution_id"]])
        self.assertEqual(result["last_verified_head"], child.load(middle)["last_verified_head"])

    def test_parent_identity_revision_and_digest(self):
        root, path = self.make_child(between=True)
        for field, value in (("parent_execution_id", str(uuid.uuid4())), ("parent_revision", 999),
                             ("parent_checkpoint", dict(ss.ref(root), sha256="a" * 64))):
            state = child.load(path)
            state["lineage"][field] = value
            with self.changed(path, ss.encode(state)):
                self.blocked(path, "LINEAGE_MISMATCH")
        with self.changed(root, root.read_bytes() + b" "):
            self.blocked(path, "LINEAGE_MISMATCH")

    def test_claim_binding_and_authorization_tampering(self):
        root, path = self.make_child()
        for file in ("resume-claim.json", "child-binding.json"):
            control = root.parent / file
            with self.changed(control, control.read_bytes() + b" "):
                self.blocked(path, "LINEAGE_MISMATCH")
        state = child.load(path)
        state["lineage"]["authorization_sha256"] = "a" * 64
        with self.changed(path, ss.encode(state)):
            self.blocked(path, "LINEAGE_MISMATCH")

    def test_wrong_reserved_child_identity(self):
        root, path = self.make_child()
        file = root.parent / "child-binding.json"
        value = json.loads(file.read_text())
        value["child_execution_id"] = str(uuid.uuid4())
        with self.changed(file, ss.encode(value)):
            # Update the reference to exercise the identity comparison.
            state = child.load(path)
            state["lineage"]["child_binding"] = ss.ref(file)
            with self.changed(path, ss.encode(state)):
                self.blocked(path, "LINEAGE_MISMATCH")

    def test_original_manifest_prompts_and_archive(self):
        root, path = self.make_child()
        for file in (self.manifest, self.base / "prompt1.md", root.parent / "approved-manifest.json",
                     root.parent / "approved-prompts" / "0001.md"):
            with self.changed(file, file.read_bytes() + b" "):
                self.blocked(path)

    def test_historical_evidence_missing_or_changed(self):
        root, path = self.make_child(between=True)
        task = ss.load(root)["tasks"][0]
        file = Path(task["decision"]["evidence_files"][0]["path"])
        with self.changed(file, file.read_bytes() + b" "):
            self.blocked(path)
        backup = file.with_name(file.name + ".fixture-backup")
        file.rename(backup)
        try:
            self.blocked(path)
        finally:
            backup.rename(file)

    def test_inherited_source_and_decision_must_match(self):
        _, path = self.make_child(between=True)
        state = child.load(path)
        state["tasks"][0]["inheritance"]["source_execution_id"] = str(uuid.uuid4())
        with self.changed(path, ss.encode(state)):
            self.blocked(path, "EVIDENCE_MISMATCH")
        state = child.load(path)
        wrong = dict(state["tasks"][0]["decision"]["evidence"], sha256="b" * 64)
        state["tasks"][0]["decision"]["evidence"] = wrong
        state["tasks"][0]["inheritance"]["verified_decision"] = wrong
        with self.changed(path, ss.encode(state)):
            self.blocked(path, "EVIDENCE_MISMATCH")

    def test_head_and_order_mismatch(self):
        _, path = self.make_child(between=True)
        state = child.load(path)
        state["resume_head"] = "a" * 40
        with self.changed(path, ss.encode(state)):
            self.blocked(path)
        state = child.load(path)
        state["tasks"][1]["status"] = "INHERITED"
        state["tasks"][1]["inheritance"] = deepcopy(state["tasks"][0]["inheritance"])
        with self.changed(path, ss.encode(state)):
            self.blocked(path)

    def test_newly_executed_head_continuity(self):
        _, middle, path = self.synthetic_grandchild()
        state = child.load(middle)
        ref = Path(state["tasks"][1]["decision"]["evidence"]["path"])
        decision = json.loads(ref.read_text())
        decision["pre_git"]["state"]["head"] = "a" * 40
        with self.changed(ref, ss.encode(decision)):
            # The grandchild also binds the middle checkpoint. Verify the middle
            # directly to exercise historical Git continuity.
            state["tasks"][1]["decision"]["evidence"] = ss.ref(ref)
            with self.changed(middle, ss.encode(state)):
                self.blocked(middle)

    def test_cycle_and_repeated_identity(self):
        root, path = self.make_child()
        state = child.load(path)
        state["lineage"]["parent_checkpoint"]["path"] = str(path)
        with self.changed(path, ss.encode(state)):
            self.blocked(path, "CYCLE")
        state = ss.load(root)
        state["execution_id"] = child.load(path)["execution_id"]
        with self.changed(root, ss.encode(state)):
            self.blocked(path, "REPEATED_IDENTITY")

    def test_traversal_limit(self):
        _, path = self.make_child()
        with patch.object(lineage, "MAX_GENERATIONS", 1):
            self.blocked(path, "LIMIT_EXCEEDED")

    def test_noncanonical_symlink_and_staging(self):
        root, path = self.make_child()
        alias = self.base / "alias"
        alias.symlink_to(path.parent, target_is_directory=True)
        self.blocked(alias / "checkpoint.json")
        self.blocked(path.parent / ".." / path.parent.name / "checkpoint.json")
        children = path.parent.parent
        children.chmod(0o777)
        try:
            self.blocked(path)
        finally:
            children.chmod(0o700)
        for name in (".resume-claim-partial", ".child-binding-partial", ".child-update-pending",
                     ".child-checkpoint-partial", ".child-evidence-partial"):
            file = root.parent / name
            file.write_text("partial")
            try:
                self.blocked(path, "UNRESOLVED_STAGING")
            finally:
                file.unlink()

    def test_lock_ownership_and_no_nested_acquisition(self):
        _, path = self.make_child()
        result = self.verify(path, lock=object())
        self.assertEqual(result["classification"], "LOCK_UNAVAILABLE")
        with ss.repository_lock(self.root / ".git") as lock:
            with patch.object(ss, "repository_lock", side_effect=AssertionError("nested lock")):
                result = self.verify(path, lock=lock)
            self.assertEqual(result["status"], "VERIFIED", result)
            self.blocked(path, "LOCK_UNAVAILABLE")
        self.assertEqual(self.verify(path, lock=lock)["classification"], "LOCK_UNAVAILABLE")

    def test_read_only_and_v1_separation(self):
        root, path = self.make_child(between=True)
        before = {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}
        index = (self.root / ".git/index").read_bytes()
        trace = self.trace()
        parent, current = ss.load(root), child.load(path)
        head = self.git("rev-parse", "HEAD").strip()
        with (
            patch("runner.run_task", side_effect=AssertionError("execution")),
            patch("sequence_runner.run_batch", side_effect=AssertionError("batch execution")),
            patch("execution_verifier.verify_task", side_effect=AssertionError("execution")),
            patch("execution_verifier._command", side_effect=AssertionError("verification command")),
            patch("resume_claim.claim_resume", side_effect=AssertionError("claim")),
            patch("resume_claim._publish_exclusive", side_effect=AssertionError("publication")),
            patch("child_binding.bind_child", side_effect=AssertionError("binding")),
            patch("child_state_store.initialize_child", side_effect=AssertionError("initialization")),
        ):
            history = self.good(path)
            result = self.assess(path)
        self.assertEqual(result["classification"], "ELIGIBLE", result["blocking_reasons"])
        self.assertEqual(result["original_execution_id"], current["execution_id"])
        self.assertEqual(result["verified_completed_prefix"], ["T-01"])
        self.assertEqual(result["verified_completed_prefix"], history["verified_completed_prefix"])
        self.assertEqual(current["tasks"][0]["status"], "INHERITED")
        self.assertEqual(parent["tasks"][0]["status"], "VERIFIED")
        self.assertEqual(result["candidate_resume_task_id"], "T-02")
        self.assertEqual(result["candidate_resume_task_id"], current["task_order"][1])
        self.assertEqual(current["tasks"][1]["status"], "NOT_STARTED")
        self.assertEqual(result["expected_recovery_head"], parent["last_verified_head"])
        self.assertEqual(result["expected_recovery_head"], current["resume_head"])
        self.assertEqual(result["expected_recovery_head"], head)
        self.assertEqual(index, (self.root / ".git/index").read_bytes())
        self.assertEqual(trace, self.trace())
        self.assertEqual(before, {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()})
        for file, raw in before.items():
            self.assertEqual(file.read_bytes(), raw)
        self.assertFalse((path.parent / "resume-claim.json").exists())
        self.assertFalse((path.parent / "child-binding.json").exists())
        self.blocked(root, "INVALID_STATE")

    def test_unrelated_source_and_reference_traversal(self):
        _, _, path = self.synthetic_grandchild()
        state = child.load(path)
        state["tasks"][0]["inheritance"]["source_checkpoint"]["path"] = str(path)
        with self.changed(path, ss.encode(state)):
            self.blocked(path, "EVIDENCE_MISMATCH")
        state = child.load(path)
        state["lineage"]["parent_checkpoint"]["path"] = str(path.parent / ".." / "checkpoint.json")
        with self.changed(path, ss.encode(state)):
            self.blocked(path)


if __name__ == "__main__":
    unittest.main()
