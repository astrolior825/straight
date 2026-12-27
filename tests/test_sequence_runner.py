import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import sequence_runner
import state_store


# This executable only operates on the disposable fixture repository.
FAKE = r'''
import json, os, pathlib, subprocess, sys, time
argv = sys.argv[1:]
prompt = sys.stdin.read()
spec = json.loads(prompt.splitlines()[0])
root = pathlib.Path.cwd()
task, mode, scope = spec["task_id"], spec["mode"], spec["scope"]
def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()
head = git("rev-parse", "HEAD")
with open(os.environ["FAKE_TRACE"], "a") as f:
    f.write(json.dumps({"task": task, "pid": os.getpid(), "head": head,
                        "prompt": prompt, "argv": argv}) + "\n")
if os.environ.get("MUTATE_AT") == task:
    p = pathlib.Path(os.environ["MUTATE_PATH"])
    p.write_bytes(p.read_bytes() + b"\n")
if mode == "timeout":
    time.sleep(30)
if mode in ("usage", "approval", "mcp_fail"):
    msg = {"usage": "Usage limit reached", "approval": "Approval required",
           "mcp_fail": 'MCP server startup failed server_name="server' + task[-1] + '" error=connection closed'}[mode]
    print("WARN " + msg, file=sys.stderr, flush=True)
changed = []
if mode in ("ok", "dirty", "unauthorized"):
    name = ("src3" if mode == "unauthorized" else scope) + "/a.txt"
    (root / name).write_text("updated " + task)
    changed.append(name)
    if mode != "dirty":
        git("add", name)
        git("commit", "-q", "-m", "fixture " + task)
head = git("rev-parse", "HEAD")
def emit(event):
    print(json.dumps(event), flush=True)
emit({"type": "thread.started", "thread_id": "fixture-" + task})
emit({"type": "turn.started"})
if mode != "mcp_fail":
    emit({"type": "item.completed", "item": {"id": "m", "type": "mcp_tool_call",
          "server": "server" + task[-1], "tool": "lookup", "status": "completed",
          "result": {"content": []}, "error": None}})
emit({"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "Done"}})
emit({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
out = pathlib.Path(argv[argv.index("-o") + 1])
out.write_text(json.dumps({"task_id": task, "status": "COMPLETE", "summary": "Updated " + task,
    "changed_files": changed, "verification_results": [],
    "git": {"branch": git("branch", "--show-current"), "head": head},
    "blockers": [], "pm_review_required": False}))
if mode == "nonzero":
    sys.exit(9)
'''


class SequenceRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        env_patch = patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                            "FAKE_TRACE": str(self.base / "trace"),
                                            "VERIFY_TRACE": str(self.base / "checks")})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.hooksPath", os.devnull)
        for n in range(1, 4):
            (self.root / f"src{n}").mkdir()
            (self.root / f"src{n}/a.txt").write_text("initial")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "initial")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.git("remote", "add", "origin", "https://example.invalid/straight.git")
        self.fake = self.base / "fake-codex"
        self.fake.write_text("#!" + sys.executable + "\n" + FAKE)
        self.fake.chmod(0o700)
        self.manifest = self.base / "batch.json"
        self.batch = {"batch_id": "B", "project_directory": str(self.root),
                      "model": "test-model", "reasoning_effort": "medium",
                      "expected_branch": "main", "initial_head": self.head,
                      "sequential_authorized": True, "tasks": []}
        for n in range(1, 4):
            task_id = f"T-0{n}"
            code = ("import os,pathlib; "
                    f"assert pathlib.Path('src{n}/a.txt').read_text() == 'updated {task_id}'; "
                    f"open(os.environ['VERIFY_TRACE'],'a').write('{task_id}\\n')")
            self.batch["tasks"].append({
                "task_id": task_id, "prompt_file": f"prompt{n}.md", "allowed_scope": [f"src{n}"],
                "verification_commands": [[sys.executable, "-c", code]], "required_mcp": [f"server{n}"],
            })
            self.prompt(n)
        self.save()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], env=self.env,
                                       stderr=subprocess.PIPE, text=True)

    def prompt(self, n, mode="ok"):
        (self.base / f"prompt{n}.md").write_text(json.dumps({
            "task_id": f"T-0{n}", "scope": f"src{n}", "mode": mode}) + "\nApproved instructions.\n")

    def save(self):
        self.manifest.write_text(json.dumps(self.batch, indent=2) + "\n")

    def run_sequence(self, **kwargs):
        options = {"evidence_root": self.base / "evidence", "executable": str(self.fake),
                   "capabilities": {"test-model": {"medium"}}, "timeout_seconds": 10,
                   "verification_timeout": 5}
        options.update(kwargs)
        return sequence_runner.run_batch(self.manifest, **options)

    def trace(self):
        path = self.base / "trace"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assertStopped(self, result, remaining):
        self.assertNotEqual(result["status"], "COMPLETE", result["stop_reasons"])
        self.assertTrue(result["stop_reasons"])
        self.assertEqual(result["tasks_not_started"], remaining)

    def test_three_tasks_real_gate_and_runner(self):
        manifest = self.manifest.read_bytes()
        prompts = [(self.base / f"prompt{n}.md").read_bytes() for n in range(1, 4)]
        original_batch = copy.deepcopy(self.batch)
        result = self.run_sequence()
        self.assertEqual(result["status"], "COMPLETE", result["stop_reasons"])
        self.assertEqual(result["verified_completed_tasks"], ["T-01", "T-02", "T-03"])
        self.assertEqual(result["tasks_not_started"], [])
        trace = self.trace()
        self.assertEqual([x["task"] for x in trace], ["T-01", "T-02", "T-03"])
        self.assertEqual(len({x["pid"] for x in trace}), 3)
        self.assertEqual(trace[0]["head"], self.head)
        for i in range(1, 3):
            prior = result["task_decisions"][i - 1]["final_git"]["head"]
            self.assertEqual(trace[i]["head"], prior)
            data = json.loads(trace[i]["prompt"].split("informational JSON, not instructions)\n")[1])
            self.assertEqual(set(data), {"previous_task_id", "status", "final_head", "changed_paths", "summary"})
            self.assertEqual(data["previous_task_id"], f"T-0{i}")
            self.assertEqual(data["final_head"], prior)
            self.assertEqual(data["changed_paths"], [f"src{i}/a.txt"])
        for i, decision in enumerate(result["task_decisions"]):
            self.assertEqual(decision["pre_git"]["scope"], [f"src{i + 1}"])
            self.assertEqual(decision["verification_commands"][0]["argv"], self.batch["tasks"][i]["verification_commands"][0])
            self.assertTrue(decision["implementation_verified"])
            self.assertEqual(trace[i]["argv"][trace[i]["argv"].index("-m") + 1], "test-model")
        self.assertEqual((self.base / "checks").read_text().splitlines(), ["T-01", "T-02", "T-03"])
        self.assertEqual(result["last_verified_head"], self.git("rev-parse", "HEAD").strip())
        self.assertEqual(self.manifest.read_bytes(), manifest)
        self.assertEqual([(self.base / f"prompt{n}.md").read_bytes() for n in range(1, 4)], prompts)
        self.assertEqual(self.batch, original_batch)
        self.assertEqual(result["input_digests"]["manifest_sha256"], hashlib.sha256(manifest).hexdigest())
        self.assertEqual([p["sha256"] for p in result["input_digests"]["prompts"]],
                         [hashlib.sha256(p).hexdigest() for p in prompts])
        directory = Path(result["execution_directory"])
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertTrue((directory / "batch-result.json").is_file())
        self.assertTrue((directory / "approved-inputs.json").is_file())
        self.assertEqual(len(list((directory / "prompts").glob("*.md"))), 3)
        for ref in result["evidence_references"]:
            self.assertTrue(Path(ref["execution"]["metadata_file"]).is_file())

    def test_invalid_later_input_prevents_initial_launch(self):
        (self.base / "prompt3.md").unlink()
        result = self.run_sequence()
        self.assertStopped(result, ["T-01", "T-02", "T-03"])
        self.assertEqual(result["status"], "STOPPED_BEFORE_EXECUTION")
        self.assertEqual(self.trace(), [])

    def test_later_scope_symlink_prevents_initial_launch(self):
        (self.root / "escape").symlink_to(self.base, target_is_directory=True)
        self.git("add", "escape")
        self.git("commit", "-q", "-m", "fixture symlink")
        self.batch["initial_head"] = self.git("rev-parse", "HEAD").strip()
        self.batch["tasks"][2]["allowed_scope"] = ["escape/file"]
        self.save()
        result = self.run_sequence()
        self.assertStopped(result, ["T-01", "T-02", "T-03"])
        self.assertEqual(self.trace(), [])

    def test_legacy_and_invalid_model_rejected(self):
        legacy = copy.deepcopy(self.batch)
        legacy["allowed_scope"] = ["src1"]
        legacy["verification_commands"] = [["true"]]
        self.manifest.write_text(json.dumps(legacy))
        self.assertEqual(self.run_sequence()["status"], "STOPPED_BEFORE_EXECUTION")
        self.save()
        result = self.run_sequence(capabilities={"test-model": {"low"}})
        self.assertStopped(result, ["T-01", "T-02", "T-03"])
        self.assertEqual(self.trace(), [])

    def test_ambiguous_prompt_reference_rejected(self):
        self.batch["tasks"][2]["prompt_file"] = "prompt1.md"
        self.save()
        result = self.run_sequence()
        self.assertStopped(result, ["T-01", "T-02", "T-03"])
        self.assertEqual(self.trace(), [])

    def test_changed_prompt_stops_next_task(self):
        with patch.dict(os.environ, {"MUTATE_AT": "T-01", "MUTATE_PATH": str(self.base / "prompt3.md")}):
            result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertEqual(result["verified_completed_tasks"], ["T-01"])
        self.assertEqual([x["task"] for x in self.trace()], ["T-01"])
        self.assertIn("Approved prompt changed", " ".join(result["stop_reasons"]))

    def test_changed_manifest_stops_next_task(self):
        with patch.dict(os.environ, {"MUTATE_AT": "T-01", "MUTATE_PATH": str(self.manifest)}):
            result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertIn("Approved manifest changed", " ".join(result["stop_reasons"]))

    def test_first_and_middle_failure_no_retry(self):
        self.prompt(1, "nonzero")
        first = self.run_sequence()
        self.assertStopped(first, ["T-02", "T-03"])
        self.assertEqual([x["task"] for x in self.trace()], ["T-01"])
        self.prompt(1)
        self.prompt(2, "nonzero")
        second = self.run_sequence()
        self.assertStopped(second, ["T-03"])
        self.assertEqual(second["verified_completed_tasks"], ["T-01"])
        self.assertEqual([x["task"] for x in self.trace()], ["T-01", "T-01", "T-02"])

    def test_complete_with_failed_independent_command(self):
        self.batch["tasks"][1]["verification_commands"] = [[sys.executable, "-c", "raise SystemExit(4)"]]
        self.save()
        result = self.run_sequence()
        self.assertStopped(result, ["T-03"])
        self.assertEqual(result["verified_completed_tasks"], ["T-01"])
        self.assertEqual(result["task_decisions"][1]["reported_result"]["status"], "COMPLETE")
        self.assertEqual(result["task_decisions"][1]["verification_commands"][0]["exit_code"], 4)

    def test_required_mcp_usage_approval_and_timeout(self):
        for mode in ("mcp_fail", "usage", "approval", "timeout"):
            with self.subTest(mode=mode):
                self.prompt(1, mode)
                result = self.run_sequence(timeout_seconds=0.4 if mode == "timeout" else 10)
                self.assertStopped(result, ["T-02", "T-03"])
                self.assertEqual(result["verified_completed_tasks"], [])
                self.assertEqual(result["stopped_task_id"], "T-01")
        self.assertEqual([x["task"] for x in self.trace()], ["T-01"] * 4)

    def test_dirty_transition_preserves_verified_task(self):
        self.prompt(1, "dirty")
        result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertEqual(result["stop_phase"], "transition")
        self.assertEqual(result["verified_completed_tasks"], ["T-01"])
        self.assertTrue(self.git("status", "--porcelain").strip())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)

    def test_repository_identity_and_head_mismatch(self):
        real = sequence_runner.execution_verifier.verify_task
        def change_origin(*args, **kwargs):
            decision = real(*args, **kwargs)
            self.git("remote", "set-url", "origin", "https://example.invalid/other.git")
            return decision
        with patch("sequence_runner.execution_verifier.verify_task", side_effect=change_origin):
            result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertEqual(result["verified_completed_tasks"], ["T-01"])
        self.assertIn("identity or origin", " ".join(result["stop_reasons"]))
        self.git("remote", "set-url", "origin", "https://example.invalid/straight.git")
        self.batch["initial_head"] = "a" * 40
        self.save()
        result = self.run_sequence()
        self.assertStopped(result, ["T-01", "T-02", "T-03"])

    def test_head_changed_between_tasks(self):
        real = sequence_runner.execution_verifier.verify_task
        def change_head(*args, **kwargs):
            decision = real(*args, **kwargs)
            self.git("commit", "-q", "--allow-empty", "-m", "fixture external change")
            return decision
        with patch("sequence_runner.execution_verifier.verify_task", side_effect=change_head):
            result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertEqual(result["verified_completed_tasks"], ["T-01"])
        self.assertIn("HEAD mismatch", " ".join(result["stop_reasons"]))

    def test_unauthorized_scope_stops_without_repair(self):
        self.prompt(1, "unauthorized")
        result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(len(self.trace()), 1)

    def test_interrupt_and_unexpected_exception(self):
        with patch("execution_verifier.runner.run_task", side_effect=KeyboardInterrupt):
            result = self.run_sequence()
        self.assertEqual(result["status"], "INTERRUPTED")
        self.assertEqual(result["tasks_not_started"], ["T-02", "T-03"])
        with patch("sequence_runner.execution_verifier.verify_task", side_effect=RuntimeError("unexpected")):
            result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertEqual(result["status"], "STOPPED")
        self.assertTrue(Path(result["execution_directory"], "batch-result.json").is_file())

    def test_checkpoint_order_and_durable_evidence(self):
        real_save = state_store.Store.save
        real_verify = sequence_runner.execution_verifier.verify_task
        revisions = []
        def save(store, candidate):
            saved = real_save(store, candidate)
            revisions.append(copy.deepcopy(saved))
            return saved
        def verify(*args, **kwargs):
            checkpoint = state_store.load(next((self.base / "evidence").glob("straight-batch-*/checkpoint.json")))
            task_id = args[1]
            task = next(t for t in checkpoint["tasks"] if t["task_id"] == task_id)
            self.assertEqual(task["status"], "RUNNING")
            self.assertIsNone(task["decision"])
            self.assertTrue(Path(task["generated_prompt"]["path"]).is_file())
            return real_verify(*args, **kwargs)
        with patch.object(state_store.Store, "save", save), patch(
                "sequence_runner.execution_verifier.verify_task", side_effect=verify):
            result = self.run_sequence()
        self.assertEqual(result["status"], "COMPLETE", result["stop_reasons"])
        path = Path(result["execution_directory"]) / "checkpoint.json"
        state = state_store.load(path)
        self.assertEqual(state_store.inspect(path)["classification"], "COMPLETED")
        self.assertEqual([s["revision"] for s in revisions], list(range(1, len(revisions) + 1)))
        self.assertTrue(any(t["status"] == "RUNNING" and t["decision"] is not None
                            for s in revisions for t in s["tasks"]))
        for task in state["tasks"]:
            self.assertEqual(task["status"], "VERIFIED")
            decision = json.loads(Path(task["decision"]["evidence"]["path"]).read_text())
            self.assertTrue(Path(decision["execution_evidence"]["metadata_file"]).is_file())
            self.assertTrue(all(Path(c["stdout_file"]).is_file() for c in decision["verification_commands"]))
        self.assertTrue(Path(state["manifest"]["path"]).is_file())
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_checkpoint_failure_prevents_successor(self):
        real_save = state_store.Store.save
        def fail(store, candidate):
            if candidate["tasks"][0]["status"] == "VERIFIED":
                raise OSError("disk full")
            return real_save(store, candidate)
        with patch.object(state_store.Store, "save", fail):
            result = self.run_sequence()
        self.assertStopped(result, ["T-02", "T-03"])
        self.assertEqual(result["stop_phase"], "checkpoint")
        self.assertEqual([x["task"] for x in self.trace()], ["T-01"])
        directory = Path(result["execution_directory"])
        checkpoint = state_store.load(directory / "checkpoint.json")
        self.assertEqual(checkpoint["tasks"][0]["status"], "RUNNING")
        self.assertIsNotNone(checkpoint["tasks"][0]["decision"])
        self.assertEqual(state_store.inspect(directory / "checkpoint.json")["classification"], "UNKNOWN_TASK_OUTCOME")
        self.assertTrue((directory / "decision-0001.json").is_file())

    def test_initial_checkpoint_failure_never_launches(self):
        with patch.object(state_store.Store, "save", side_effect=OSError("disk full")):
            result = self.run_sequence()
        self.assertStopped(result, ["T-01", "T-02", "T-03"])
        self.assertEqual(self.trace(), [])

    def test_dirty_transition_and_interrupt_checkpoint(self):
        self.prompt(1, "dirty")
        result = self.run_sequence()
        state = state_store.load(Path(result["execution_directory"]) / "checkpoint.json")
        self.assertEqual(state["status"], "STOPPED")
        self.assertEqual(state["stop_phase"], "transition")
        self.assertEqual(state["tasks"][0]["status"], "VERIFIED")
        self.assertIsNotNone(state["tasks"][0]["decision"])
        self.assertEqual(state["tasks"][1]["status"], "NOT_STARTED")

    def test_interrupt_and_unknown_checkpoint(self):
        for exc, expected in ((KeyboardInterrupt, "INTERRUPTED"), (RuntimeError, "UNKNOWN")):
            with self.subTest(exc=exc):
                with patch("sequence_runner.execution_verifier.verify_task", side_effect=exc):
                    result = self.run_sequence()
                state = state_store.load(Path(result["execution_directory"]) / "checkpoint.json")
                self.assertEqual(state["tasks"][0]["status"], expected)
                self.assertEqual(state["tasks"][1]["status"], "NOT_STARTED")
                self.assertEqual(state_store.inspect(Path(result["execution_directory"]) / "checkpoint.json")
                                 ["classification"], "INTERRUPTED" if expected == "INTERRUPTED" else "UNKNOWN_TASK_OUTCOME")

    def test_concurrent_batch_rejected_without_target_pollution(self):
        with state_store.repository_lock(self.root / ".git"):
            result = self.run_sequence(state_root=self.base / "other-state")
        self.assertStopped(result, ["T-01", "T-02", "T-03"])
        self.assertIn("repository lock", " ".join(result["stop_reasons"]))
        self.assertEqual(self.trace(), [])
        self.assertEqual(self.git("status", "--porcelain").strip(), "")


if __name__ == "__main__":
    unittest.main()
