from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import recovery_verifier as rv
import resume_claim as rc
import state_store as ss
import test_recovery_verifier as fixtures


class ResumeClaimTests(unittest.TestCase):
    setUp = fixtures.RecoveryTests.setUp
    git = fixtures.RecoveryTests.git
    prompt = fixtures.RecoveryTests.prompt
    save = fixtures.RecoveryTests.save
    run_sequence = fixtures.RecoveryTests.run_sequence
    trace = fixtures.RecoveryTests.trace
    initial = fixtures.RecoveryTests.initial
    between = fixtures.RecoveryTests.between
    assess = fixtures.RecoveryTests.assess
    auth = fixtures.RecoveryTests.auth

    def prepare(self, between=False):
        path = self.between() if between else self.initial()
        result = self.assess(path)
        self.assertEqual(result["classification"], "ELIGIBLE", result["blocking_reasons"])
        return path, self.auth(result)

    def claim(self, path, auth):
        return rc.claim_resume(auth, path, original_manifest=self.manifest)

    def test_read_only_interfaces_do_not_consume(self):
        path, auth = self.prepare()
        for _ in range(2):
            self.assertEqual(self.assess(path)["classification"], "ELIGIBLE")
            rv.validate_resume_authorization(auth, path, original_manifest=self.manifest)
        self.assertFalse((path.parent / "resume-claim.json").exists())

    def test_claim_bound_and_parent_evidence_unchanged(self):
        path, auth = self.prepare(between=True)
        before = {str(p): p.read_bytes() for p in path.parent.rglob("*") if p.is_file()}
        with self.claim(path, auth) as claimed:
            ss.require_repository_lock(claimed.lock, self.root / ".git")
            self.assertEqual(claimed.assessment["candidate_resume_task_id"], "T-02")
            self.assertEqual(rc.authorization_from_claim(claimed.claim), auth)
            self.assertEqual(rc.validate_claim(claimed.claim), claimed.claim)
            saved = path.parent / "resume-claim.json"
            self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(saved.read_text()), claimed.claim)
        with self.assertRaises(ss.StateError):
            ss.require_repository_lock(claimed.lock, self.root / ".git")
        for name, content in before.items():
            self.assertEqual(Path(name).read_bytes(), content)
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_no_nested_lock_and_held_through_context(self):
        path, auth = self.prepare()
        real = ss.repository_lock
        active = []
        @contextmanager
        def tracked(common):
            self.assertFalse(active, "nested repository lock")
            with real(common) as owner:
                active.append(owner)
                try:
                    yield owner
                finally:
                    active.pop()
        with patch("state_store.repository_lock", tracked):
            with self.claim(path, auth) as claimed:
                self.assertEqual(active, [claimed.lock])
                with self.assertRaises(ss.StateError):
                    with real(self.root / ".git"):
                        pass

    def test_invalid_lock_and_wrong_repository(self):
        path, _ = self.prepare()
        result = rv._assess_recovery(path, original_manifest=self.manifest, lock=object())
        self.assertEqual(result["classification"], "ACTIVE_EXECUTION")
        other = self.base / "other-git"
        other.mkdir()
        with ss.repository_lock(other) as lock:
            result = rv._assess_recovery(path, original_manifest=self.manifest, lock=lock)
            self.assertEqual(result["classification"], "ACTIVE_EXECUTION")

    def test_duplicate_and_different_authorization(self):
        path, auth = self.prepare()
        with self.claim(path, auth):
            pass
        with self.assertRaises(rc.ClaimError):
            with self.claim(path, auth):
                self.fail("duplicate claim")
        # Simulate a different, structurally valid checkpoint revision for the same parent.
        original = path.read_bytes()
        state = json.loads(original)
        state.update(status="STOPPED", stop_phase="preflight", stop_reasons=["fixture"], revision=2)
        path.write_text(json.dumps(state))
        try:
            result = self.assess(path)
            self.assertEqual(result["classification"], "ELIGIBLE", result["blocking_reasons"])
            other = self.auth(result)
            self.assertNotEqual(other, auth)
            with self.assertRaises(rc.ClaimError):
                with self.claim(path, other):
                    self.fail("second authorization")
        finally:
            path.write_bytes(original)

    def test_stale_authorization_and_failed_eligibility_create_nothing(self):
        path, auth = self.prepare()
        for bad in (dict(auth, resume_authorized=False),
                    dict(auth, original_checkpoint_sha256="a" * 64),
                    dict(auth, authorized_resume_task_id="wrong")):
            with self.assertRaises(ValueError):
                with self.claim(path, bad):
                    pass
        (self.root / "dirty").write_text("dirty")
        with self.assertRaises(ValueError):
            with self.claim(path, auth):
                pass
        self.assertFalse((path.parent / "resume-claim.json").exists())

    def test_repository_change_before_lock(self):
        path, auth = self.prepare()
        real = ss.repository_lock
        count = 0
        @contextmanager
        def changed(common):
            nonlocal count
            count += 1
            if count == 2:
                (self.root / "dirty").write_text("changed")
            with real(common) as lock:
                yield lock
        with patch("state_store.repository_lock", changed):
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    pass
        self.assertFalse((path.parent / "resume-claim.json").exists())

    def test_changes_before_claim_are_revalidated(self):
        path, auth = self.prepare(between=True)
        real = rc._check_existing
        original = path.read_bytes()
        evidence = next(path.parent.glob("decision-*.json"))
        original_evidence = evidence.read_bytes()
        manifest = self.manifest.read_bytes()
        for target in (path, self.manifest, evidence):
            def changed(directory, parent_id):
                result = real(directory, parent_id)
                target.write_bytes(target.read_bytes() + b" ")
                return result
            try:
                with patch("resume_claim._check_existing", changed):
                    with self.assertRaises(ValueError):
                        with self.claim(path, auth):
                            pass
                self.assertFalse((path.parent / "resume-claim.json").exists())
            finally:
                path.write_bytes(original)
                self.manifest.write_bytes(manifest)
                evidence.write_bytes(original_evidence)

    def test_symlink_and_hardlink_aliases_rejected(self):
        path, auth = self.prepare()
        alias = self.base / "alias"
        alias.symlink_to(path.parent, target_is_directory=True)
        for candidate in (alias / path.name, path.parent / ".." / path.parent.name / path.name):
            with self.assertRaises(ValueError):
                with self.claim(candidate, auth):
                    pass
        hard = self.base / "hard"
        os.link(path, hard)
        with self.assertRaises(rc.ClaimError):
            with self.claim(path, auth):
                pass
        hard.unlink()
        self.assertFalse((path.parent / "resume-claim.json").exists())

    def test_alternate_child_root_cannot_change_namespace(self):
        path, auth = self.prepare()
        with self.assertRaises(TypeError):
            rc.claim_resume(auth, path, original_manifest=self.manifest, state_root=self.base / "other")
        with self.claim(path, auth):
            pass
        self.assertTrue((path.parent / "resume-claim.json").is_file())

    def test_corrupt_or_symlink_claim_blocks(self):
        path, auth = self.prepare()
        claim = path.parent / "resume-claim.json"
        claim.write_text("{}")
        claim.chmod(0o600)
        with self.assertRaises(rc.ClaimError):
            with self.claim(path, auth):
                pass
        claim.unlink()
        claim.symlink_to(self.manifest)
        with self.assertRaises(rc.ClaimError):
            with self.claim(path, auth):
                pass

    def test_write_failure_leaves_blocking_stage(self):
        path, auth = self.prepare()
        with patch("resume_claim.os.link", side_effect=OSError("disk failure")):
            with self.assertRaises(rc.ClaimError):
                with self.claim(path, auth):
                    pass
        self.assertTrue(list(path.parent.glob(".resume-claim-*")))
        with self.assertRaises(rc.ClaimError):
            with self.claim(path, auth):
                pass

    def test_sync_failure_preserves_published_claim(self):
        path, auth = self.prepare()
        with patch("resume_claim._sync_directory", side_effect=OSError("sync failed")):
            with self.assertRaises(rc.ClaimError):
                with self.claim(path, auth):
                    pass
        self.assertTrue((path.parent / "resume-claim.json").exists())
        with self.assertRaises(rc.ClaimError):
            with self.claim(path, auth):
                pass

    def test_concurrent_process_and_persistence_after_exit(self):
        path, auth = self.prepare()
        lock_code = (
            "import sys; import state_store as ss; "
            "ctx=ss.parent_record_lock(sys.argv[1]); ctx.__enter__(); "
            "print('locked',flush=True); sys.stdin.readline(); ctx.__exit__(None,None,None)"
        )
        holder = subprocess.Popen([sys.executable, "-c", lock_code, str(path.parent)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    pass
            self.assertFalse((path.parent / "resume-claim.json").exists())
            holder.communicate("\n", timeout=10)
            self.assertEqual(holder.returncode, 0)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait()
        code = (
            "import json,sys,os; import resume_claim as rc; "
            "ctx=rc.claim_resume(json.loads(sys.argv[1]),sys.argv[2],original_manifest=sys.argv[3]); "
            "ctx.__enter__(); print('claimed',flush=True); sys.stdin.readline(); os._exit(0)"
        )
        proc = subprocess.Popen([sys.executable, "-c", code, json.dumps(auth), str(path), str(self.manifest)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            line = proc.stdout.readline().strip()
            if line != "claimed":
                self.fail(f"Child failed: {proc.stderr.read()}")
            with self.assertRaises(ValueError):
                with self.claim(path, auth):
                    pass
            proc.communicate("\n", timeout=10)
            self.assertEqual(proc.returncode, 0)
            with self.assertRaises(rc.ClaimError):
                with self.claim(path, auth):
                    pass
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_strict_claim_validation(self):
        path, auth = self.prepare()
        with self.claim(path, auth) as claimed:
            claim = copy.deepcopy(claimed.claim)
        for edit in (lambda c: c.update(schema_version=True),
                     lambda c: c.update(authorization_sha256="a" * 64),
                     lambda c: c.update(parent_checkpoint_revision=True),
                     lambda c: c.update(extra="x"),
                     lambda c: c.update(created_at="2026-01-01")):
            bad = copy.deepcopy(claim)
            edit(bad)
            with self.assertRaises(rc.ClaimError):
                rc.validate_claim(bad)


if __name__ == "__main__":
    unittest.main()
