"""Read-only parent and provenance resolution on disposable repositories."""
import unittest
from unittest.mock import patch

import child_state_store as child
import lineage_verifier as lineage
import state_store as ss
import test_lineage_verifier as fixtures


class ChildResolutionTests(unittest.TestCase):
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

    def test_v1_and_v2_resolution_and_inputs(self):
        root, path = self.make_child(between=True)
        before = {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}
        with ss.repository_lock(self.root / ".git") as lock:
            for checkpoint, version in ((root, 1), (path, 2)):
                parent = child.resolve_parent(checkpoint, lock=lock)
                self.assertEqual(parent["state"]["schema_version"], version)
                inputs = child.resolve_approved_inputs(checkpoint, original_manifest=self.manifest, lock=lock)
                self.assertEqual(inputs["original_manifest"], ss.ref(self.manifest))
                self.assertEqual(inputs["manifest"], ss.load(root)["manifest"])
                self.assertEqual(inputs["task_order"], [t["task_id"] for t in self.batch["tasks"]])
                self.assertEqual(child.check_child_generation(checkpoint, original_manifest=self.manifest, lock=lock), version + 1)
        for p, raw in before.items():
            self.assertEqual(p.read_bytes(), raw)

    def test_invalid_revision_alias_and_lock(self):
        _, path = self.make_child()
        state = child.load(path)
        alias = self.base / "alias"
        alias.symlink_to(path.parent, target_is_directory=True)
        with ss.repository_lock(self.root / ".git") as lock:
            with self.assertRaises(ValueError):
                child.resolve_parent(alias / "checkpoint.json", lock=lock)
            with self.changed(path, ss.encode(dict(state, revision=99))):
                with self.assertRaises(ValueError):
                    child.resolve_parent(path, lock=lock)
        with self.assertRaises(ValueError):
            child.resolve_parent(path, lock=lock)

    def test_inputs_reject_modified_or_missing_originals(self):
        _, path = self.make_child()
        with ss.repository_lock(self.root / ".git") as lock:
            for original in (self.manifest, self.base / "prompt1.md"):
                with self.changed(original, original.read_bytes() + b" "):
                    with self.assertRaises(ValueError):
                        child.resolve_approved_inputs(path, original_manifest=self.manifest, lock=lock)
            with self.assertRaises(ValueError):
                child.resolve_approved_inputs(path, original_manifest=self.base / "missing", lock=lock)

    def test_empty_and_verified_prefix(self):
        root, _ = self.make_child()
        with ss.repository_lock(self.root / ".git") as lock:
            self.assertEqual(child.resolve_inherited_prefix(root, original_manifest=self.manifest, lock=lock), [])
        root, path = self.make_child(between=True)
        with ss.repository_lock(self.root / ".git") as lock:
            direct = child.resolve_inherited_prefix(root, original_manifest=self.manifest, lock=lock)
            self.assertEqual(direct[0]["inheritance"]["source_checkpoint"], ss.ref(root))
            prefix = child.resolve_inherited_prefix(path, original_manifest=self.manifest, lock=lock)
            self.assertEqual([t["task_id"] for t in prefix], ["T-01"])
            self.assertEqual(prefix[0]["inheritance"]["source_checkpoint"], ss.ref(root))

    def test_mixed_sources_and_tampering(self):
        root, middle, path = self.synthetic_grandchild()
        with ss.repository_lock(self.root / ".git") as lock:
            mixed = child.resolve_inherited_prefix(middle, original_manifest=self.manifest, lock=lock)
            self.assertEqual([t["inheritance"]["source_checkpoint"] for t in mixed], [ss.ref(root), ss.ref(middle)])
            prefix = child.resolve_inherited_prefix(path, original_manifest=self.manifest, lock=lock)
            self.assertEqual([t["inheritance"]["source_checkpoint"] for t in prefix], [ss.ref(root), ss.ref(middle)])
            self.assertEqual([t["status"] for t in prefix], ["INHERITED", "INHERITED"])
            state = child.load(path)
            state["tasks"][0]["inheritance"]["source_execution_id"] = state["execution_id"]
            with self.changed(path, ss.encode(state)):
                with self.assertRaises(ValueError):
                    child.resolve_inherited_prefix(path, original_manifest=self.manifest, lock=lock)

    def test_generation_limit_includes_prospective_child(self):
        _, path = self.make_child()
        with ss.repository_lock(self.root / ".git") as lock:
            with patch.object(lineage, "MAX_GENERATIONS", 3):
                self.assertEqual(child.check_child_generation(path, original_manifest=self.manifest, lock=lock), 3)
            with patch.object(lineage, "MAX_GENERATIONS", 2):
                with self.assertRaises(ValueError):
                    child.check_child_generation(path, original_manifest=self.manifest, lock=lock)
        self.assertFalse((path.parent / "children").exists())


if __name__ == "__main__":
    unittest.main()
