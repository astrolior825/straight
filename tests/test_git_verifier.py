import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from git_verifier import inspect_git, verify_post, verify_pre


class GitVerifierTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        # Keep fixtures independent of user Git configuration and hooks.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.hooksPath", os.devnull)
        (self.root / "src").mkdir()
        (self.root / "src/a.txt").write_text("initial\n")
        (self.root / "outside.txt").write_text("initial\n")
        self.commit("initial")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.git("remote", "add", "origin", "https://example.invalid/straight.git")
        self.env_patch = patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args],
                                       env=self.env, stderr=subprocess.PIPE, text=True)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def pre(self, **overrides):
        options = dict(expected_branch="main", expected_head=self.head, allowed_scope=["src"])
        options.update(overrides)
        return verify_pre(self.root, **options)

    def test_clean_and_wrong_root(self):
        pre = self.pre()
        self.assertTrue(pre.ok, pre.reasons)
        self.assertTrue(verify_post(pre).ok)
        wrong = verify_pre(self.root / "src", expected_branch="main",
                           expected_head=self.head, allowed_scope=["src"])
        self.assertFalse(wrong.ok)
        self.assertIn("root", " ".join(wrong.reasons))

    def test_branch_head_dirty_and_detached(self):
        self.assertFalse(self.pre(expected_branch="other").ok)
        self.assertFalse(self.pre(expected_head="a" * 40).ok)
        (self.root / "src/a.txt").write_text("dirty")
        self.assertFalse(self.pre().ok)
        self.git("checkout", "--detach", "-q", "HEAD")
        self.assertTrue(inspect_git(self.root).detached)
        self.assertFalse(self.pre().ok)

    def test_unfinished_operations(self):
        for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "sequencer"):
            with self.subTest(name=name):
                path = self.root / ".git" / name
                if name.endswith(("merge", "apply")) or name == "sequencer":
                    path.mkdir()
                else:
                    path.write_text(self.head + "\n")
                try:
                    self.assertFalse(self.pre().ok)
                    self.assertIn(name, inspect_git(self.root).operations)
                finally:
                    if path.is_dir():
                        path.rmdir()
                    else:
                        path.unlink()

    def test_staged_unstaged_and_untracked(self):
        pre = self.pre()
        (self.root / "src/a.txt").write_text("staged")
        self.git("add", "src/a.txt")
        (self.root / "src/a.txt").write_text("unstaged")
        (self.root / "src/new\nfile.txt").write_text("new")
        post = verify_post(pre)
        self.assertTrue(post.ok, post.reasons)
        self.assertEqual(post.state.staged[0].path, "src/a.txt")
        self.assertEqual(post.state.unstaged[0].path, "src/a.txt")
        self.assertIn("src/new\nfile.txt", post.state.untracked)

    def test_unauthorized_and_prefix_collision(self):
        pre = self.pre()
        (self.root / "src_backup").mkdir()
        (self.root / "src_backup/file").write_text("bad")
        post = verify_post(pre)
        self.assertFalse(post.ok)
        self.assertIn("outside approved scope", " ".join(post.reasons))

    def test_committed_changes_and_deleted_file(self):
        pre = self.pre()
        (self.root / "src/a.txt").unlink()
        (self.root / "src/b.txt").write_text("new")
        self.commit("change")
        post = verify_post(pre)
        self.assertTrue(post.ok, post.reasons)
        self.assertEqual(len(post.commits), 1)
        self.assertIn(("D", "src/a.txt"), [(c.status, c.path) for c in post.changes])
        self.assertIn(("A", "src/b.txt"), [(c.status, c.path) for c in post.changes])

    def test_unauthorized_intermediate_commit(self):
        pre = self.pre()
        (self.root / "outside.txt").write_text("unauthorized")
        self.commit("outside")
        (self.root / "outside.txt").write_text("initial\n")
        self.commit("restore")
        self.assertEqual(self.git("diff", pre.state.head, "HEAD"), "")
        post = verify_post(pre)
        self.assertFalse(post.ok)
        self.assertEqual(len(post.commits), 2)
        self.assertIn("outside.txt", [c.path for c in post.changes])

    def test_rename_checks_both_paths(self):
        pre = self.pre()
        self.git("mv", "outside.txt", "src/moved.txt")
        post = verify_post(pre)
        self.assertFalse(post.ok)
        self.assertEqual(post.state.staged[0].old_path, "outside.txt")
        self.commit("rename")
        post = verify_post(pre)
        self.assertFalse(post.ok)
        self.assertIn(("outside.txt", "src/moved.txt"), [c.paths for c in post.changes])

    def test_unsafe_scope_and_symlinks(self):
        for scope in (["../outside.txt"], ["/tmp"], ["."], [".git/config"],
                      [".straight-runtime"], ["src/../outside.txt"], ["src//a.txt"]):
            with self.subTest(scope=scope):
                self.assertFalse(self.pre(allowed_scope=scope).ok)
        (self.root / "src/link").symlink_to(self.base, target_is_directory=True)
        self.assertFalse(self.pre(allowed_scope=["src/link/file"]).ok)
        for scope in (None, "src", [], [None]):
            with self.subTest(scope=scope):
                self.assertFalse(self.pre(allowed_scope=scope).ok)

    def test_post_rejects_symlink_even_when_committed(self):
        pre = self.pre()
        (self.root / "src/link").symlink_to(self.base, target_is_directory=True)
        self.assertFalse(verify_post(pre).ok)
        self.commit("symlink")
        self.assertFalse(verify_post(pre).ok)

    def test_history_rewrite(self):
        pre = self.pre()
        (self.root / "src/a.txt").write_text("new")
        self.commit("second")
        second = self.pre(expected_head=self.git("rev-parse", "HEAD").strip())
        self.git("reset", "--hard", self.head)
        self.assertFalse(verify_post(second).ok)

    def test_origin_branch_and_identity_change(self):
        pre = self.pre()
        self.git("remote", "set-url", "origin", "https://example.invalid/other.git")
        self.assertIn("Origin configuration changed", verify_post(pre).reasons)
        self.git("remote", "set-url", "origin", "https://example.invalid/straight.git")
        self.git("checkout", "-q", "-b", "other")
        self.assertFalse(verify_post(pre).ok)
        self.git("checkout", "-q", "main")
        moved = self.base / "old"
        self.root.rename(moved)
        shutil.copytree(moved, self.root)
        self.assertIn("Repository identity changed", verify_post(pre).reasons)

    def test_git_failure_and_invalid_pre(self):
        self.assertTrue(inspect_git(self.base / "missing").errors)
        with patch("git_verifier.subprocess.run", side_effect=FileNotFoundError("git missing")):
            self.assertTrue(inspect_git(self.root).errors)
            pre = self.pre()
        self.assertFalse(pre.ok)
        self.assertFalse(verify_post(pre).ok)

    def test_hidden_index_flags_rejected(self):
        self.git("update-index", "--assume-unchanged", "src/a.txt")
        self.assertFalse(self.pre().ok)

    def test_no_origin_is_supported_and_change_detected(self):
        self.git("remote", "remove", "origin")
        pre = self.pre()
        self.assertTrue(pre.ok, pre.reasons)
        self.git("remote", "add", "origin", "https://example.invalid/new.git")
        self.assertFalse(verify_post(pre).ok)


if __name__ == "__main__":
    unittest.main()
