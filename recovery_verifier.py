"""Read-only recovery assessment. Nothing in this module executes a task."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import re
import stat
import subprocess

import contracts
import execution_verifier
import git_verifier
import runner
import state_store as ss
import task_context

CLASSIFICATIONS = {
    "ELIGIBLE", "ALREADY_COMPLETE", "PM_REVIEW_REQUIRED", "UNKNOWN_TASK_OUTCOME",
    "INVALID_STATE", "INPUT_MISMATCH", "EVIDENCE_MISMATCH", "REPOSITORY_MISMATCH",
    "ACTIVE_EXECUTION", "UNSUPPORTED_RECOVERY",
}


class Block(ValueError):
    def __init__(self, classification, reason):
        super().__init__(reason)
        self.classification = classification


def need(condition, kind, reason):
    if not condition:
        raise Block(kind, reason)


def regular(path, *, within=None, directory=False, private=False, classification=None):
    """Reject aliases, symlinks and special files before opening any evidence."""
    path = Path(path)
    kind = classification or ("EVIDENCE_MISMATCH" if within else "INPUT_MISMATCH")
    need(path.is_absolute() and ".." not in path.parts, kind, "Expected an absolute canonical path")
    if within is not None:
        need(path.is_relative_to(within), kind, "Path escapes execution directory")
    try:
        for part in reversed((path, *path.parents)):
            info = part.lstat()
            need(not stat.S_ISLNK(info.st_mode), kind, "Symlink is not permitted")
            if within is not None and part.is_relative_to(within):
                need(info.st_uid == os.getuid() and not info.st_mode & 0o022,
                     kind, "Unsafe evidence directory ownership or permissions")
        info = path.lstat()
        need(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode),
             kind, "Unexpected file type")
        if within is not None:
            need(info.st_uid == os.getuid() and not info.st_mode & 0o022
                 and (directory or info.st_nlink == 1), kind, "Unsafe evidence ownership or permissions")
        if private:
            need(info.st_uid == os.getuid() and not stat.S_IMODE(info.st_mode) & 0o077,
                 kind, "Execution directory must be private and owned by the current user")
    except OSError as exc:
        raise Block(kind, f"Cannot inspect path: {path}") from exc
    return path


def read_json(path):
    return contracts.parse_json(path.read_text(encoding="utf-8"))


def checked_ref(reference, directory, expected=None):
    ss.validate_ref(reference)
    path = regular(reference["path"], within=directory)
    need(expected is None or path == expected, "EVIDENCE_MISMATCH", "Unexpected evidence location")
    need(ss.digest(path.read_bytes()) == reference["sha256"], "EVIDENCE_MISMATCH",
         "Evidence digest mismatch")
    return path


def require_local_git(root):
    """Reject partial clones and submodules before read-only Git inspection."""
    regular(root, directory=True, classification="REPOSITORY_MISMATCH")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    def git(*args, data=None):
        source = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
        return subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), *args],
                              **source, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, timeout=30, check=False)
    config = git("config", "--name-only", "--get-regexp",
                 r"^(extensions\.partialclone|remote\..*\.promisor)$")
    need(config.returncode in (0, 1), "REPOSITORY_MISMATCH", "Cannot inspect Git configuration")
    need(config.returncode == 1, "UNSUPPORTED_RECOVERY", "Partial clones require manual review")
    index = git("ls-files", "--stage", "-z")
    need(index.returncode == 0, "REPOSITORY_MISMATCH", "Cannot inspect Git index")
    need(not any(row.startswith(b"160000 ") for row in index.stdout.split(b"\0")),
         "UNSUPPORTED_RECOVERY", "Submodule repositories require manual review")
    paths = git("ls-files", "-z")
    need(paths.returncode == 0, "REPOSITORY_MISMATCH", "Cannot inspect tracked paths")
    attrs = git("check-attr", "-z", "--stdin", "filter", data=paths.stdout)
    need(attrs.returncode == 0, "REPOSITORY_MISMATCH", "Cannot inspect Git attributes")
    values = attrs.stdout.split(b"\0")
    need(values[-1] == b"" and (len(values) - 1) % 3 == 0, "REPOSITORY_MISMATCH",
         "Invalid Git attribute response")
    need(all(value in (b"unspecified", b"unset") for value in values[2::3]),
         "UNSUPPORTED_RECOVERY", "Git content filters require manual review")


def repo_identity(git, state):
    record = ss.git_record(git)
    repo = state["repository"]
    return all(record[k] == repo[k] for k in ("root", "git_dir", "common_dir", "identity", "origin_digest"))


def clean(git):
    return (git["detached"] is False and git["branch"] is not None
            and all(git[k] == [] for k in ("operations", "staged", "unstaged", "untracked", "errors")))


def input_ref(reference, directory, expected):
    try:
        return checked_ref(reference, directory, expected)
    except Block as exc:
        raise Block("INPUT_MISMATCH", str(exc)) from exc


def inputs(state, directory, original_manifest):
    kind = "INPUT_MISMATCH"
    archive = input_ref(state["manifest"], directory, directory / "approved-manifest.json")
    meta = read_json(regular(directory / "approved-inputs.json", within=directory))
    ss.fields(meta, "manifest_sha256 prompts manifest_reference prompt_references")
    original = regular(original_manifest)
    need(not original.is_relative_to(directory), kind, "Original manifest cannot be an execution archive")
    need(meta["manifest_reference"] == str(original), kind, "Original manifest reference mismatch")
    raw = original.read_bytes()
    need(raw == archive.read_bytes() and ss.digest(raw) == meta["manifest_sha256"]
         == state["manifest"]["sha256"], kind, "Approved manifest mismatch")
    batch = contracts.validate_task_batch(contracts.parse_json(raw.decode("utf-8")))
    need(batch["batch_id"] == state["batch_id"] and batch["model"] == state["model"]
         and batch["reasoning_effort"] == state["reasoning_effort"]
         and batch["expected_branch"] == state["expected_branch"]
         and batch["initial_head"].lower() == state["initial_head"]
         and batch["project_directory"] == state["repository"]["root"]
         and [t["task_id"] for t in batch["tasks"]] == state["task_order"],
         kind, "Manifest and checkpoint disagree")
    prompts = []
    seen = set()
    refs = meta["prompt_references"]
    need(type(refs) is list and len(refs) == len(batch["tasks"])
         and type(meta["prompts"]) is list and len(meta["prompts"]) == len(refs),
         kind, "Invalid original prompt references")
    for i, task in enumerate(batch["tasks"], 1):
        path = Path(task["prompt_file"])
        if not path.is_absolute():
            path = original.parent / path
        path = regular(path)
        need(not path.is_relative_to(directory), kind, "Original prompt cannot be an execution archive")
        need(path not in seen and str(path) == refs[i - 1], kind, "Ambiguous original prompt reference")
        seen.add(path)
        archived = input_ref(state["prompts"][i - 1]["reference"], directory,
                               directory / "approved-prompts" / f"{i:04d}.md")
        content = path.read_bytes()
        need(content == archived.read_bytes() and content.decode("utf-8").strip()
             and meta["prompts"][i - 1] == {"task_id": task["task_id"], "sha256": ss.digest(content)}
             and ss.digest(content) == state["prompts"][i - 1]["reference"]["sha256"],
             kind, "Approved prompt mismatch")
        prompts.append(content.decode("utf-8"))
    return batch, prompts


def inventory_for(record, directory, index):
    """Validate every path before passing historical data to existing helpers."""
    kind = "EVIDENCE_MISMATCH"
    archive = checked_ref(record["decision"]["evidence"], directory, directory / f"decision-{index:04d}.json")
    d = read_json(archive)
    summary = record["decision"]
    need(d["implementation_verified"] is summary["implementation_verified"]
         and d["can_proceed"] is summary["can_proceed"]
         and d["stop_reasons"] == summary["stop_reasons"]
         and (d["final_git"] or {}).get("head") == summary["final_head"],
         kind, "Decision contradicts checkpoint")
    inventory = {}
    for reference in summary["evidence_files"]:
        path = checked_ref(reference, directory)
        need(path not in inventory, kind, "Duplicate evidence file")
        inventory[path] = reference["sha256"]
    execution = d["execution_evidence"]
    need(type(execution) is dict and set(execution) == {"directory", "metadata_file"},
         kind, "Missing execution metadata")
    task_dir = regular(execution["directory"], within=directory, directory=True)
    run_dir = task_dir.parent
    need(task_dir.name.startswith("task-") and run_dir.parent == directory
         and run_dir.name.startswith("straight-verify-")
         and execution["metadata_file"] == str(task_dir / "evidence.json"),
         kind, "Invalid execution directory layout")
    actual = set()
    def walk_error(exc):
        raise exc
    for root, dirs, files in os.walk(run_dir, followlinks=False, onerror=walk_error):
        for name in dirs:
            regular(Path(root) / name, within=directory, directory=True)
        for name in files:
            actual.add(regular(Path(root) / name, within=directory))
    need(actual == set(inventory), kind, "Evidence inventory is incomplete or contains extra files")
    metadata_path = task_dir / "evidence.json"
    need(metadata_path in inventory, kind, "Missing metadata")
    metadata = read_json(metadata_path)
    need(metadata["evidence_directory"] == str(task_dir), kind, "Metadata directory mismatch")
    expected_files = {"events_file": "events.jsonl", "stderr_file": "stderr.log", "result_file": "result.json"}
    for key, name in expected_files.items():
        need(metadata[key] == str(task_dir / name), kind, "Unsafe execution file reference")
    for name in ("events.jsonl", "stderr.log"):
        need(task_dir / name in inventory, kind, "Missing execution log")
    if (task_dir / "result.json").exists() or (task_dir / "result.json").is_symlink():
        need(task_dir / "result.json" in inventory, kind, "Unrecorded result")
    commands = d["verification_commands"]
    need(type(commands) is list, kind, "Invalid verification commands")
    allowed = {task_dir / name for name in ("evidence.json", "events.jsonl", "stderr.log", "result.json")}
    for n in range(1, len(commands) + 1):
        allowed.update(run_dir / "verification" / f"{n:03d}.{suffix}" for suffix in ("stdout", "stderr"))
    need(set(inventory) <= allowed, kind, "Unexpected evidence file")
    for n, command in enumerate(commands, 1):
        for key, suffix in (("stdout_file", "stdout"), ("stderr_file", "stderr")):
            expected = run_dir / "verification" / f"{n:03d}.{suffix}"
            need(command[key] == str(expected) and expected in inventory, kind, "Unsafe command evidence")
    return d, metadata, inventory


def check_git_history(d, state, task, expected_head):
    kind = "EVIDENCE_MISMATCH"
    pre, post, final = d["pre_git"], d["post_git"], d["final_git"]
    need(d["batch_id"] == state["batch_id"] and d["task_id"] == task["task_id"],
         kind, "Historical task identity mismatch")
    need(pre["scope"] == task["allowed_scope"] and pre["ok"] is True and pre["reasons"] == []
         and post["ok"] is True and post["reasons"] == [], kind, "Historical Git gate mismatch")
    for git in (pre["state"], post["state"], final):
        need(repo_identity(git, state) and git["branch"] == state["expected_branch"]
             and git["detached"] is False and not git["operations"] and not git["errors"],
             kind, "Historical repository identity mismatch")
    need(clean(pre["state"]) and pre["state"]["head"] == expected_head
         and post["state"] == final, kind, "Historical HEAD chain mismatch")
    root = Path(state["repository"]["root"])
    head = final["head"]
    commits = []
    if head != expected_head:
        git_verifier._git(root, "merge-base", "--is-ancestor", expected_head, head)
        commits = git_verifier._git(root, "rev-list", "--reverse", "--topo-order",
                                    f"{expected_head}..{head}").decode().splitlines()
    need(post["commits"] == commits, kind, "Historical commit chain mismatch")
    from execution_verifier import _plain
    changes = []
    for commit in commits:
        parents = git_verifier._git(root, "rev-list", "--parents", "-n", "1", commit).decode().split()
        need(parents and parents[0] == commit, kind, "Invalid historical commit")
        for parent in parents[1:] or [None]:
            changes.extend(_plain(git_verifier._commit_changes(root, parent, commit)))
    changes.extend(final["staged"])
    changes.extend(final["unstaged"])
    changes.extend({"status": "?", "path": path, "old_path": None} for path in final["untracked"])
    need(post["changes"] == changes, kind, "Historical changes differ from Git history")


def check_cli(metadata, batch, task, inventory):
    kind = "EVIDENCE_MISMATCH"
    argv = metadata["argv"]
    need(type(argv) is list and argv and all(type(x) is str for x in argv), kind, "Invalid CLI arguments")
    expected = runner.build_argv(argv[0], Path(batch["project_directory"]), batch["model"],
                                 batch["reasoning_effort"], "workspace-write",
                                 Path(metadata["result_file"]), {batch["model"]: {batch["reasoning_effort"]}})
    need(argv == expected and metadata["sandbox"] == "workspace-write"
         and metadata["batch_id"] == batch["batch_id"] and metadata["task_id"] == task["task_id"]
         and metadata["requested_model"] == batch["model"]
         and metadata["requested_reasoning_effort"] == batch["reasoning_effort"],
         kind, "Historical execution configuration mismatch")


def failure_kind(message):
    kinds = [kind for kind, pattern in execution_verifier._FAILURES
             if re.search(pattern, message, re.I)]
    return kinds[0] if len(kinds) == 1 else None


def recoverable_before_turn(d, meta, inventory):
    """Only a positively recorded failure before any turn or tool started."""
    if (d["implementation_verified"] is not False or d["can_proceed"] is not False
            or not d["stop_reasons"] or d["reported_result"] is not None
            or d["verification_commands"] or d["pre_git"]["state"] != d["final_git"]
            or d["post_git"]["changes"] or d["post_git"]["commits"]
            or not clean(d["final_git"]) or type(meta.get("exit_code")) is not int
            or meta["exit_code"] <= 0 or meta.get("execution_error") is not None
            or meta.get("interrupted") is not False or meta.get("process_succeeded") is not False
            or meta.get("result_valid") is not False or meta.get("reported_result") is not None
            or meta.get("malformed_event_lines") != 0 or Path(meta["result_file"]) in inventory):
        return False
    events = Path(meta["events_file"]).read_bytes()
    if not events.endswith(b"\n"):
        return False
    try:
        rows = [contracts.parse_json(line.decode()) for line in events.splitlines()]
        if len(rows) == 2 and rows[0].get("type") == "thread.started" and rows[0].get("thread_id"):
            rows = rows[1:]
        if len(rows) != 1 or rows[0].get("type") not in {"error", "turn.failed"}:
            return False
        event = rows[0]
        if set(event) == {"type", "message"}:
            message = event["message"]
        elif (set(event) == {"type", "error"} and type(event["error"]) is dict
              and set(event["error"]) == {"message"}):
            message = event["error"]["message"]
        else:
            return False
        if type(message) is not str:
            return False
        event_kind = failure_kind(message)
        lines = [line for line in Path(meta["stderr_file"]).read_text(encoding="utf-8").splitlines() if line.strip()]
        return (event_kind in {"usage_limit", "authentication", "network"} and bool(lines)
                and all(failure_kind(line) == event_kind for line in lines))
    except (ValueError, TypeError, AttributeError, UnicodeError):
        return False


@contextmanager
def guarded(kind, reason):
    try:
        yield
    except Block:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        raise Block(kind, f"{reason}: {type(exc).__name__}") from exc


def assess_recovery(checkpoint, *, original_manifest):
    """Assess a checkpoint without consuming authorization or launching tasks."""
    return _assess_recovery(checkpoint, original_manifest=original_manifest)


def _assess_recovery(checkpoint, *, original_manifest, lock=None):
    """Dispatch by schema. Internal V1 callers may supply their owned lock."""
    try:
        path = regular(checkpoint, private=True, classification="INVALID_STATE")
        value = contracts.parse_json(path.read_text(encoding="utf-8"))
        version = value.get("schema_version") if type(value) is dict else None
    except (OSError, ValueError, TypeError):
        version = None
    if type(version) is int and version == 2:
        return _assess_v2(checkpoint, original_manifest=original_manifest, lock=lock)
    return _assess_v1(checkpoint, original_manifest=original_manifest, lock=lock)


def _empty_assessment():
    return {
        "original_execution_id": None, "batch_id": None, "checkpoint_revision": None,
        "checkpoint_sha256": None, "classification": "INVALID_STATE",
        "verified_completed_prefix": [], "candidate_resume_task_id": None,
        "remaining_task_order": [], "expected_recovery_head": None,
        "observed_git": None, "evidence_verification": [], "blocking_reasons": [],
        "explicit_authorization_required": True, "approved_manifest_digest": None,
    }


def _assess_v1(checkpoint, *, original_manifest, lock=None):
    """Assess with an owned lock, or acquire one for a read-only assessment."""
    result = _empty_assessment()
    checking_task = None
    try:
        with guarded("INVALID_STATE", "Invalid checkpoint"):
            checkpoint = regular(checkpoint, directory=False, private=True, classification="INVALID_STATE")
            directory = regular(checkpoint.parent, directory=True, private=True, classification="INVALID_STATE")
            need(checkpoint.name == "checkpoint.json" and directory.name.startswith("straight-batch-"),
                 "INVALID_STATE", "Unexpected checkpoint location")
            raw = checkpoint.read_bytes()
            state = ss.validate(contracts.parse_json(raw.decode("utf-8")))
            verified_count = sum(t["status"] == "VERIFIED" for t in state["tasks"])
            tail = next((t for t in state["tasks"] if t["status"] not in {"VERIFIED", "NOT_STARTED"}), None)
            base_revision = 1 + 3 * verified_count
            if tail is None:
                possible = {base_revision + (state["status"] != "ACTIVE")}
            else:
                has_decision = int(tail["decision"] is not None)
                if state["status"] == "ACTIVE":
                    possible = {base_revision + 1 + has_decision + (tail["status"] != "RUNNING")}
                else:
                    possible = {base_revision + 2 + has_decision}
                    if has_decision:
                        possible.add(base_revision + 3 + has_decision)
            need(state["revision"] in possible, "INVALID_STATE", "Inconsistent checkpoint revision")
            result.update(original_execution_id=state["execution_id"], batch_id=state["batch_id"],
                          checkpoint_revision=state["revision"], checkpoint_sha256=ss.digest(raw),
                          expected_recovery_head=state["last_verified_head"],
                          approved_manifest_digest=state["manifest"]["sha256"])
            order = state["task_order"]
            result["remaining_task_order"] = order.copy()
        with guarded("INPUT_MISMATCH", "Invalid approved inputs"):
            batch, prompts = inputs(state, directory, original_manifest)
        with guarded("REPOSITORY_MISMATCH", "Repository inspection failed"):
            require_local_git(batch["project_directory"])
            current = git_verifier.inspect_git(batch["project_directory"])
            # A failed inspection must never be used to select a lock.
            need(not current.errors and current.common_dir is not None,
                 "REPOSITORY_MISMATCH", "Git inspection failed")
            from execution_verifier import _plain
            observed = _plain(current)
            need(repo_identity(observed, state), "REPOSITORY_MISMATCH", "Repository identity or origin changed")
            result["observed_git"] = ss.git_record(observed)
        with ExitStack() as stack:
            try:
                if lock is None:
                    lock = stack.enter_context(ss.repository_lock(current.common_dir))
                ss.require_repository_lock(lock, current.common_dir)
            except (OSError, ss.StateError) as exc:
                raise Block("ACTIVE_EXECUTION", "Repository lock unavailable or not owned") from exc
            with guarded("INVALID_STATE", "Checkpoint changed during assessment"):
                need(regular(checkpoint, private=True, classification="INVALID_STATE").read_bytes() == raw,
                     "INVALID_STATE", "Checkpoint changed during assessment")
            with guarded("INPUT_MISMATCH", "Approved inputs changed during assessment"):
                locked_batch, locked_prompts = inputs(state, directory, original_manifest)
                need(locked_batch == batch and locked_prompts == prompts,
                     "INPUT_MISMATCH", "Approved inputs changed during assessment")
            with guarded("REPOSITORY_MISMATCH", "Repository changed during assessment"):
                require_local_git(batch["project_directory"])
                current = git_verifier.inspect_git(batch["project_directory"])
                need(not current.errors, "REPOSITORY_MISMATCH", "Git inspection failed under lock")
                observed = _plain(current)
                ss.require_repository_lock(lock, current.common_dir)
                need(repo_identity(observed, state), "REPOSITORY_MISMATCH", "Repository identity changed")
                result["observed_git"] = ss.git_record(observed)
            previous_head = state["initial_head"]
            previous = None
            attempted = None
            dirty_verified = False
            for i, record in enumerate(state["tasks"], 1):
                status = record["status"]
                if status == "NOT_STARTED":
                    break
                if status in {"RUNNING", "UNKNOWN"}:
                    raise Block("UNKNOWN_TASK_OUTCOME", "A task has an unresolved execution outcome")
                checking_task = order[i - 1]
                with guarded("EVIDENCE_MISMATCH", "Historical evidence is invalid"):
                    # Check the generated bytes against the approved prompt and verified handoff.
                    generated = checked_ref(record["generated_prompt"], directory,
                                            directory / "prompts" / f"{i:04d}.md")
                    handoff = (task_context.build_predecessor_handoff(batch, order[i - 2], previous)
                               if previous is not None else None)
                    expected_prompt = task_context.format_prompt(prompts[i - 1], handoff)
                    need(generated.read_bytes() == expected_prompt.encode(), "EVIDENCE_MISMATCH",
                         "Generated prompt differs from approved handoff")
                    need(record["decision"] is not None, "EVIDENCE_MISMATCH", "Missing decision")
                    decision, meta, inventory = inventory_for(record, directory, i)
                    check_git_history(decision, state, batch["tasks"][i - 1], previous_head)
                    check_cli(meta, batch, batch["tasks"][i - 1], inventory)
                    if status == "VERIFIED":
                        task_context.build_predecessor_handoff(batch, order[i - 1], decision)
                        need(record["decision"]["final_head"] == decision["final_git"]["head"],
                             "EVIDENCE_MISMATCH", "Verified HEAD mismatch")
                        previous_head = decision["final_git"]["head"]
                        dirty_verified |= not clean(decision["final_git"])
                        previous = decision
                        result["verified_completed_prefix"].append(order[i - 1])
                        result["evidence_verification"].append({"task_id": order[i - 1], "evidence_valid": True,
                                                                "task_verified": True})
                        checking_task = None
                        result["remaining_task_order"] = order[i:]
                        continue
                    need(status in {"STOPPED", "INTERRUPTED"}, "EVIDENCE_MISMATCH", "Unexpected task state")
                    attempted = (decision, meta, inventory)
                    result["evidence_verification"].append({"task_id": order[i - 1], "evidence_valid": True,
                                                            "task_verified": False})
                    checking_task = None
                    break
            need(previous_head == state["last_verified_head"], "EVIDENCE_MISMATCH",
                 "Verified HEAD chain does not match checkpoint")
            if state["status"] == "COMPLETE":
                raise Block("ALREADY_COMPLETE", "Batch has already completed")
            need(clean(observed) and observed["branch"] == state["expected_branch"]
                 and observed["head"] == state["last_verified_head"],
                 "REPOSITORY_MISMATCH", "Repository branch, HEAD or cleanliness mismatch")
            need(not dirty_verified, "PM_REVIEW_REQUIRED", "Verified task left uncommitted changes")
            remaining = order[len(result["verified_completed_prefix"]):]
            result["remaining_task_order"] = remaining
            if not remaining:
                raise Block("UNSUPPORTED_RECOVERY", "No unstarted successor remains")
            if attempted is not None:
                decision, meta, inventory = attempted
                if not recoverable_before_turn(decision, meta, inventory):
                    raise Block("PM_REVIEW_REQUIRED", "Attempt lacks proof of a supported pre-turn interruption")
                # Reinspect logs and compare the archived gate findings without executing commands.
                task = batch["tasks"][len(result["verified_completed_prefix"])]
                with guarded("EVIDENCE_MISMATCH", "Interruption evidence mismatch"):
                    inspected = execution_verifier.inspect_execution(meta, batch, task["task_id"],
                                                                    frozenset(task["required_mcp"]))
                    need(inspected["result"] == decision["reported_result"]
                         and inspected["failures"] == decision["execution_failures"]
                         and inspected["warnings"] == decision["execution_warnings"]
                         and decision["stop_reasons"] == [
                             "Execution evidence: " + f["kind"] for f in inspected["failures"]],
                         "EVIDENCE_MISMATCH", "Interruption gate findings disagree")
            result.update(classification="ELIGIBLE", candidate_resume_task_id=remaining[0])
    except Block as exc:
        result["classification"] = exc.classification
        result["blocking_reasons"].append(str(exc))
        if checking_task is not None:
            result["evidence_verification"].append({"task_id": checking_task, "evidence_valid": False,
                                                    "task_verified": False})
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        result["blocking_reasons"].append(f"Assessment failed: {type(exc).__name__}")
    return result


def _observe_v2_repository(state):
    """Inspect the live repository without refreshing its index."""
    from execution_verifier import _plain
    root = state["repository"]["root"]
    require_local_git(root)
    current = git_verifier.inspect_git(root)
    need(not current.errors and current.common_dir is not None, "REPOSITORY_MISMATCH",
         "Git inspection failed")
    observed = _plain(current)
    need(repo_identity(observed, state), "REPOSITORY_MISMATCH", "Repository identity or origin changed")
    return observed


def _assess_v2(checkpoint, *, original_manifest, lock=None):
    """Assess a V2 frontier using independently verified history and live Git state."""
    # These modules import this module for the existing evidence helpers.
    import child_state_store as child
    import lineage_verifier as lineage

    result = _empty_assessment()
    try:
        with guarded("INVALID_STATE", "Invalid V2 checkpoint"):
            checkpoint = regular(checkpoint, private=True, classification="INVALID_STATE")
            directory = regular(checkpoint.parent, directory=True, private=True, classification="INVALID_STATE")
            need(checkpoint.name == "checkpoint.json" and ss.resolve_execution_record(directory) == directory
                 and checkpoint.stat().st_nlink == 1, "INVALID_STATE", "Noncanonical V2 checkpoint")
            raw = checkpoint.read_bytes()
            state = contracts.parse_json(raw.decode("utf-8"))
            try:
                child.validate_revision(state)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise Block("INVALID_STATE", f"Invalid V2 schema or revision: {exc}") from exc
            result.update(original_execution_id=state["execution_id"], batch_id=state["batch_id"],
                          checkpoint_revision=state["revision"], checkpoint_sha256=ss.digest(raw),
                          expected_recovery_head=state["last_verified_head"],
                          approved_manifest_digest=state["manifest"]["sha256"],
                          remaining_task_order=state["task_order"].copy())
        with guarded("REPOSITORY_MISMATCH", "Repository inspection failed"):
            observed = _observe_v2_repository(state)
            result["observed_git"] = ss.git_record(observed)
        with ExitStack() as stack:
            try:
                if lock is None:
                    lock = stack.enter_context(ss.repository_lock(observed["common_dir"]))
                ss.require_repository_lock(lock, observed["common_dir"])
            except (OSError, ValueError) as exc:
                raise Block("ACTIVE_EXECUTION", "Repository lock unavailable or not owned") from exc
            with guarded("INVALID_STATE", "Checkpoint changed during assessment"):
                need(regular(checkpoint, private=True, classification="INVALID_STATE").read_bytes() == raw,
                     "INVALID_STATE", "Checkpoint changed during assessment")
                ss.resolve_execution_record(directory)
            with guarded("PM_REVIEW_REQUIRED", "Execution already claimed or has unresolved controls"):
                ss.require_unclaimed(directory)
            with guarded("REPOSITORY_MISMATCH", "Repository changed during assessment"):
                observed = _observe_v2_repository(state)
                ss.require_repository_lock(lock, observed["common_dir"])
                result["observed_git"] = ss.git_record(observed)

            history = lineage.verify_lineage(checkpoint, original_manifest=original_manifest, lock=lock)
            if history["status"] != "VERIFIED":
                kind = history["classification"]
                classification = {
                    "INVALID_STATE": "INVALID_STATE", "INVALID_PATH": "INVALID_STATE",
                    "INPUT_MISMATCH": "INPUT_MISMATCH", "REPOSITORY_MISMATCH": "REPOSITORY_MISMATCH",
                    "LOCK_UNAVAILABLE": "ACTIVE_EXECUTION",
                }.get(kind, "EVIDENCE_MISMATCH")
                raise Block(classification, f"Lineage blocked ({kind}): {history['blocking_reasons']}")
            with guarded("INVALID_STATE", "Invalid ancestor checkpoint revision"):
                for entry in history["ancestry"]:
                    path = regular(entry["checkpoint"], private=True, classification="INVALID_STATE")
                    ancestor_raw = path.read_bytes()
                    need(ss.digest(ancestor_raw) == entry["sha256"], "INVALID_STATE",
                         "Ancestor checkpoint changed during assessment")
                    if entry["schema_version"] == 2:
                        try:
                            child.validate_revision(contracts.parse_json(ancestor_raw.decode("utf-8")))
                        except (ValueError, TypeError, KeyError, AttributeError) as exc:
                            raise Block("INVALID_STATE", f"Invalid ancestor V2 revision: {exc}") from exc
            root_path = Path(history["ancestry"][0]["checkpoint"])
            with guarded("INPUT_MISMATCH", "Invalid approved inputs"):
                root = ss.load(root_path)
                batch, prompts = inputs(root, root_path.parent, original_manifest)
            order = state["task_order"]
            prefix = [t["task_id"] for t in state["tasks"] if t["status"] in {"INHERITED", "VERIFIED"}]
            need(prefix == order[:len(prefix)] == history["verified_completed_prefix"]
                 and history["current_execution_id"] == state["execution_id"]
                 and history["last_verified_head"] == state["last_verified_head"],
                 "EVIDENCE_MISMATCH", "Verified prefix or execution identity differs")
            result["verified_completed_prefix"] = prefix
            result["remaining_task_order"] = order[len(prefix):]
            result["evidence_verification"] = [
                {"task_id": item["task_id"], "task_verified": True, "evidence_valid": True}
                for item in history["evidence_verification"]
                if item["execution_id"] == state["execution_id"]
            ]
            if state["status"] == "COMPLETE":
                raise Block("ALREADY_COMPLETE", "Batch has already completed")
            need(clean(observed) and observed["branch"] == state["expected_branch"]
                 and observed["head"] == state["last_verified_head"],
                 "REPOSITORY_MISMATCH", "Repository branch, HEAD or cleanliness mismatch")
            remaining = result["remaining_task_order"]
            need(remaining, "UNSUPPORTED_RECOVERY", "No unstarted successor remains")
            frontier = state["tasks"][len(prefix)]
            status = frontier["status"]
            if status in {"RUNNING", "UNKNOWN"}:
                raise Block("UNKNOWN_TASK_OUTCOME", "A task has an unresolved execution outcome")
            if status != "NOT_STARTED":
                need(status in {"STOPPED", "INTERRUPTED"} and frontier["decision"] is not None,
                     "PM_REVIEW_REQUIRED", "Frontier lacks a supported pre-turn interruption")
                with guarded("EVIDENCE_MISMATCH", "Interruption evidence is invalid"):
                    index = len(prefix)
                    generated = checked_ref(frontier["generated_prompt"], directory,
                                            directory / "prompts" / f"{index+1:04d}.md")
                    previous = (read_json(checked_ref(state["tasks"][index-1]["decision"]["evidence"],
                                                      root_path.parent)) if index else None)
                    handoff = (task_context.build_predecessor_handoff(batch, order[index-1], previous)
                               if index else None)
                    need(generated.read_bytes() == task_context.format_prompt(prompts[index], handoff).encode(),
                         "EVIDENCE_MISMATCH", "Generated prompt differs from approved handoff")
                    decision, meta, inventory = inventory_for(frontier, directory, index + 1)
                    check_git_history(decision, state, batch["tasks"][index], state["last_verified_head"])
                    check_cli(meta, batch, batch["tasks"][index], inventory)
                    need(recoverable_before_turn(decision, meta, inventory), "PM_REVIEW_REQUIRED",
                         "Attempt lacks proof of a supported pre-turn failure")
                    inspected = execution_verifier.inspect_execution(
                        meta, batch, frontier["task_id"], frozenset(batch["tasks"][index]["required_mcp"]))
                    need(inspected["result"] == decision["reported_result"]
                         and inspected["failures"] == decision["execution_failures"]
                         and inspected["warnings"] == decision["execution_warnings"]
                         and decision["stop_reasons"] == [
                             "Execution evidence: " + f["kind"] for f in inspected["failures"]],
                         "EVIDENCE_MISMATCH", "Interruption gate findings disagree")
                result["evidence_verification"].append(
                    {"task_id": frontier["task_id"], "evidence_valid": True, "task_verified": False})

            # Recheck live state and checkpoint before returning an eligible result.
            with guarded("INVALID_STATE", "Checkpoint changed during assessment"):
                need(regular(checkpoint, private=True, classification="INVALID_STATE").read_bytes() == raw,
                     "INVALID_STATE", "Checkpoint changed during assessment")
                ss.require_unclaimed(directory)
            with guarded("REPOSITORY_MISMATCH", "Repository changed during assessment"):
                final = _observe_v2_repository(state)
                ss.require_repository_lock(lock, final["common_dir"])
                need(final == observed and clean(final) and final["branch"] == state["expected_branch"]
                     and final["head"] == state["last_verified_head"],
                     "REPOSITORY_MISMATCH", "Repository changed during assessment")
            result.update(classification="ELIGIBLE", candidate_resume_task_id=remaining[0])
    except Block as exc:
        result["classification"] = exc.classification
        result["blocking_reasons"].append(str(exc))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        result["blocking_reasons"].append(f"Assessment failed: {type(exc).__name__}")
    return result


AUTH_FIELDS = ("original_execution_id original_checkpoint_revision original_checkpoint_sha256 "
               "batch_id authorized_resume_task_id expected_recovery_head approved_manifest_digest "
               "resume_authorized")


def validate_resume_authorization(authorization, checkpoint, *, original_manifest):
    """Reassess from disk and validate an explicit authorization. Never consumes it."""
    assessment = assess_recovery(checkpoint, original_manifest=original_manifest)
    return _check_authorization(authorization, assessment)


def _check_authorization(authorization, assessment):
    """Compare the exact authorization to a freshly validated assessment."""
    need(assessment["classification"] == "ELIGIBLE", "PM_REVIEW_REQUIRED",
         "Recovery assessment does not permit authorization")
    ss.fields(authorization, AUTH_FIELDS)
    expected = {
        "original_execution_id": assessment["original_execution_id"],
        "original_checkpoint_revision": assessment["checkpoint_revision"],
        "original_checkpoint_sha256": assessment["checkpoint_sha256"],
        "batch_id": assessment["batch_id"],
        "authorized_resume_task_id": assessment["candidate_resume_task_id"],
        "expected_recovery_head": assessment["expected_recovery_head"],
        "approved_manifest_digest": assessment["approved_manifest_digest"],
        "resume_authorized": True,
    }
    need(type(authorization["original_checkpoint_revision"]) is int
         and authorization["resume_authorized"] is True and authorization == expected,
         "PM_REVIEW_REQUIRED", "Resume authorization is stale or mismatched")
    return assessment
