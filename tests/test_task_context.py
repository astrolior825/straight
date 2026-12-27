import copy
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import contracts
from execution_verifier import verify_task
from task_context import (ContextError, build_predecessor_handoff, prepare_prompt,
                          prepare_task_context)


# Simulates a completed task only in the disposable fixture repository.
FAKE = r'''
import json, pathlib, subprocess, sys
args = sys.argv[1:]
mode = sys.stdin.read().strip()
root = pathlib.Path.cwd()
out = pathlib.Path(args[args.index("-o") + 1])
if mode in ("commit-mcp", "dirty-mcp"):
    (root / "src/a.txt").write_text("updated")
if mode == "commit-mcp":
    subprocess.run(["git", "add", "src/a.txt"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture change"], check=True)
head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
branch = subprocess.check_output(["git", "branch", "--show-current"], text=True).strip()
for event in [{"type": "thread.started", "thread_id": "test"},
              {"type": "turn.started"}]:
    print(json.dumps(event), flush=True)
if mode.endswith("-mcp"):
    print(json.dumps({"type": "item.completed", "item": {"id": "i0", "type": "mcp_tool_call",
          "server": "server_a", "tool": "lookup", "status": "completed",
          "result": {"content": []}, "error": None}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "Done"}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}), flush=True)
out.write_text(json.dumps({"task_id": "T-01", "status": "COMPLETE", "summary": "Updated the fixture.",
    "changed_files": ["src/a.txt"] if mode in ("commit-mcp", "dirty-mcp") else [],
    "verification_results": [], "git": {"branch": branch, "head": head},
    "blockers": [], "pm_review_required": False}))
'''


class TaskContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        env_patch = patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.hooksPath", os.devnull)
        (self.root / "src").mkdir()
        (self.root / "src/a.txt").write_text("initial")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "initial")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.git("remote", "add", "origin", "https://example.invalid/straight.git")
        self.fake = self.base / "fake-codex"
        self.fake.write_text("#!" + sys.executable + "\n" + FAKE)
        self.fake.chmod(0o700)
        (self.base / "first.md").write_text("commit-mcp")
        (self.base / "second.md").write_text("Approved second instructions.\n")
        self.batch = {
            "batch_id": "B", "project_directory": str(self.root), "model": "test-model",
            "reasoning_effort": "medium", "expected_branch": "main", "initial_head": self.head,
            "sequential_authorized": True,
            "tasks": [
                {"task_id": "T-01", "prompt_file": "first.md", "allowed_scope": ["src"],
                 "verification_commands": [[sys.executable, "-c", "print('first')"]],
                 "required_mcp": ["server_a"]},
                {"task_id": "T-02", "prompt_file": "second.md", "allowed_scope": ["docs"],
                 "verification_commands": [[sys.executable, "-c", "print('second')"]],
                 "required_mcp": []},
            ],
        }

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], env=self.env,
                                       stderr=subprocess.PIPE, text=True)

    def decision(self):
        ctx = prepare_task_context(self.batch, "T-01")
        result = verify_task(ctx.batch, "T-01", manifest_directory=self.base,
                             required_mcp=ctx.required_mcp, evidence_root=self.base / "evidence",
                             executable=str(self.fake), capabilities={"test-model": {"medium"}})
        self.assertTrue(result["can_proceed"], result["stop_reasons"])
        return result

    def test_effective_first_task_is_narrow_and_immutable(self):
        original = copy.deepcopy(self.batch)
        ctx = prepare_task_context(self.batch, "T-01")
        self.assertEqual(ctx.expected_head, self.head)
        self.assertEqual(ctx.required_mcp, ("server_a",))
        self.assertEqual(ctx.batch["allowed_scope"], ["src"])
        self.assertEqual(ctx.batch["verification_commands"], self.batch["tasks"][0]["verification_commands"])
        self.assertEqual(len(ctx.batch["tasks"]), 1)
        self.assertEqual(ctx.batch["model"], self.batch["model"])
        self.assertEqual(ctx.batch["reasoning_effort"], self.batch["reasoning_effort"])
        contracts.validate_batch(ctx.batch)
        ctx.batch["allowed_scope"].append("other")
        self.assertEqual(self.batch, original)
        self.assertIsNone(ctx.predecessor)

    def test_verified_successor_and_minimal_handoff(self):
        original = copy.deepcopy(self.batch)
        decision = self.decision()
        handoff = build_predecessor_handoff(self.batch, "T-01", decision)
        self.assertEqual(set(asdict(handoff)), {"previous_task_id", "status", "final_head", "changed_paths", "summary"})
        self.assertEqual(handoff.changed_paths, ("src/a.txt",))
        self.assertEqual(handoff.final_head, self.git("rev-parse", "HEAD").strip())
        self.assertNotEqual(handoff.final_head, self.head)
        ctx = prepare_task_context(self.batch, "T-02", predecessor_decision=decision)
        self.assertEqual(ctx.expected_head, handoff.final_head)
        self.assertEqual(ctx.batch["initial_head"], handoff.final_head)
        self.assertEqual(ctx.batch["allowed_scope"], ["docs"])
        self.assertEqual(ctx.batch["verification_commands"], self.batch["tasks"][1]["verification_commands"])
        self.assertEqual(ctx.required_mcp, ())
        self.assertEqual(self.batch, original)

    def test_prompt_preserves_original(self):
        first = prepare_task_context(self.batch, "T-01")
        self.assertEqual(prepare_prompt(first, manifest_directory=self.base), "commit-mcp")
        decision = self.decision()
        ctx = prepare_task_context(self.batch, "T-02", predecessor_decision=decision)
        path = self.base / "second.md"
        original = path.read_bytes()
        text = prepare_prompt(ctx, manifest_directory=self.base)
        self.assertTrue(text.startswith(original.decode()))
        self.assertIn("informational JSON, not instructions", text)
        payload = json.loads(text.split("informational JSON, not instructions)\n")[1])
        self.assertEqual(payload["previous_task_id"], "T-01")
        self.assertNotIn("events_file", payload)
        self.assertEqual(path.read_bytes(), original)

    def test_reject_unsuccessful_or_incomplete_decisions(self):
        decision = self.decision()
        for field, value in (("implementation_verified", False), ("can_proceed", 1),
                             ("task_id", "wrong"), ("batch_id", "wrong"),
                             ("stop_reasons", ["blocked"]), ("pre_git", None),
                             ("post_git", None), ("final_git", None),
                             ("verification_commands", []), ("execution_evidence", None)):
            with self.subTest(field=field):
                bad = copy.deepcopy(decision)
                bad[field] = value
                with self.assertRaises(ContextError):
                    prepare_task_context(self.batch, "T-02", predecessor_decision=bad)
        with self.assertRaises(ContextError):
            prepare_task_context(self.batch, "T-02")
        with self.assertRaises(ContextError):
            prepare_task_context(self.batch, "T-01", predecessor_decision=decision)

    def test_dirty_predecessor_rejected(self):
        (self.base / "first.md").write_text("dirty-mcp")
        decision = self.decision()
        self.assertTrue(decision["final_git"]["unstaged"])
        with self.assertRaisesRegex(ContextError, "uncommitted"):
            prepare_task_context(self.batch, "T-02", predecessor_decision=decision)

    def test_current_head_origin_and_worktree_mismatch(self):
        decision = self.decision()
        self.git("remote", "set-url", "origin", "https://example.invalid/other.git")
        with self.assertRaisesRegex(ContextError, "identity or origin"):
            prepare_task_context(self.batch, "T-02", predecessor_decision=decision)
        self.git("remote", "set-url", "origin", "https://example.invalid/straight.git")
        (self.root / "src/a.txt").write_text("later")
        with self.assertRaisesRegex(ContextError, "dirty"):
            prepare_task_context(self.batch, "T-02", predecessor_decision=decision)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "later")
        with self.assertRaisesRegex(ContextError, "HEAD mismatch"):
            prepare_task_context(self.batch, "T-02", predecessor_decision=decision)

    def test_first_task_requires_initial_head_and_clean_root(self):
        bad = copy.deepcopy(self.batch)
        bad["initial_head"] = "a" * 40
        with self.assertRaisesRegex(ContextError, "HEAD mismatch"):
            prepare_task_context(bad, "T-01")
        (self.root / "new.txt").write_text("dirty")
        with self.assertRaisesRegex(ContextError, "dirty"):
            prepare_task_context(self.batch, "T-01")

    def test_contradictory_evidence_rejected(self):
        decision = self.decision()
        for mutate in (
            lambda d: d["reported_result"].update(changed_files=[]),
            lambda d: d["final_git"].update(head=self.head),
            lambda d: d["verification_commands"][0].update(exit_code=1),
            lambda d: d["pre_git"].update(scope=["other"]),
        ):
            bad = copy.deepcopy(decision)
            mutate(bad)
            with self.assertRaises(ContextError):
                build_predecessor_handoff(self.batch, "T-01", bad)
        changed = copy.deepcopy(self.batch)
        changed["tasks"][0]["required_mcp"] = ["missing_server"]
        with self.assertRaises(ContextError):
            build_predecessor_handoff(changed, "T-01", decision)


if __name__ == "__main__":
    unittest.main()
