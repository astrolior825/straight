import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import state_store as ss


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.store = ss.Store(self.base / "private")
        self.git = dict(root="/repo", git_dir="/repo/.git", common_dir="/repo/.git",
                        identity=[[1, 1], [1, 2], [1, 2]], branch="main", head="a" * 40,
                        origin=["fetch:https://example.invalid/r", "push:https://example.invalid/r"],
                        origin_config=["remote.origin.url\nhttps://example.invalid/r"],
                        detached=False, operations=[], staged=[], unstaged=[], untracked=[], errors=[])
        self.reference = {"path": "/inputs/file", "sha256": "b" * 64}
        self.batch = dict(batch_id="batch", model="model", reasoning_effort="medium", expected_branch="main",
                          tasks=[{"task_id": "T1"}, {"task_id": "T2"}])
        self.state = ss.new_state(self.batch, self.reference, [
            {"task_id": t, "reference": self.reference} for t in ("T1", "T2")], self.git)
        self.state = self.store.save(self.state)

    def running(self):
        candidate = ss.transition(self.state, "T1", "RUNNING")
        candidate["tasks"][0]["generated_prompt"] = self.reference
        return self.store.save(candidate)

    def test_round_trip_permissions_and_inspection(self):
        self.assertEqual(ss.load(self.store.path), self.state)
        self.assertEqual(ss.inspect(self.store.path)["classification"], "INCOMPLETE")
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.directory.stat().st_mode & 0o777, 0o700)
        running = self.running()
        self.assertEqual(running["revision"], 2)
        self.assertEqual(ss.inspect(self.store.path)["classification"], "UNKNOWN_TASK_OUTCOME")

    def test_strict_validation(self):
        for edit in (
            lambda s: s.update(schema_version=2),
            lambda s: s.update(revision=True),
            lambda s: s.update(extra="x"),
            lambda s: s.update(last_verified_head="c" * 40),
            lambda s: s.update(current_task_id="T2"),
            lambda s: s.update(status="COMPLETE"),
            lambda s: s["tasks"][1].update(status="VERIFIED"),
            lambda s: s["prompts"].reverse(),
            lambda s: s.update(stop_reasons=["unexpected"]),
        ):
            with self.subTest(edit=edit):
                candidate = copy.deepcopy(self.state)
                edit(candidate)
                with self.assertRaises(ss.StateError):
                    ss.validate(candidate)

    def test_invalid_transitions_and_stale_revision(self):
        with self.assertRaises(ss.StateError):
            ss.transition(self.state, "T1", "VERIFIED")
        running = self.running()
        with self.assertRaises(ss.StateError):
            ss.transition(running, "T1", "RUNNING")
        with self.assertRaises(ss.StateError):
            self.store.save(self.state)
        with self.assertRaises(ss.StateError):
            self.store.save(ss.transition(running, "T2", "RUNNING"))

    def test_atomic_failure_keeps_previous_checkpoint(self):
        before = self.store.path.read_bytes()
        with patch("state_store.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                self.running()
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(ss.load(self.store.path), self.state)
        self.assertEqual(list(self.store.directory.glob(".checkpoint-*")), [])

    def test_corruption_and_duplicate_keys_rejected(self):
        for data in ('{', '{"revision": 1, "revision": 2}', 'NaN'):
            self.store.path.write_text(data)
            with self.assertRaises(ss.StateError):
                ss.load(self.store.path)
            self.assertEqual(ss.inspect(self.store.path)["classification"], "INVALID")

    def test_verified_requires_independent_decision(self):
        running = self.running()
        with self.assertRaises(ss.StateError):
            self.store.save(ss.transition(running, "T1", "VERIFIED"))
        running["tasks"][0]["decision"] = dict(implementation_verified=True, can_proceed=True,
            stop_reasons=[], evidence=self.reference, evidence_files=[self.reference], final_head="c" * 40)
        checked = self.store.save(running)
        verified = ss.transition(checked, "T1", "VERIFIED")
        verified["last_verified_head"] = "c" * 40
        verified["last_git"]["head"] = "c" * 40
        verified = self.store.save(verified)
        stopped = copy.deepcopy(verified)
        stopped.update(status="STOPPED", stop_phase="transition", stop_reasons=["dirty"])
        self.store.save(stopped)
        self.assertEqual(ss.inspect(self.store.path)["classification"], "STOPPED")
        self.assertEqual(ss.load(self.store.path)["tasks"][0]["status"], "VERIFIED")

    def test_interrupted_and_unknown_are_distinct(self):
        running = self.running()
        interrupted = ss.transition(running, "T1", "INTERRUPTED")
        interrupted.update(status="INTERRUPTED", stop_phase="execution", stop_reasons=["interrupt"])
        self.store.save(interrupted)
        self.assertEqual(ss.inspect(self.store.path)["classification"], "INTERRUPTED")

    def test_private_root_and_unsafe_origin_rejected(self):
        public = self.base / "public"
        public.mkdir(mode=0o755)
        public.chmod(0o755)
        with self.assertRaises(ss.StateError):
            ss.Store(public)
        self.git["origin"] = ["fetch:https://user:secret@example.invalid/r"]
        with self.assertRaises(ss.StateError):
            ss.new_state(self.batch, self.reference, [], self.git)

    def test_lock_released_on_process_exit_without_lock_files(self):
        repo = self.base / "git-dir"
        repo.mkdir()
        code = ("import os,sys,state_store; "
                "lock=state_store.repository_lock(sys.argv[1]); lock.__enter__(); "
                "print('locked',flush=True); sys.stdin.readline(); os._exit(0)")
        proc = subprocess.Popen([sys.executable, "-c", code, str(repo)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), "locked")
            with self.assertRaises(ss.StateError):
                with ss.repository_lock(repo):
                    pass
            proc.communicate("\n", timeout=5)
            with ss.repository_lock(repo):
                pass
            self.assertEqual(list(repo.iterdir()), [])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
