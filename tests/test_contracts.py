import copy
import json
import unittest
from pathlib import Path

from contracts import (ContractError, STATUSES, must_stop, parse_json, validate_batch,
                       validate_result, validate_task_batch)


def batch():
    return {
        "batch_id": "B-01",
        "project_directory": "/tmp/example",
        "model": "explicit-model",
        "reasoning_effort": "explicit-effort",
        "tasks": [{"task_id": "T-01", "prompt_file": "prompts/T-01.md"},
                  {"task_id": "T-02", "prompt_file": "prompts/T-02.md"}],
        "expected_branch": "main",
        "initial_head": "a" * 40,
        "allowed_scope": ["src", "tests"],
        "verification_commands": [["python3", "-m", "unittest"]],
        "sequential_authorized": True,
    }


def result():
    return {
        "task_id": "T-01", "status": "COMPLETE", "summary": "Implemented task.",
        "changed_files": ["src/example.py"],
        "verification_results": [{"command": ["python3", "-m", "unittest"],
                                  "exit_code": 0, "summary": "Tests passed."}],
        "git": {"branch": "main", "head": "a" * 40},
        "blockers": [], "pm_review_required": False,
    }


class BatchTests(unittest.TestCase):
    def test_valid_batch(self):
        self.assertEqual(validate_batch(batch()), batch())

    def test_invalid_batch_fields(self):
        cases = [("project_directory", "relative"), ("initial_head", "abc"),
                 ("model", ""), ("reasoning_effort", ""), ("tasks", []),
                 ("allowed_scope", ["../outside"]), ("allowed_scope", ["/tmp"]),
                 ("verification_commands", ["python3 -m unittest"]),
                 ("verification_commands", [[]])]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                data = batch()
                data[field] = value
                with self.assertRaises(ContractError):
                    validate_batch(data)

    def test_duplicate_task_ids(self):
        data = batch()
        data["tasks"][1]["task_id"] = "T-01"
        with self.assertRaisesRegex(ContractError, "duplicate"):
            validate_batch(data)

    def test_missing_fields(self):
        for field in batch():
            data = batch()
            del data[field]
            with self.subTest(field=field), self.assertRaises(ContractError):
                validate_batch(data)
        data = batch()
        del data["tasks"][0]["prompt_file"]
        with self.assertRaises(ContractError):
            validate_batch(data)

    def test_explicit_authorization(self):
        for value in (False, None, 1, "true"):
            data = batch()
            data["sequential_authorized"] = value
            with self.subTest(value=value), self.assertRaises(ContractError):
                validate_batch(data)


class TaskBatchTests(unittest.TestCase):
    def task_batch(self):
        data = batch()
        scope = data.pop("allowed_scope")
        commands = data.pop("verification_commands")
        for task in data["tasks"]:
            task.update(allowed_scope=scope.copy(), verification_commands=copy.deepcopy(commands), required_mcp=[])
        data["tasks"][1]["allowed_scope"] = ["docs"]
        data["tasks"][1]["verification_commands"] = [["python3", "-m", "unittest", "discover"]]
        data["tasks"][1]["required_mcp"] = ["server_a"]
        return data

    def test_task_permissions_are_explicit(self):
        data = self.task_batch()
        self.assertEqual(validate_task_batch(data), data)
        self.assertEqual(validate_batch(data), data)
        self.assertNotEqual(data["tasks"][0]["allowed_scope"], data["tasks"][1]["allowed_scope"])
        self.assertEqual(data["tasks"][0]["required_mcp"], [])

    def test_missing_and_mixed_permissions_rejected(self):
        for field in ("task_id", "prompt_file", "allowed_scope", "verification_commands", "required_mcp"):
            data = self.task_batch()
            del data["tasks"][0][field]
            with self.subTest(field=field), self.assertRaises(ContractError):
                validate_batch(data)
        data = self.task_batch()
        data["allowed_scope"] = ["src"]
        with self.assertRaises(ContractError):
            validate_batch(data)

    def test_invalid_task_fields(self):
        cases = [("task_id", " T-01"), ("prompt_file", "../prompt.md"),
                 ("prompt_file", "prompts//a.md"), ("allowed_scope", []),
                 ("allowed_scope", ["src/../other"]), ("allowed_scope", [".git"]),
                 ("allowed_scope", [".straight-runtime"]), ("allowed_scope", ["."]),
                 ("verification_commands", []), ("verification_commands", ["test"]),
                 ("verification_commands", [[]]), ("required_mcp", None),
                 ("required_mcp", ["bad name"]), ("required_mcp", ["a", "a"])]
        for field, value in cases:
            data = self.task_batch()
            data["tasks"][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ContractError):
                validate_task_batch(data)
        data = self.task_batch()
        data["tasks"][1]["task_id"] = data["tasks"][0]["task_id"]
        with self.assertRaisesRegex(ContractError, "duplicate"):
            validate_task_batch(data)


class ResultTests(unittest.TestCase):
    def test_valid_result(self):
        self.assertEqual(validate_result(result(), "T-01"), result())

    def test_invalid_status_and_task_mismatch(self):
        data = result()
        data["status"] = "DONE"
        with self.assertRaisesRegex(ContractError, "status"):
            validate_result(data, "T-01")
        with self.assertRaisesRegex(ContractError, "mismatch"):
            validate_result(result(), "T-02")

    def test_malformed_result(self):
        for data in (None, [], {}, "{}", {**result(), "extra": 1},
                     {**result(), "git": {}}, {**result(), "changed_files": ["../x"]},
                     {**result(), "pm_review_required": 0}):
            with self.subTest(data=data), self.assertRaises(ContractError):
                validate_result(data, "T-01")

    def test_json_parser(self):
        for data in ('{', '{"a":1,"a":2}', '{"a":NaN}'):
            with self.subTest(data=data), self.assertRaises(ContractError):
                parse_json(data)
        self.assertEqual(parse_json(json.dumps(result())), result())

    def test_mandatory_stop_states(self):
        for status in STATUSES - {"COMPLETE"}:
            data = result()
            data["status"] = status
            with self.subTest(status=status):
                self.assertTrue(must_stop(data, "T-01", independently_verified=True))
        self.assertTrue(must_stop(None, "T-01", independently_verified=True))
        self.assertTrue(must_stop(result(), "T-01"))
        self.assertFalse(must_stop(result(), "T-01", independently_verified=True))

    def test_contradictory_complete_claims_stop(self):
        cases = []
        for field, value in (("blockers", ["blocked"]), ("pm_review_required", True)):
            cases.append({**result(), field: value})
        data = result()
        data["verification_results"][0]["exit_code"] = 1
        cases.append(data)
        for data in cases:
            with self.subTest(data=data):
                self.assertTrue(must_stop(data, "T-01", independently_verified=True))

    def test_schema_matches_contract_shape(self):
        schema = json.loads((Path(__file__).resolve().parents[1] / "schemas/result.schema.json").read_text())
        self.assertEqual(set(schema["required"]), set(result()))
        self.assertEqual(set(schema["properties"]["status"]["enum"]), STATUSES)
        def check_objects(node):
            if node.get("type") == "object":
                self.assertFalse(node["additionalProperties"])
                self.assertEqual(set(node["required"]), set(node["properties"]))
                for child in node["properties"].values():
                    check_objects(child)
            if node.get("type") == "array":
                check_objects(node["items"])
        check_objects(schema)


if __name__ == "__main__":
    unittest.main()
