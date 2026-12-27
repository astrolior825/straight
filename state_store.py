"""Private, durable checkpoint storage. Inspection never executes a task."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid
from urllib.parse import urlsplit

import contracts


class StateError(ValueError):
    """Invalid, conflicting or unsafe persistent state."""


STATES = {"NOT_STARTED", "RUNNING", "VERIFIED", "STOPPED", "INTERRUPTED", "UNKNOWN"}
TRANSITIONS = {
    "NOT_STARTED": {"RUNNING"},
    "RUNNING": {"VERIFIED", "STOPPED", "INTERRUPTED", "UNKNOWN"},
    "VERIFIED": set(), "STOPPED": set(), "INTERRUPTED": set(), "UNKNOWN": set(),
}
BATCH_STATES = {"ACTIVE", "COMPLETE", "STOPPED", "INTERRUPTED"}
HEX = re.compile(r"[0-9a-f]{64}\Z")
HEAD = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def now():
    return datetime.now(timezone.utc).isoformat()


def default_root():
    return Path.home() / ".straight" / "state"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(ok, message):
    if not ok:
        raise StateError(message)


def fields(value, keys):
    require(type(value) is dict and set(value) == set(keys.split()), "Invalid state fields")


def text(value):
    return type(value) is str and bool(value.strip())


def absolute(value):
    return text(value) and Path(value).is_absolute()


def hash_ok(value):
    return type(value) is str and bool(HEX.fullmatch(value))


def head_ok(value):
    return type(value) is str and bool(HEAD.fullmatch(value))


def ref(path):
    path = Path(path).resolve(strict=True)
    require(path.is_file(), "Evidence is not a file")
    return {"path": str(path), "sha256": digest(path.read_bytes())}


def validate_ref(value):
    fields(value, "path sha256")
    require(absolute(value["path"]) and hash_ok(value["sha256"]), "Invalid evidence reference")


def safe_origin(state):
    # Reject credentials even in raw URLs rewritten by Git before get-url.
    urls = []
    for entry in state.get("origin_config", []):
        key, _, value = entry.partition("\n")
        key = key.lower()
        require(key in {"remote.origin.url", "remote.origin.pushurl", "remote.origin.fetch"},
                "Unsupported origin configuration for persistence")
        if key != "remote.origin.fetch":
            urls.append(value)
    for entry in state.get("origin", []):
        urls.append(entry.split(":", 1)[1] if entry.startswith(("fetch:", "push:")) else entry)
    for url in urls:
        if "://" in url:
            parsed = urlsplit(url)
            require(parsed.password is None and not parsed.query and not parsed.fragment
                    and (parsed.username is None or (parsed.scheme == "ssh" and parsed.username == "git")),
                    "Credential-bearing origin cannot be persisted")


def git_record(state):
    # Avoid copying remote configuration or authentication information.
    safe_origin(state)
    record = {k: deepcopy(state[k]) for k in (
        "root", "git_dir", "common_dir", "identity", "branch", "head",
        "detached", "operations", "staged", "unstaged", "untracked", "errors")}
    record["origin_digest"] = digest(encode([state["origin"], state["origin_config"]]))
    return record


def validate_git(value):
    fields(value, "root git_dir common_dir identity origin_digest branch head detached operations staged unstaged untracked errors")
    require(all(absolute(value[k]) for k in ("root", "git_dir", "common_dir"))
            and (value["branch"] is None or text(value["branch"])) and head_ok(value["head"])
            and type(value["detached"]) is bool and hash_ok(value["origin_digest"]), "Invalid Git state")
    ident = value["identity"]
    require(type(ident) is list and len(ident) == 3 and all(
        type(p) is list and len(p) == 2 and all(type(n) is int and n >= 0 for n in p)
        for p in ident), "Invalid Git identity")
    for key in ("operations", "untracked", "errors"):
        require(type(value[key]) is list and all(text(x) for x in value[key]), "Invalid Git list")
    for key in ("staged", "unstaged"):
        require(type(value[key]) is list, "Invalid Git changes")
        for change in value[key]:
            fields(change, "status path old_path")
            require(text(change["status"]) and text(change["path"])
                    and (change["old_path"] is None or text(change["old_path"])), "Invalid Git change")


def validate(state):
    fields(state, "schema_version execution_id batch_id manifest prompts task_order model reasoning_effort "
           "repository expected_branch initial_head last_verified_head last_git current_task_id tasks "
           "status stop_phase stop_reasons created_at updated_at revision")
    require(type(state["schema_version"]) is int and state["schema_version"] == 1, "Unsupported state version")
    try:
        require(str(uuid.UUID(state["execution_id"])) == state["execution_id"], "Invalid execution ID")
    except (ValueError, TypeError, AttributeError) as exc:
        raise StateError("Invalid execution ID") from exc
    require(all(text(state[k]) for k in ("batch_id", "model", "reasoning_effort", "expected_branch")),
            "Missing batch identity")
    require(type(state["revision"]) is int and state["revision"] >= 1, "Invalid revision")
    for key in ("created_at", "updated_at"):
        try:
            stamp = datetime.fromisoformat(state[key])
            require(stamp.utcoffset() is not None, "Timestamp must have timezone")
        except (TypeError, ValueError) as exc:
            raise StateError("Invalid timestamp") from exc
    require(datetime.fromisoformat(state["created_at"]) <= datetime.fromisoformat(state["updated_at"]),
            "Reversed timestamps")
    validate_ref(state["manifest"])
    order = state["task_order"]
    require(type(order) is list and order and all(text(x) for x in order)
            and len(set(order)) == len(order), "Invalid task order")
    require(type(state["prompts"]) is list and len(state["prompts"]) == len(order), "Invalid prompts")
    for task_id, prompt in zip(order, state["prompts"]):
        fields(prompt, "task_id reference")
        require(prompt["task_id"] == task_id, "Prompt order mismatch")
        validate_ref(prompt["reference"])
    repo = state["repository"]
    fields(repo, "root git_dir common_dir identity origin_digest")
    require(all(absolute(repo[k]) for k in ("root", "git_dir", "common_dir"))
            and hash_ok(repo["origin_digest"]), "Invalid repository")
    validate_git(state["last_git"])
    ident = repo["identity"]
    require(type(ident) is list and len(ident) == 3 and all(type(p) is list and len(p) == 2
            and all(type(n) is int and n >= 0 for n in p) for p in ident), "Invalid repository identity")
    require(head_ok(state["initial_head"]) and head_ok(state["last_verified_head"]), "Invalid HEAD")
    if state["status"] in {"ACTIVE", "COMPLETE"}:
        require(all(repo[k] == state["last_git"][k] for k in ("root", "git_dir", "common_dir", "identity"))
                and state["last_git"]["branch"] == state["expected_branch"]
                and state["last_git"]["origin_digest"] == repo["origin_digest"], "Repository or branch mismatch")
    require(state["status"] in BATCH_STATES, "Invalid batch status")
    require(state["stop_phase"] is None or text(state["stop_phase"]), "Invalid stop phase")
    require(type(state["stop_reasons"]) is list and all(text(x) for x in state["stop_reasons"]),
            "Invalid stop reasons")
    if state["status"] in {"ACTIVE", "COMPLETE"}:
        require(state["stop_phase"] is None and not state["stop_reasons"], "Unexpected stop information")
    else:
        require(text(state["stop_phase"]) and state["stop_reasons"], "Missing stop information")
    tasks = state["tasks"]
    require(type(tasks) is list and len(tasks) == len(order), "Invalid task records")
    frontier = False
    last_head = state["initial_head"]
    touched = []
    for task_id, task in zip(order, tasks):
        fields(task, "task_id status generated_prompt decision")
        require(task["task_id"] == task_id and task["status"] in STATES, "Invalid task state")
        status = task["status"]
        if status == "NOT_STARTED":
            require(task["generated_prompt"] is None and task["decision"] is None, "Unstarted task has evidence")
            frontier = True
        else:
            require(not frontier, "Task order violated")
            touched.append(task_id)
            if task["generated_prompt"] is not None:
                validate_ref(task["generated_prompt"])
            require(task["generated_prompt"] is not None, "Missing generated prompt")
            decision = task["decision"]
            if decision is not None:
                fields(decision, "implementation_verified can_proceed stop_reasons evidence evidence_files final_head")
                require(type(decision["implementation_verified"]) is bool and type(decision["can_proceed"]) is bool
                        and type(decision["stop_reasons"]) is list
                        and all(text(x) for x in decision["stop_reasons"]), "Invalid decision")
                validate_ref(decision["evidence"])
                files = decision["evidence_files"]
                require(type(files) is list, "Invalid evidence inventory")
                for item in files:
                    validate_ref(item)
                require(len({item["path"] for item in files}) == len(files), "Duplicate evidence reference")
                require(decision["final_head"] is None or head_ok(decision["final_head"]), "Invalid decision HEAD")
                if decision["can_proceed"]:
                    require(decision["implementation_verified"] and not decision["stop_reasons"]
                            and head_ok(decision["final_head"]) and files, "Contradictory decision")
            if status == "VERIFIED":
                require(decision is not None and decision["implementation_verified"]
                        and decision["can_proceed"], "Unverified task")
                last_head = decision["final_head"]
            else:
                frontier = True
                if status in {"STOPPED", "INTERRUPTED", "UNKNOWN"} and decision is not None:
                    require(status == "UNKNOWN" or not decision["can_proceed"],
                            "Successful decision must be verified or remain running")
    require(state["last_verified_head"] == last_head, "Verified HEAD mismatch")
    require(state["current_task_id"] == (touched[-1] if touched else None), "Invalid current task")
    if state["status"] in {"ACTIVE", "COMPLETE"}:
        require(state["last_git"]["head"] == state["last_verified_head"], "Observed HEAD contradicts verified HEAD")
    if state["status"] == "COMPLETE":
        require(all(t["status"] == "VERIFIED" for t in tasks), "Incomplete completed batch")
    if state["status"] in {"STOPPED", "INTERRUPTED"}:
        require(not any(t["status"] == "RUNNING" for t in tasks), "Stopped batch has running task")
    return state


def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) & 0o077 == 0, "State directory must be private and owned by user")
    return path


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
                raise
    finally:
        os.close(fd)


def _atomic_write(path, data):
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=".checkpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


CONTROL_NAMES = {"checkpoint.json", "resume-claim.json", "child-binding.json"}
CONTROL_PREFIXES = (".resume-claim-", ".child-binding-")
RESERVED_PREFIXES = (*CONTROL_PREFIXES, ".checkpoint-", ".child-")


def _canonical_directory(directory):
    path = Path(directory).absolute()
    require(".." not in path.parts, "Noncanonical execution path")
    # macOS system aliases are used by tempfile and legacy V1 callers.
    for alias, target in ((Path("/var"), Path("/private/var")), (Path("/tmp"), Path("/private/tmp"))):
        if path.is_relative_to(alias) and alias.resolve() == target:
            path = target / path.relative_to(alias)
            break
    require(path == path.resolve(strict=True) and path.is_dir(), "Symlink or unsafe execution path")
    return path


def _private_record_directory(directory):
    info = directory.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "Unsafe execution record directory")


def _record_header(directory):
    try:
        _private_record_directory(directory)
        path = directory / "checkpoint.json"
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o077, "Unsafe execution checkpoint")
        value = contracts.parse_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise StateError(f"Invalid execution boundary: {exc}") from exc
    require(type(value) is dict and type(value.get("schema_version")) is int
            and value["schema_version"] in (1, 2), "Invalid execution boundary")
    try:
        require(type(value.get("execution_id")) is str
                and str(uuid.UUID(value["execution_id"])) == value["execution_id"], "Invalid execution ID")
    except (ValueError, TypeError, AttributeError) as exc:
        raise StateError("Invalid execution ID") from exc
    try:
        if value["schema_version"] == 1:
            validate(value)
        else:
            # Import lazily because the V2 store depends on this module.
            import child_state_store
            child_state_store.validate(value)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise StateError(f"Invalid execution checkpoint: {exc}") from exc
    return value


def resolve_execution_record(directory):
    """Resolve an existing directory to its canonical V1 or V2 execution owner."""
    directory = _canonical_directory(directory)
    roots = [p for p in (directory, *directory.parents) if p.name.startswith("straight-batch-")]
    require(roots, "Missing canonical execution root")
    root = roots[-1]
    header = _record_header(root)
    require(header["schema_version"] == 1, "Invalid V1 execution root")
    remaining = directory.relative_to(root).parts
    while remaining and remaining[0] == "children":
        require(len(remaining) >= 2, "Incomplete child execution boundary")
        child_id = remaining[1]
        try:
            require(str(uuid.UUID(child_id)) == child_id, "Invalid child directory ID")
        except (ValueError, TypeError, AttributeError) as exc:
            raise StateError("Invalid child directory ID") from exc
        parent = root
        _private_record_directory(root / "children")
        root = root / "children" / child_id
        header = _record_header(root)
        require(header["schema_version"] == 2 and header["execution_id"] == child_id
                and type(header.get("lineage")) is dict
                and header["lineage"].get("parent_execution_id") == _record_header(parent)["execution_id"]
                and type(header["lineage"].get("parent_checkpoint")) is dict
                and header["lineage"]["parent_checkpoint"].get("path") == str(parent / "checkpoint.json"),
                "Inconsistent child execution boundary")
        remaining = remaining[2:]
    return root


def _record_root(directory):
    directory = _canonical_directory(directory)
    roots = [p for p in (directory, *directory.parents) if p.name.startswith("straight-batch-")]
    if roots:
        root = roots[-1]
        # V1 writes its approved inputs before the initial checkpoint exists.
        if not os.path.lexists(root / "checkpoint.json"):
            require("children" not in directory.relative_to(root).parts, "Incomplete child execution")
            return root
        return resolve_execution_record(directory)
    # Legacy standalone V1 Store directories are supported outside batch layouts.
    candidates = [p for p in (directory, *directory.parents) if os.path.lexists(p / "checkpoint.json")]
    if candidates:
        root = candidates[-1]
        require(_record_header(root)["schema_version"] == 1, "Noncanonical V2 execution")
        return root
    return directory


@contextmanager
def _lock_record_directory(root):
    """Low-level lock shared by established records and exclusive new directories."""
    fd = os.open(root, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StateError("Execution record is being updated") from exc
        yield root
    finally:
        os.close(fd)


@contextmanager
def parent_record_lock(directory, *, lock=None):
    """Lock the owning record. V2 requires the matching repository lock first.

    Legacy V1 storage writes may omit the repository capability.
    """
    root = _record_root(directory)
    checkpoint = root / "checkpoint.json"
    header = _record_header(root) if os.path.lexists(checkpoint) else None
    if header is not None and (header["schema_version"] == 2 or lock is not None):
        require_repository_lock(lock, header["repository"]["common_dir"])
    elif lock is not None:
        require(False, "Cannot validate lock against an uninitialized record")
    with _lock_record_directory(root):
        # Recheck the boundary after acquiring its lock.
        require(_record_root(directory) == root, "Execution record boundary changed")
        if header is not None and (header["schema_version"] == 2 or lock is not None):
            current = _record_header(root)
            require_repository_lock(lock, current["repository"]["common_dir"])
        yield root


def require_unclaimed(root):
    # Presence alone seals the record, including malformed files and dangling links.
    controls = CONTROL_NAMES - {"checkpoint.json"}
    require(not any(p.name.casefold() in controls for p in root.iterdir()),
            "Claimed parent is immutable")
    prefixes = (*CONTROL_PREFIXES, ".child-checkpoint-", ".child-update-", ".child-evidence-", ".checkpoint-")
    require(not any(p.name.casefold().startswith(prefixes) for p in root.iterdir()),
            "Unresolved execution record staging")


def _require_v1_writer(root):
    checkpoint = root / "checkpoint.json"
    if os.path.lexists(checkpoint):
        require(_record_header(root)["schema_version"] == 1, "Use the locked V2 storage interface")


def _ordinary_name(name):
    require(Path(name).name == name and name.casefold() not in CONTROL_NAMES | {"children"}
            and not name.casefold().startswith(RESERVED_PREFIXES), "Reserved recovery control filename")


def atomic_write(path, data):
    """Write ordinary data only when its parent record is not claimed."""
    path = Path(path)
    _ordinary_name(path.name)
    with parent_record_lock(path.parent) as root:
        _require_v1_writer(root)
        require_unclaimed(root)
        _atomic_write(path, data)


def sync_evidence_tree(directory, boundary):
    """Flush retained runner and verification evidence before referencing it."""
    directory = Path(directory).resolve(strict=True)
    require(directory.is_relative_to(Path(boundary).resolve(strict=True)), "Evidence outside execution directory")
    inventory = []
    for root, dirs, files in os.walk(directory, topdown=False, followlinks=False):
        for name in files + dirs:
            require(not (Path(root) / name).is_symlink(), "Symlink in evidence tree")
        for name in files:
            fd = os.open(Path(root) / name, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            inventory.append(ref(Path(root) / name))
        sync_dir(root)
    return sorted(inventory, key=lambda item: item["path"])


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def load(path):
    """Load and validate without creating files or touching the target."""
    try:
        return validate(contracts.parse_json(Path(path).read_text(encoding="utf-8")))
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as exc:
        raise StateError(f"Invalid checkpoint: {exc}") from exc


def inspect(path):
    try:
        state = load(path)
    except StateError as exc:
        return {"classification": "INVALID", "error": str(exc)}
    statuses = [t["status"] for t in state["tasks"]]
    if any(s in {"RUNNING", "UNKNOWN"} for s in statuses):
        kind = "UNKNOWN_TASK_OUTCOME"
    elif state["status"] == "COMPLETE":
        kind = "COMPLETED"
    elif state["status"] == "INTERRUPTED" or "INTERRUPTED" in statuses:
        kind = "INTERRUPTED"
    elif state["status"] == "STOPPED":
        kind = "STOPPED"
    else:
        kind = "INCOMPLETE"
    return {"classification": kind, "state": state}


_LOCK_SEAL = object()


class _RepositoryLock:
    """Process-local ownership capability, valid only inside repository_lock."""
    def __init__(self, seal, common_dir, fd):
        require(seal is _LOCK_SEAL, "Invalid repository lock owner")
        self._common_dir = Path(common_dir).resolve(strict=True)
        self._fd = fd
        self._pid = os.getpid()
        self._active = True

    def _check(self, common_dir):
        require(self._active and self._pid == os.getpid(), "Repository lock is no longer owned")
        path = Path(common_dir).resolve(strict=True)
        require(path == self._common_dir, "Repository lock belongs to another directory")
        held, current = os.fstat(self._fd), path.stat()
        require((held.st_dev, held.st_ino) == (current.st_dev, current.st_ino),
                "Repository lock directory changed")

    def _release(self):
        self._active = False


def require_repository_lock(lock, common_dir):
    """Check an existing ownership context without acquiring another lock."""
    require(type(lock) is _RepositoryLock, "Invalid repository lock owner")
    lock._check(common_dir)


@contextmanager
def repository_lock(common_dir):
    """Yield a process-local ownership capability for a cooperative Git lock."""
    fd = os.open(common_dir, os.O_RDONLY)
    owner = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StateError("Another Straight execution holds the repository lock") from exc
        owner = _RepositoryLock(_LOCK_SEAL, common_dir, fd)
        yield owner
    finally:
        if owner is not None:
            owner._release()
        os.close(fd)


def new_state(batch, manifest, prompts, git):
    safe_origin(git)
    stamp = now()
    repo = {k: deepcopy(git[k]) for k in ("root", "git_dir", "common_dir", "identity")}
    repo["origin_digest"] = digest(encode([git["origin"], git["origin_config"]]))
    order = [t["task_id"] for t in batch["tasks"]]
    state = dict(schema_version=1, execution_id=str(uuid.uuid4()), batch_id=batch["batch_id"],
                 manifest=manifest, prompts=prompts, task_order=order, model=batch["model"],
                 reasoning_effort=batch["reasoning_effort"], repository=repo,
                 expected_branch=batch["expected_branch"], initial_head=git["head"],
                 last_verified_head=git["head"], last_git=git_record(git), current_task_id=None,
                 tasks=[dict(task_id=t, status="NOT_STARTED", generated_prompt=None, decision=None) for t in order],
                 status="ACTIVE", stop_phase=None, stop_reasons=[], created_at=stamp, updated_at=stamp, revision=1)
    return validate(state)


def transition(state, task_id, status):
    updated = deepcopy(state)
    task = next((t for t in updated["tasks"] if t["task_id"] == task_id), None)
    require(task is not None and status in TRANSITIONS[task["status"]], "Invalid task transition")
    task["status"] = status
    updated["current_task_id"] = task_id
    return updated


class Store:
    """One writer per execution, under the repository lock."""
    def __init__(self, directory):
        self.directory = private_dir(directory)
        self.path = self.directory / "checkpoint.json"

    def save(self, state):
        with parent_record_lock(self.directory) as root:
            require(root == self.directory.resolve(), "Checkpoint must be at the record root")
            _require_v1_writer(root)
            require_unclaimed(root)
            return self._save(state)

    def _save(self, state):
        updated = deepcopy(state)
        if self.path.exists():
            previous = load(self.path)
            require(updated["execution_id"] == previous["execution_id"]
                    and updated["revision"] == previous["revision"], "Stale checkpoint revision")
            require(len(previous["tasks"]) == len(updated["tasks"]), "Task count changed")
            for old, new in zip(previous["tasks"], updated["tasks"]):
                require(old["task_id"] == new["task_id"] and
                        (old["status"] == new["status"] or new["status"] in TRANSITIONS[old["status"]]),
                        "Invalid persisted transition")
                if old["status"] not in {"NOT_STARTED", "RUNNING"}:
                    require(old == new, "Terminal task evidence cannot change")
                for key in ("generated_prompt", "decision"):
                    if old[key] is not None:
                        require(old[key] == new[key], "Recorded task evidence cannot change")
            require(previous["status"] == "ACTIVE", "Terminal checkpoint cannot be changed")
            for key in ("schema_version", "batch_id", "manifest", "prompts", "task_order", "model",
                        "reasoning_effort", "repository", "expected_branch", "initial_head", "created_at"):
                require(previous[key] == updated[key], "Immutable checkpoint field changed")
            updated["revision"] += 1
            updated["updated_at"] = now()
        else:
            require(updated["revision"] == 1 and updated["status"] == "ACTIVE"
                    and all(t["status"] == "NOT_STARTED" for t in updated["tasks"]), "Invalid initial checkpoint")
        validate(updated)
        _atomic_write(self.path, encode(updated))
        return updated

    def evidence(self, name, value):
        _ordinary_name(name)
        path = self.directory / name
        with parent_record_lock(self.directory) as root:
            _require_v1_writer(root)
            require_unclaimed(root)
            require(not os.path.lexists(path), "Evidence already exists")
            _atomic_write(path, encode(value))
            return ref(path)
