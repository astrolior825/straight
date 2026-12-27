"""Read-only Git state and scope verification for one task.

These checks do not establish semantic correctness or accept an implementation.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import subprocess


class GitError(ValueError):
    """Git inspection failed or returned ambiguous data."""


@dataclass(frozen=True)
class Change:
    status: str
    path: str
    old_path: str | None = None

    @property
    def paths(self) -> tuple[str, ...]:
        return (self.old_path, self.path) if self.old_path is not None else (self.path,)


@dataclass(frozen=True)
class GitState:
    root: Path | None = None
    git_dir: Path | None = None
    common_dir: Path | None = None
    identity: tuple = ()
    branch: str | None = None
    head: str | None = None
    origin: tuple[str, ...] = ()
    origin_config: tuple[str, ...] = ()
    detached: bool = False
    operations: tuple[str, ...] = ()
    staged: tuple[Change, ...] = ()
    unstaged: tuple[Change, ...] = ()
    untracked: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreVerification:
    state: GitState
    scope: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.reasons


@dataclass(frozen=True)
class PostVerification:
    state: GitState
    commits: tuple[str, ...]
    changes: tuple[Change, ...]
    reasons: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """Git and scope checks only."""
        return not self.reasons


def _git(root: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> bytes:
    # Ignore Git environment overrides that could redirect inspection.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    try:
        p = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), *args], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                           timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]}: {exc}") from exc
    if p.returncode not in allowed:
        raise GitError(f"git {args[0]} exited {p.returncode}: {os.fsdecode(p.stderr).strip()}")
    return p.stdout


def _line(data: bytes) -> str:
    if not data.endswith(b"\n"):
        raise GitError("Incomplete Git line output")
    return os.fsdecode(data[:-1])


def _records(data: bytes) -> list[bytes]:
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise GitError("Incomplete NUL-delimited Git output")
    return data[:-1].split(b"\0")


def _oid(value: str) -> str:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        raise GitError("Invalid Git object ID")
    return value


def _path(raw: bytes) -> str:
    value = os.fsdecode(raw)
    parts = value.split("/")
    if not value or any(p in ("", ".", "..") for p in parts) or "\\" in value:
        raise GitError(f"Unsafe Git path: {value!r}")
    return value


def _status(root: Path) -> tuple[tuple[Change, ...], tuple[Change, ...], tuple[str, ...]]:
    records = _records(_git(root, "status", "--porcelain=v2", "-z", "--untracked-files=all",
                            "--ignore-submodules=none", "--renames"))
    staged, unstaged, untracked = [], [], []
    i = 0
    while i < len(records):
        record = records[i]
        i += 1
        if record.startswith(b"? "):
            untracked.append(_path(record[2:]))
            continue
        if record.startswith(b"u "):
            raise GitError("Unmerged index entries")
        if record.startswith(b"1 "):
            fields = record.split(b" ", 8)
            if len(fields) != 9:
                raise GitError("Incomplete ordinary status record")
            old = None
        elif record.startswith(b"2 "):
            fields = record.split(b" ", 9)
            if len(fields) != 10 or i >= len(records):
                raise GitError("Incomplete rename status record")
            old = _path(records[i])
            i += 1
        else:
            raise GitError("Unexpected Git status record")
        xy, sub = fields[1:3]
        if len(xy) != 2 or sub != b"N...":
            raise GitError("Unrecognized status or changed submodule")
        if any(mode in (b"120000", b"160000") for mode in fields[3:6]):
            raise GitError("Changed symlink or submodule requires manual review")
        path = _path(fields[-1])
        for code, collection in ((xy[0:1], staged), (xy[1:2], unstaged)):
            if code != b".":
                if code not in (b"M", b"A", b"D", b"R", b"C", b"T"):
                    raise GitError("Unsupported Git change status")
                collection.append(Change(code.decode("ascii"), path, old))
    return tuple(staged), tuple(unstaged), tuple(untracked)


def inspect_git(directory: Path | str) -> GitState:
    """Capture Git state. Errors make the snapshot unusable for verification."""
    try:
        directory = Path(directory).resolve(strict=True)
        root = Path(_line(_git(directory, "rev-parse", "--show-toplevel"))).resolve(strict=True)
        git_dir = Path(_line(_git(root, "rev-parse", "--absolute-git-dir"))).resolve(strict=True)
        common = Path(_line(_git(root, "rev-parse", "--path-format=absolute",
                                 "--git-common-dir"))).resolve(strict=True)
        identity = tuple((p.stat().st_dev, p.stat().st_ino) for p in (root, git_dir, common))
        ref = _git(root, "symbolic-ref", "-q", "HEAD", allowed=(0, 1))
        branch = _line(ref) if ref else None
        if branch is not None:
            if not branch.startswith("refs/heads/"):
                raise GitError("HEAD does not reference a local branch")
            branch = branch.removeprefix("refs/heads/")
        head = _oid(_line(_git(root, "rev-parse", "--verify", "HEAD^{commit}")))
        config = tuple(os.fsdecode(x) for x in _records(_git(
            root, "config", "--null", "--get-regexp", r"^remote\.origin\.", allowed=(0, 1))))
        urls = ()
        if config:
            urls = tuple(os.fsdecode(x) for x in _git(root, "remote", "get-url", "--all", "origin").splitlines())
            push = tuple(os.fsdecode(x) for x in _git(root, "remote", "get-url", "--push", "--all", "origin").splitlines())
            if not urls or not push:
                raise GitError("Incomplete origin configuration")
            urls = tuple("fetch:" + u for u in urls) + tuple("push:" + u for u in push)
        operations = tuple(name for name in (
            "MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD",
            "REVERT_HEAD", "sequencer", "BISECT_LOG", "info/grafts",
        ) if (git_dir / name).exists() or (common / name).exists())
        if _line(_git(root, "rev-parse", "--is-shallow-repository")) != "false":
            raise GitError("Shallow repository cannot provide complete history")
        flags = _records(_git(root, "ls-files", "-v", "-z"))
        if any(not entry.startswith(b"H ") for entry in flags):
            raise GitError("Index contains hidden, sparse, or unmerged entries")
        staged, unstaged, untracked = _status(root)
        return GitState(root, git_dir, common, identity, branch, head, urls, config,
                        branch is None, operations, staged, unstaged, untracked)
    except (GitError, OSError, RuntimeError, ValueError) as exc:
        return GitState(errors=(str(exc),))


def _safe_path(value: str, state: GitState) -> tuple[str, ...]:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise GitError(f"Invalid scope or changed path: {value!r}")
    parts = value.split("/")
    if any(p in ("", ".", "..") for p in parts) or PurePosixPath(value).is_absolute():
        raise GitError(f"Unsafe repository-relative path: {value!r}")
    if any(p.casefold() in (".git", ".straight-runtime") for p in parts):
        raise GitError(f"Protected path: {value!r}")
    if state.root is None:
        raise GitError("Missing repository root")
    path = state.root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise GitError(f"Symlink in path: {value!r}")
    resolved = path.resolve()
    if not resolved.is_relative_to(state.root):
        raise GitError(f"Path escapes repository: {value!r}")
    for protected in (state.git_dir, state.common_dir, state.root / ".straight-runtime"):
        if protected and (resolved.is_relative_to(protected) or protected.is_relative_to(resolved)):
            raise GitError(f"Path overlaps protected metadata: {value!r}")
    return tuple(parts)


def _in_scope(path: str, scope: tuple[str, ...]) -> bool:
    parts = PurePosixPath(path).parts
    return any(parts[:len(PurePosixPath(s).parts)] == PurePosixPath(s).parts for s in scope)


def verify_pre(directory: Path | str, *, expected_branch: str, expected_head: str,
               allowed_scope: list[str] | tuple[str, ...]) -> PreVerification:
    """Verify a clean starting point and safe, non-root scope entries."""
    state = inspect_git(directory)
    reasons = list(state.errors)
    if not isinstance(allowed_scope, (list, tuple)):
        return PreVerification(state, (), tuple(reasons + ["Allowed scope must be a list or tuple"]))
    scope = tuple(allowed_scope)
    try:
        requested = Path(directory).resolve(strict=True)
        if state.root != requested:
            reasons.append("Approved directory is not the repository root")
        if state.branch != expected_branch or state.detached:
            reasons.append("Branch mismatch or detached HEAD")
        if state.head != expected_head:
            reasons.append("HEAD mismatch")
        if state.staged or state.unstaged or state.untracked:
            reasons.append("Working tree or index is dirty")
        if state.operations:
            reasons.append("Unfinished Git operation: " + ", ".join(state.operations))
        if not scope:
            reasons.append("Allowed scope is empty")
        for path in scope:
            _safe_path(path, state)
    except (GitError, OSError, RuntimeError, TypeError) as exc:
        reasons.append(str(exc))
    return PreVerification(state, scope, tuple(reasons))


def _commit_changes(root: Path, parent: str | None, commit: str) -> tuple[Change, ...]:
    args = ["diff-tree", "--no-commit-id", "--raw", "-z", "-r", "-M", "--no-abbrev",
            "--no-ext-diff", "--no-textconv", "--ignore-submodules=none"]
    args += [parent, commit] if parent else ["--root", commit]
    records = _records(_git(root, *args))
    changes = []
    i = 0
    while i < len(records):
        header = records[i].split()
        i += 1
        if len(header) != 5 or not header[0].startswith(b":") or i >= len(records):
            raise GitError("Incomplete commit diff")
        modes = (header[0][1:], header[1])
        if any(mode in (b"120000", b"160000") for mode in modes):
            raise GitError("Committed symlink or submodule change requires manual review")
        status = header[4][:1]
        if status not in (b"A", b"M", b"D", b"R", b"C", b"T"):
            raise GitError("Unsupported committed change")
        first = _path(records[i])
        i += 1
        if status in (b"R", b"C"):
            if i >= len(records):
                raise GitError("Incomplete committed rename")
            changes.append(Change(status.decode(), _path(records[i]), first))
            i += 1
        else:
            changes.append(Change(status.decode(), first))
    return tuple(changes)


def verify_post(pre: PreVerification) -> PostVerification:
    """Compare against a verified starting snapshot and inspect every new commit."""
    reasons = []
    changes = []
    commits = ()
    if not pre.ok or pre.state.root is None:
        return PostVerification(GitState(), (), (), ("Pre-execution verification failed",))
    before = pre.state
    state = inspect_git(before.root)
    reasons.extend(state.errors)
    if state.errors:
        return PostVerification(state, (), (), tuple(reasons))
    if (state.root, state.git_dir, state.common_dir, state.identity) != (
            before.root, before.git_dir, before.common_dir, before.identity):
        reasons.append("Repository identity changed")
    if state.branch != before.branch or state.detached:
        reasons.append("Branch changed or HEAD detached")
    if (state.origin, state.origin_config) != (before.origin, before.origin_config):
        reasons.append("Origin configuration changed")
    if state.operations:
        reasons.append("Unfinished Git operation: " + ", ".join(state.operations))
    if reasons:
        return PostVerification(state, (), (), tuple(reasons))
    try:
        if state.head != before.head:
            # Exit 1 means not an ancestor. Other failures remain inspection errors.
            try:
                _git(state.root, "merge-base", "--is-ancestor", before.head, state.head)
            except GitError as exc:
                raise GitError(f"HEAD ancestry could not be established: {exc}") from exc
            lines = _git(state.root, "rev-list", "--reverse", "--topo-order",
                         f"{before.head}..{state.head}").splitlines()
            commits = tuple(_oid(os.fsdecode(line)) for line in lines)
            if not commits:
                raise GitError("Changed HEAD has no inspectable commits")
            for commit in commits:
                parents = _line(_git(state.root, "rev-list", "--parents", "-n", "1", commit)).split()
                if not parents or parents[0] != commit:
                    raise GitError("Incomplete commit ancestry")
                for parent in parents[1:] or [None]:
                    changes.extend(_commit_changes(state.root, _oid(parent) if parent else None, commit))
        changes.extend(state.staged)
        changes.extend(state.unstaged)
        changes.extend(Change("?", path) for path in state.untracked)
        for path in pre.scope:
            _safe_path(path, state)
        for change in changes:
            for path in change.paths:
                _safe_path(path, state)
                if not _in_scope(path, pre.scope):
                    reasons.append(f"Change outside approved scope: {path!r}")
    except (GitError, OSError, RuntimeError) as exc:
        reasons.append(str(exc))
    return PostVerification(state, commits, tuple(changes), tuple(reasons))


def worktree_fingerprint(root: Path) -> str:
    """Hash visible worktree contents and index entries for command side-effect checks.

    Ignored untracked files are intentionally excluded. Submodules and special
    files cannot be fingerprinted safely and require manual review.
    """
    import hashlib
    import stat

    root = root.resolve(strict=True)
    index = _git(root, "ls-files", "--stage", "-z")
    for entry in _records(index):
        if entry.startswith(b"160000 "):
            raise GitError("Cannot fingerprint submodules")
    paths = set(_records(_git(root, "ls-files", "--cached", "--others",
                              "--exclude-standard", "-z")))
    paths.update(_records(_git(root, "ls-tree", "-r", "--name-only", "-z", "HEAD")))
    digest = hashlib.sha256(index)
    for raw in sorted(paths):
        name = _path(raw)
        path = root
        for part in name.split("/")[:-1]:
            path = path / part
            if path.is_symlink():
                raise GitError(f"Cannot fingerprint symlink ancestor: {name!r}")
        path = root / name
        digest.update(len(raw).to_bytes(8, "big") + raw)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            digest.update(b"missing")
            continue
        digest.update(str(stat.S_IFMT(mode) | stat.S_IMODE(mode)).encode() + b"\0")
        if stat.S_ISLNK(mode):
            data = os.fsencode(os.readlink(path))
            digest.update(len(data).to_bytes(8, "big") + data)
        elif stat.S_ISREG(mode):
            content = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    content.update(chunk)
            digest.update(content.digest())
        else:
            raise GitError(f"Cannot fingerprint special file or directory: {name!r}")
    return digest.hexdigest()
