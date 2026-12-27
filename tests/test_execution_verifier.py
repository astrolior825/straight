import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from execution_verifier import verify_task


FAKE = r'''
import json, pathlib, subprocess, sys
args = sys.argv[1:]
mode = sys.stdin.read().strip()
out = pathlib.Path(args[args.index("-o") + 1])
root = pathlib.Path.cwd()
head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
branch = subprocess.check_output(["git", "branch", "--show-current"], text=True).strip()
def emit(event):
    print(json.dumps(event), flush=True)
emit({"type": "thread.started", "thread_id": "test-thread"})
emit({"type": "turn.started"})
if mode in ("success", "unrelated", "required", "mcp_success", "unauthorized",
            "git_mismatch", "pm_review", "nonzero", "mutating_check"):
    (root / "src/file.txt").write_text("implemented")
if mode == "unauthorized":
    (root / "outside.txt").write_text("unauthorized")
if mode in ("required", "unrelated"):
    print('WARN codex_mcp::rmcp_client: MCP server startup failed server_name="nextm_relate" error=handshaking with MCP server failed: connection closed: initialize response', file=sys.stderr)
    print('WARN codex_mcp::rmcp_client: failed to initialize MCP client during shutdown: MCP startup failed: handshaking with MCP server failed: connection closed: initialize response', file=sys.stderr)
if mode == "ambiguous":
    print("WARN MCP server initialization failed", file=sys.stderr)
if mode in ("auth", "usage", "network", "approval", "integration"):
    messages = {"auth": "Authentication failed", "usage": "Usage limit reached",
                "network": "Network error", "approval": "Approval required",
                "integration": "MCP server connection failed"}
    print("WARN " + messages[mode], file=sys.stderr)
if mode == "mcp_success":
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "mcp_tool_call",
          "server": "required_server", "tool": "lookup", "status": "completed", "result": {"content": []}, "error": None}})
if mode == "failed_tool":
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "command_execution",
          "command": "test", "status": "failed", "exit_code": 1}})
if mode == "failed_mcp":
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "mcp_tool_call",
          "server": "required_server", "tool": "lookup", "status": "failed",
          "error": {"message": "tool failed"}, "result": None}})
if mode == "mcp_error_result":
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "mcp_tool_call",
          "server": "required_server", "tool": "lookup", "status": "completed",
          "error": None, "result": {"content": [], "isError": True}}})
if mode == "bad_jsonl":
    print("{broken", flush=True)
if mode == "failed_terminal":
    emit({"type": "turn.failed", "error": {"message": "unexpected failure"}})
elif mode != "incomplete":
    emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Done"}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
if mode != "missing":
    data = {"task_id": "wrong" if mode == "mismatch" else "T-01",
            "status": "PM_REVIEW" if mode == "pm_review" else "COMPLETE",
            "summary": "Done", "changed_files": (["./src/file.txt"] if (root / "src/file.txt").read_text() != "initial" else []) +
                 (["outside.txt"] if mode == "unauthorized" else []),
            "verification_results": [], "git": {"branch": branch, "head": "a" * 40 if mode == "git_mismatch" else head},
            "blockers": [], "pm_review_required": mode == "pm_review"}
    out.write_text("{" if mode == "malformed" else json.dumps(data))
if mode == "nonzero":
    sys.exit(9)
'''


class ExecutionVerifierTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.patch = patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.hooksPath", os.devnull)
        (self.root / "src").mkdir()
        (self.root / "src/file.txt").write_text("initial")
        (self.root / "outside.txt").write_text("initial")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "initial")
        head = self.git("rev-parse", "HEAD").strip()
        self.fake = self.base / "fake-codex"
        self.fake.write_text("#!" + sys.executable + "\n" + FAKE)
        self.fake.chmod(0o700)
        self.prompt = self.base / "prompt.md"
        self.batch = {"batch_id": "B", "project_directory": str(self.root),
                      "model": "test-model", "reasoning_effort": "medium",
                      "tasks": [{"task_id": "T-01", "prompt_file": "prompt.md"}],
                      "expected_branch": "main", "initial_head": head,
                      "allowed_scope": ["src"], "verification_commands": [[sys.executable, "-c", "print('ok')"]],
                      "sequential_authorized": True}

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], env=self.env,
                                       stderr=subprocess.PIPE, text=True)

    def verify(self, mode="success", **kwargs):
        self.prompt.write_text(mode)
        opts = {"manifest_directory": self.base, "evidence_root": self.base / "evidence",
                "executable": str(self.fake), "capabilities": {"test-model": {"medium"}},
                "verification_timeout": 5}
        opts.update(kwargs)
        return verify_task(self.batch, "T-01", **opts)

    def assertStopped(self, decision):
        self.assertFalse(decision["can_proceed"], decision)
        self.assertFalse(decision["implementation_verified"])
        self.assertTrue(decision["stop_reasons"])

    def test_success_and_command_evidence(self):
        d = self.verify()
        self.assertTrue(d["can_proceed"], d["stop_reasons"])
        self.assertTrue(d["implementation_verified"])
        self.assertTrue(d["pre_git"]["ok"])
        self.assertTrue(d["post_git"]["ok"])
        self.assertEqual(d["verification_commands"][0]["exit_code"], 0)
        self.assertEqual(Path(d["verification_commands"][0]["stdout_file"]).read_text().strip(), "ok")
        self.assertTrue(Path(d["execution_evidence"]["metadata_file"]).is_file())
        json.dumps(d)

    def test_precheck_stops_before_cli(self):
        (self.root / "outside.txt").write_text("dirty")
        with patch("execution_verifier.runner.run_task") as run:
            d = self.verify()
        run.assert_not_called()
        self.assertStopped(d)
        self.assertIsNone(d["execution_evidence"])

    def test_nonzero_with_complete(self):
        d = self.verify("nonzero")
        self.assertStopped(d)
        self.assertEqual(d["reported_result"]["status"], "COMPLETE")
        self.assertEqual(d["verification_commands"], [])

    def test_invalid_results_and_events(self):
        for mode in ("missing", "malformed", "mismatch", "bad_jsonl", "incomplete", "failed_terminal", "failed_tool"):
            with self.subTest(mode=mode):
                # Each run starts clean; the fixture modes do not change the repository.
                d = self.verify(mode)
                self.assertStopped(d)
                self.assertTrue(Path(d["execution_evidence"]["metadata_file"]).is_file())
                self.assertEqual(d["verification_commands"], [])

    def test_required_mcp_startup_failure(self):
        d = self.verify("required", required_mcp=["nextm_relate"])
        self.assertStopped(d)
        self.assertIn("required_mcp", [f["kind"] for f in d["integration_failures"]])

    def test_unrelated_mcp_warning(self):
        d = self.verify("unrelated")
        self.assertTrue(d["can_proceed"], d["stop_reasons"])
        self.assertEqual([w["kind"] for w in d["integration_warnings"]],
                         ["unrelated_mcp_startup", "unrelated_mcp_shutdown"])

    def test_required_mcp_needs_positive_evidence(self):
        self.assertStopped(self.verify("plain", required_mcp=["required_server"]))
        for mode in ("failed_mcp", "mcp_error_result"):
            d = self.verify(mode, required_mcp=["required_server"])
            self.assertStopped(d)
            self.assertIn("required_mcp", [f["kind"] for f in d["integration_failures"]])
        d = self.verify("mcp_success", required_mcp=["required_server"])
        self.assertTrue(d["can_proceed"], d["stop_reasons"])

    def test_ambiguous_and_service_failures(self):
        for mode, kind in (("ambiguous", "ambiguous_integration"), ("auth", "authentication"),
                           ("usage", "usage_limit"), ("network", "network"),
                           ("approval", "approval"), ("integration", "ambiguous_integration")):
            with self.subTest(mode=mode):
                d = self.verify(mode)
                self.assertStopped(d)
                self.assertIn(kind, [f["kind"] for f in d["execution_failures"]])

    def test_unauthorized_and_report_mismatch(self):
        for mode in ("unauthorized", "git_mismatch", "pm_review"):
            with self.subTest(mode=mode):
                d = self.verify(mode)
                self.assertStopped(d)
                self.git("restore", ".")
                # outside.txt is tracked; src/file.txt is tracked too.

    def test_reported_files_must_match(self):
        from execution_verifier import _reported_git_matches
        from git_verifier import verify_pre, verify_post
        pre = verify_pre(self.root, expected_branch="main", expected_head=self.batch["initial_head"], allowed_scope=["src"])
        (self.root / "src/file.txt").write_text("changed")
        post = verify_post(pre)
        result = {"git": {"branch": "main", "head": self.batch["initial_head"]}, "changed_files": []}
        self.assertTrue(_reported_git_matches(result, post))

    def test_command_failure_timeout_and_order(self):
        for command in ([sys.executable, "-c", "raise SystemExit(4)"],
                        [sys.executable, "-c", "import time; time.sleep(10)"]):
            with self.subTest(command=command):
                self.batch["verification_commands"] = [command, [sys.executable, "-c", "raise SystemExit(99)"]]
                d = self.verify("plain", verification_timeout=0.2)
                self.assertStopped(d)
                self.assertEqual(len(d["verification_commands"]), 1)
                self.assertNotEqual(d["verification_commands"][0]["exit_code"], 0)

    def test_verification_command_cannot_modify_existing_dirty_file(self):
        self.batch["verification_commands"] = [[sys.executable, "-c",
            "from pathlib import Path; Path('src/file.txt').write_text('changed by test')"]]
        d = self.verify("mutating_check")
        self.assertStopped(d)
        self.assertIn("Verification command changed repository state or content", d["stop_reasons"])

    def test_verification_command_cannot_add_in_scope_file(self):
        self.batch["verification_commands"] = [[sys.executable, "-c",
            "from pathlib import Path; Path('src/new.txt').write_text('new')"]]
        d = self.verify("plain")
        self.assertStopped(d)
        self.assertTrue(d["final_git"]["untracked"])

    def test_exception_fails_closed(self):
        with patch("execution_verifier.runner.run_task", side_effect=RuntimeError("unexpected")):
            d = self.verify()
        self.assertStopped(d)
        self.assertIsNotNone(d["post_git"])
        self.assertTrue(Path(d["execution_evidence"]["directory"]).is_dir())
        with patch("execution_verifier.git_verifier.worktree_fingerprint", side_effect=RuntimeError("fingerprint failed")):
            d = self.verify("plain")
        self.assertStopped(d)


if __name__ == "__main__":
    unittest.main()
