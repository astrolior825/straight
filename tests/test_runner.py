import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from runner import build_argv, run_task


FAKE = r'''
import json, os, pathlib, subprocess, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
mode = json.loads(prompt)["mode"]
out = pathlib.Path(args[args.index("-o") + 1])
print(json.dumps({"type": "test.prompt", "prompt": prompt, "argv": args}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12}}), flush=True)
print("fake stderr", file=sys.stderr, flush=True)
if mode == "timeout":
    subprocess.Popen([sys.executable, "-c",
        "import pathlib,time; time.sleep(2); pathlib.Path(" + repr(str(pathlib.Path.cwd() / "child-marker")) + ").touch()"])
    time.sleep(30)
if mode == "missing":
    sys.exit(0)
if mode == "malformed":
    out.write_text("{")
    sys.exit(0)
data = {"task_id": "wrong" if mode == "mismatch" else "T-01",
        "status": "COMPLETE", "summary": "Done", "changed_files": [],
        "verification_results": [], "git": {"branch": None, "head": None},
        "blockers": ["blocked"] if mode == "contradiction" else [],
        "pm_review_required": False}
out.write_text(json.dumps(data))
if mode == "nonzero":
    sys.exit(7)
'''


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.fake = self.root / "fake-codex"
        self.fake.write_text("#!" + sys.executable + "\n" + FAKE)
        self.fake.chmod(0o700)
        self.prompt = self.root / "prompt.json"
        self.batch = {
            "batch_id": "B", "project_directory": str(self.project),
            "model": "test-model", "reasoning_effort": "medium",
            "tasks": [{"task_id": "T-01", "prompt_file": "prompt.json"}],
            "expected_branch": "main", "initial_head": "a" * 40,
            "allowed_scope": ["src"], "verification_commands": [["test"]],
            "sequential_authorized": True,
        }
        self.caps = {"test-model": {"medium"}}

    def run_mode(self, mode="ok", **kwargs):
        self.prompt.write_text(json.dumps({"mode": mode}))
        options = dict(manifest_directory=self.root, executable=str(self.fake),
                       capabilities=self.caps, timeout_seconds=5)
        options.update(kwargs)
        return run_task(self.batch, "T-01", **options)

    def test_argv_and_evidence(self):
        evidence = self.run_mode()
        args = evidence["argv"]
        self.assertEqual(args[1:3], ["exec", "--json"])
        self.assertEqual(args[args.index("-m") + 1], "test-model")
        self.assertEqual(args[args.index("-c") + 1], 'model_reasoning_effort="medium"')
        self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(args[-1], "-")
        events = [json.loads(line) for line in Path(evidence["events_file"]).read_text().splitlines()]
        self.assertEqual(events[0]["prompt"], self.prompt.read_text())
        self.assertEqual(Path(evidence["stderr_file"]).read_text().strip(), "fake stderr")
        self.assertEqual(evidence["usage"], [{"input_tokens": 12}])
        self.assertTrue(evidence["result_valid"])
        self.assertTrue(evidence["process_succeeded"])
        self.assertFalse(evidence["implementation_verified"])
        stored = json.loads((Path(evidence["evidence_directory"]) / "evidence.json").read_text())
        self.assertEqual(stored, evidence)
        self.assertEqual(os.stat(Path(evidence["evidence_directory"]) / "evidence.json").st_mode & 0o777, 0o600)

    def test_invalid_results_preserve_evidence(self):
        for mode in ("missing", "malformed", "mismatch", "contradiction"):
            with self.subTest(mode=mode):
                evidence = self.run_mode(mode)
                self.assertFalse(evidence["result_valid"])
                self.assertTrue(evidence["result_error"])
                self.assertTrue(Path(evidence["events_file"]).is_file())
                self.assertTrue(Path(evidence["stderr_file"]).is_file())

    def test_nonzero_is_not_process_success(self):
        evidence = self.run_mode("nonzero")
        self.assertEqual(evidence["exit_code"], 7)
        self.assertFalse(evidence["process_succeeded"])
        self.assertTrue(evidence["result_valid"])

    def test_timeout_kills_process_group(self):
        evidence = self.run_mode("timeout", timeout_seconds=0.5)
        self.assertEqual(evidence["execution_error"], "Execution timed out")
        self.assertFalse(evidence["process_succeeded"])
        time.sleep(2.1)
        self.assertFalse((self.project / "child-marker").exists())

    def test_missing_executable(self):
        evidence = self.run_mode(executable=str(self.root / "missing"))
        self.assertFalse(evidence["process_succeeded"])
        self.assertIn("launch failed", evidence["execution_error"])
        self.assertTrue(Path(evidence["stderr_file"]).exists())

    def test_invalid_configuration(self):
        for options in ({"sandbox": "danger-full-access"}, {"timeout_seconds": 0},
                        {"timeout_seconds": float("inf")}, {"capabilities": {}},
                        {"evidence_root": self.project / "unignored"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.run_mode(**options)
        self.batch["reasoning_effort"] = "unsupported"
        with self.assertRaises(ValueError):
            self.run_mode()

    def test_missing_task_and_prompt(self):
        with self.assertRaises(ValueError):
            run_task(self.batch, "missing", manifest_directory=self.root, capabilities=self.caps)
        with self.assertRaises(FileNotFoundError):
            run_task(self.batch, "T-01", manifest_directory=self.root, capabilities=self.caps)


if __name__ == "__main__":
    unittest.main()
