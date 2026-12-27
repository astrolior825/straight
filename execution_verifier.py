"""Single-task execution gate. A passing gate is not Main PM acceptance."""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time

import contracts
import git_verifier
import runner


_FAILURES = (
    ("authentication", r"authentication (?:failed|required|error)|not (?:logged|signed) in|unauthorized|invalid (?:api key|token)|\b401\b"),
    ("usage_limit", r"usage limit|rate limit|too many requests|\b429\b|quota exceeded"),
    ("network", r"network (?:error|failure|failed)|connection (?:refused|reset|timed out)|failed to (?:connect|fetch)|dns (?:error|failure)"),
    ("approval", r"approval (?:required|denied|requested)|requires? (?:user )?approval"),
)
_MCP_START = re.compile(r'MCP server startup failed server_name="([^"]+)" error=(.+)')
_MCP_SHUTDOWN = "failed to initialize MCP client during shutdown: MCP startup failed: "
_FAILURE_WORD = re.compile(r"\b(?:failed|failure|error|fatal|unavailable|timeout|timed out|denied|disconnect(?:ed|ion)?)\b", re.I)
_ITEM_TYPES = {"agent_message", "reasoning", "command_execution", "file_change",
               "mcp_tool_call", "web_search", "todo_list", "error"}


def _failure_kind(text: str) -> str | None:
    for kind, pattern in _FAILURES:
        if re.search(pattern, text, re.I):
            return kind
    return None


def _integration_names(names) -> frozenset[str]:
    if not isinstance(names, (list, tuple, set, frozenset)):
        raise ValueError("required_mcp must be a collection of server names")
    if any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", n) for n in names):
        raise ValueError("Invalid required MCP server name")
    if len(set(names)) != len(names):
        raise ValueError("Duplicate required MCP server name")
    return frozenset(names)


def _stderr_findings(text: str, required: frozenset[str]) -> tuple[list, list]:
    """Classify observed CLI log messages without treating all warnings as fatal."""
    warnings, failures = [], []
    named = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _MCP_START.search(line)
        if match:
            server, error = match.groups()
            named[error] = server
            entry = {"source": "stderr", "message": line, "server": server}
            if server in required:
                failures.append({**entry, "kind": "required_mcp"})
            else:
                warnings.append({**entry, "kind": "unrelated_mcp_startup"})
            continue
        if _MCP_SHUTDOWN in line:
            error = line.split(_MCP_SHUTDOWN, 1)[1]
            server = named.get(error)
            entry = {"source": "stderr", "message": line, "server": server}
            if server is None:
                failures.append({**entry, "kind": "ambiguous_integration"})
            elif server in required:
                failures.append({**entry, "kind": "required_mcp"})
            else:
                warnings.append({**entry, "kind": "unrelated_mcp_shutdown"})
            continue
        kind = _failure_kind(line)
        if kind:
            failures.append({"source": "stderr", "kind": kind, "message": line})
        elif re.search(r"\bMCP\b", line, re.I) and _FAILURE_WORD.search(line):
            failures.append({"source": "stderr", "kind": "ambiguous_integration", "message": line})
        elif _FAILURE_WORD.search(line) or not re.search(r"\b(?:WARN|INFO|DEBUG|TRACE)\b", line):
            failures.append({"source": "stderr", "kind": "ambiguous_failure", "message": line})
        else:
            warnings.append({"source": "stderr", "kind": "nonblocking_log", "message": line})
    return warnings, failures


def inspect_events(path: Path, required: frozenset[str]) -> tuple[list, list]:
    """Inspect Codex exec JSONL events and require one complete turn."""
    warnings, failures = [], []
    raw = path.read_bytes()
    if not raw or not raw.endswith(b"\n"):
        failures.append({"source": "jsonl", "kind": "incomplete_stream"})
    thread = started = terminal = False
    successful_mcp = set()
    for number, line in enumerate(raw.splitlines(), 1):
        try:
            event = contracts.parse_json(line.decode("utf-8"))
            if not isinstance(event, dict):
                raise ValueError("event is not an object")
        except (ValueError, UnicodeError):
            failures.append({"source": "jsonl", "kind": "malformed_event", "line": number})
            continue
        kind = event.get("type")
        if terminal:
            failures.append({"source": "jsonl", "kind": "event_after_terminal", "line": number})
        if kind == "thread.started":
            if thread or started:
                failures.append({"source": "jsonl", "kind": "invalid_event_order"})
            thread = True
        elif kind == "turn.started":
            if not thread or started:
                failures.append({"source": "jsonl", "kind": "invalid_event_order"})
            started = True
        elif kind == "turn.completed":
            if not started or terminal:
                failures.append({"source": "jsonl", "kind": "invalid_terminal"})
            terminal = True
        elif kind in ("turn.failed", "error"):
            message = json.dumps(event, ensure_ascii=False)
            failures.append({"source": "jsonl", "kind": _failure_kind(message) or "failed_event",
                             "message": message})
            if kind == "turn.failed":
                terminal = True
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not started or not isinstance(item, dict) or item.get("type") not in _ITEM_TYPES:
                failures.append({"source": "jsonl", "kind": "unknown_item", "line": number})
                continue
            item_type = item["type"]
            status = item.get("status")
            tool_result = item.get("result")
            tool_error = (item_type == "mcp_tool_call" and isinstance(tool_result, dict)
                          and tool_result.get("isError") is True)
            failed = (item_type == "error" or status in ("failed", "declined")
                      or bool(item.get("error")) or tool_error
                      or (item_type == "command_execution"
                          and type(item.get("exit_code")) is int and item["exit_code"] != 0))
            if failed:
                message = json.dumps(item, ensure_ascii=False)
                category = ("required_mcp" if item_type == "mcp_tool_call"
                            and item.get("server") in required else
                            "integration_failure" if item_type == "mcp_tool_call" else "failed_item")
                failures.append({"source": "jsonl", "kind": _failure_kind(message) or category,
                                 "message": message})
            elif kind == "item.completed" and status not in (None, "completed"):
                failures.append({"source": "jsonl", "kind": "ambiguous_item", "line": number})
            elif kind == "item.completed" and item_type == "mcp_tool_call":
                if (status == "completed" and isinstance(item.get("server"), str)
                        and isinstance(tool_result, dict) and isinstance(tool_result.get("content"), list)):
                    successful_mcp.add(item["server"])
                else:
                    failures.append({"source": "jsonl", "kind": "ambiguous_integration", "line": number})
            elif kind == "item.completed" and item_type == "command_execution":
                if status != "completed" or type(item.get("exit_code")) is not int:
                    failures.append({"source": "jsonl", "kind": "ambiguous_command", "line": number})
        else:
            failures.append({"source": "jsonl", "kind": "unknown_event", "line": number})
    if not (thread and started and terminal):
        failures.append({"source": "jsonl", "kind": "missing_terminal_or_start"})
    for name in sorted(required - successful_mcp):
        failures.append({"source": "jsonl", "kind": "required_mcp_unverified", "server": name})
    return warnings, failures


def inspect_execution(evidence: dict, batch: dict, task_id: str,
                      required: frozenset[str]) -> dict:
    warnings, failures = [], []
    result = None
    directory = Path(evidence["evidence_directory"]).resolve(strict=True)
    for key, filename in (("events_file", "events.jsonl"), ("stderr_file", "stderr.log"),
                          ("result_file", "result.json")):
        if Path(evidence[key]).resolve() != directory / filename:
            raise ValueError("Execution evidence paths do not match the run directory")
    if evidence.get("batch_id") != batch["batch_id"] or evidence.get("task_id") != task_id:
        failures.append({"kind": "execution_identity_mismatch"})
    if (evidence.get("requested_model") != batch["model"] or
            evidence.get("requested_reasoning_effort") != batch["reasoning_effort"]):
        failures.append({"kind": "execution_configuration_mismatch"})
    try:
        saved = contracts.parse_json((Path(evidence["evidence_directory"]) / "evidence.json").read_text(encoding="utf-8"))
        if saved != evidence:
            failures.append({"kind": "execution_metadata_mismatch"})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        failures.append({"kind": "unreadable_execution_metadata", "message": str(exc)})
    if evidence.get("malformed_event_lines") != 0:
        failures.append({"kind": "reported_malformed_events"})
    if (type(evidence.get("exit_code")) is not int or evidence["exit_code"] != 0
            or evidence.get("execution_error") is not None or evidence.get("interrupted") is not False
            or evidence.get("process_succeeded") is not True):
        failures.append({"kind": "execution_failed", "message": str(evidence.get("execution_error"))})
    try:
        result = contracts.validate_result(
            contracts.parse_json(Path(evidence["result_file"]).read_text(encoding="utf-8")), task_id)
        if evidence.get("result_valid") is not True or evidence.get("reported_result") != result:
            failures.append({"kind": "result_evidence_mismatch"})
        if result["status"] != "COMPLETE" or result["pm_review_required"]:
            failures.append({"kind": "reported_task_" + result["status"].lower()})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        failures.append({"kind": "invalid_result", "message": str(exc)})
    try:
        w, f = inspect_events(Path(evidence["events_file"]), required)
        warnings.extend(w)
        failures.extend(f)
        stderr = Path(evidence["stderr_file"]).read_text(encoding="utf-8")
        w, f = _stderr_findings(stderr, required)
        warnings.extend(w)
        failures.extend(f)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        failures.append({"kind": "unreadable_execution_log", "message": str(exc)})
    return {"result": result, "warnings": warnings, "failures": failures}


def _reported_git_matches(result: dict, post: git_verifier.PostVerification) -> list[str]:
    reasons = []
    if result["git"]["branch"] != post.state.branch or result["git"]["head"] != post.state.head:
        reasons.append("Reported Git branch or HEAD differs from observed state")
    reported = set()
    for value in result["changed_files"]:
        # Accept leading ./ only. Preserve case and compare both rename paths.
        while value.startswith("./"):
            value = value[2:]
        if not value or "\\" in value or any(p in ("", ".", "..") for p in value.split("/")):
            reasons.append("Unsafe reported changed path")
            continue
        if value in reported:
            reasons.append("Duplicate reported changed path")
        reported.add(value)
    observed = {path for change in post.changes for path in change.paths}
    if reported != observed:
        reasons.append("Reported changed files differ from observed paths")
    return reasons


def _command(argv: list[str], root: Path, directory: Path, index: int, timeout: float) -> dict:
    stdout = directory / f"{index:03d}.stdout"
    stderr = directory / f"{index:03d}.stderr"
    started = time.monotonic()
    code, error = None, None
    with runner._private_file(stdout) as out, runner._private_file(stderr) as err:
        try:
            process = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=err, start_new_session=True)
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                error = "Verification command timed out"
                runner._stop_process_group(process)
                code = process.returncode
            except BaseException:
                runner._stop_process_group(process)
                raise
        except OSError as exc:
            error = str(exc)
    return {"argv": argv, "exit_code": code, "error": error,
            "elapsed_seconds": time.monotonic() - started,
            "stdout_file": str(stdout), "stderr_file": str(stderr)}


def _plain(value):
    if dataclasses.is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (tuple, list)):
        return [_plain(x) for x in value]
    return value


def verify_task(batch: dict, task_id: str, *, manifest_directory: Path,
                required_mcp=(), timeout_seconds: float = 900,
                verification_timeout: float = 300, evidence_root: Path | None = None,
                executable: str = runner.CODEX, capabilities=None) -> dict:
    """Execute and verify exactly one approved task. Never launches a successor.

    Required MCP servers must have a successful tool-call event in this turn.
    Evidence is stored outside the target repository.
    """
    decision = {
        "batch_id": batch.get("batch_id") if isinstance(batch, dict) else None,
        "task_id": task_id, "pre_git": None, "execution_evidence": None,
        "reported_result": None, "post_git": None, "verification_commands": [],
        "final_git": None, "execution_warnings": [], "execution_failures": [],
        "integration_warnings": [], "integration_failures": [],
        "stop_reasons": [], "implementation_verified": False, "can_proceed": False,
    }
    reasons = decision["stop_reasons"]
    pre = None
    launched = False
    post = None
    try:
        contracts.validate_batch(batch)
        if not any(t["task_id"] == task_id for t in batch["tasks"]):
            raise ValueError("Selected task is not in the batch")
        required = _integration_names(required_mcp)
        for timeout in (timeout_seconds, verification_timeout):
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("Timeouts must be finite and positive")
        pre = git_verifier.verify_pre(batch["project_directory"], expected_branch=batch["expected_branch"],
                                      expected_head=batch["initial_head"], allowed_scope=batch["allowed_scope"])
        decision["pre_git"] = {**_plain(pre), "ok": pre.ok}
        if not pre.ok:
            reasons.extend(pre.reasons)
            return decision
        root = pre.state.root
        base = (evidence_root or Path(tempfile.gettempdir())).resolve()
        if base.is_relative_to(root):
            raise ValueError("Evidence root must be outside the target repository")
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix="straight-verify-", dir=base))
        decision["execution_evidence"] = {"directory": str(run_dir)}
        launched = True
        try:
            evidence = runner.run_task(batch, task_id, manifest_directory=manifest_directory,
                                       timeout_seconds=timeout_seconds, evidence_root=run_dir,
                                       executable=executable, capabilities=capabilities)
            if not Path(evidence["evidence_directory"]).resolve(strict=True).is_relative_to(run_dir):
                raise ValueError("Execution evidence is outside the current run")
            decision["execution_evidence"] = {
                "directory": evidence["evidence_directory"],
                "metadata_file": str(Path(evidence["evidence_directory"]) / "evidence.json"),
            }
            inspected = inspect_execution(evidence, batch, task_id, required)
            decision["reported_result"] = inspected["result"]
            decision["execution_warnings"] = inspected["warnings"]
            decision["execution_failures"] = inspected["failures"]
            decision["integration_warnings"] = [w for w in inspected["warnings"] if "mcp" in w["kind"]]
            decision["integration_failures"] = [f for f in inspected["failures"]
                                                if "mcp" in f["kind"] or "integration" in f["kind"]]
            reasons.extend(f"Execution evidence: {f['kind']}" for f in inspected["failures"])
        except Exception as exc:
            reasons.append(f"Execution or evidence inspection failed: {exc}")
        post = git_verifier.verify_post(pre)
        decision["post_git"] = {**_plain(post), "ok": post.ok}
        decision["final_git"] = _plain(post.state)
        reasons.extend(post.reasons)
        if decision["reported_result"] is not None and post.ok:
            reasons.extend(_reported_git_matches(decision["reported_result"], post))
        if reasons:
            return decision
        if decision["reported_result"] is None:
            reasons.append("Missing validated result")
            return decision

        fingerprint = git_verifier.worktree_fingerprint(root)
        command_dir = run_dir / "verification"
        command_dir.mkdir(mode=0o700)
        for index, argv in enumerate(batch["verification_commands"], 1):
            try:
                outcome = _command(argv, root, command_dir, index, verification_timeout)
                decision["verification_commands"].append(outcome)
            finally:
                final = git_verifier.verify_post(pre)
                decision["final_git"] = _plain(final.state)
                if not final.ok:
                    reasons.extend(final.reasons)
                if final != post or git_verifier.worktree_fingerprint(root) != fingerprint:
                    reasons.append("Verification command changed repository state or content")
            if outcome["error"] or outcome["exit_code"] != 0:
                reasons.append(f"Verification command {index} failed")
            if reasons:
                return decision
        verified = not reasons
        if contracts.must_stop(decision["reported_result"], task_id, independently_verified=verified):
            reasons.append("Final result contract gate stopped progression")
            return decision
        decision["implementation_verified"] = True
        decision["can_proceed"] = True
    except (Exception, KeyboardInterrupt) as exc:
        reasons.append(f"Verification stopped unexpectedly: {type(exc).__name__}: {exc}")
        if launched and pre is not None and post is None:
            try:
                post = git_verifier.verify_post(pre)
                decision["post_git"] = {**_plain(post), "ok": post.ok}
                decision["final_git"] = _plain(post.state)
                reasons.extend(post.reasons)
            except Exception as post_exc:
                reasons.append(f"Post-execution inspection failed: {post_exc}")
    return decision
