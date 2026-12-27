"""Execute one explicitly selected Codex task and retain local evidence.

A valid reported result is never independent implementation verification.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
from datetime import datetime, timezone

from contracts import ContractError, parse_json, validate_batch, validate_result


CODEX = "/opt/homebrew/bin/codex"
SCHEMA = Path(__file__).resolve().parent / "schemas" / "result.schema.json"


def load_capabilities(path: Path | None = None) -> dict[str, set[str]]:
    """Read the local Codex model catalog without contacting an API."""
    path = path or Path.home() / ".codex" / "models_cache.json"
    try:
        catalog = parse_json(path.read_text(encoding="utf-8"))
        return {
            model["slug"]: {level["effort"] for level in model["supported_reasoning_levels"]}
            for model in catalog["models"]
        }
    except (OSError, KeyError, TypeError, ContractError) as exc:
        raise ValueError(f"Cannot verify local model catalog: {exc}") from exc


def build_argv(executable: str, project: Path, model: str, effort: str,
               sandbox: str, output: Path, capabilities: dict[str, set[str]]) -> list[str]:
    """Build a shell-free command using only explicitly supported selections."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", model):
        raise ValueError("Invalid model identifier")
    if model not in capabilities or effort not in capabilities[model]:
        raise ValueError("Model or reasoning effort is absent from the local catalog")
    if sandbox not in {"read-only", "workspace-write"}:
        raise ValueError("Unsupported sandbox policy")
    if not executable or "\x00" in executable:
        raise ValueError("Invalid Codex executable")
    return [
        executable, "exec", "--json", "--output-schema", str(SCHEMA),
        "-o", str(output), "-m", model, "-c",
        "model_reasoning_effort=" + json.dumps(effort),
        "--sandbox", sandbox, "--cd", str(project), "-",
    ]


def _redact(argv: list[str]) -> list[str]:
    sensitive = re.compile(r"(?i)(token|password|secret|api[_-]?key|credential)")
    redacted = []
    hide_next = False
    for arg in argv:
        if hide_next:
            redacted.append("[REDACTED]")
            hide_next = False
        elif arg.startswith("-") and sensitive.search(arg.split("=", 1)[0]):
            if "=" in arg:
                redacted.append(arg.split("=", 1)[0] + "=[REDACTED]")
            else:
                redacted.append(arg)
                hide_next = True
        else:
            redacted.append(arg)
    return redacted


def _private_file(path: Path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _stop_process_group(process: subprocess.Popen) -> None:
    """Terminate the POSIX process group, including surviving children."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def _usage(path: Path) -> tuple[list[dict], int]:
    usage = []
    malformed = 0
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                event = parse_json(line)
                if not isinstance(event, dict):
                    raise ContractError("event must be an object")
            except ContractError:
                malformed += 1
                continue
            if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                usage.append(event["usage"])
    return usage, malformed


def run_task(batch: dict, task_id: str, *, manifest_directory: Path,
             sandbox: str = "workspace-write", timeout_seconds: float = 900,
             executable: str = CODEX, evidence_root: Path | None = None,
             capabilities: dict[str, set[str]] | None = None) -> dict:
    """Run exactly one task. Return evidence metadata, never acceptance.

    Relative prompt paths are resolved from the manifest directory. Evidence
    defaults to the ignored .straight-runtime directory in the target.
    """
    validate_batch(batch)
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("Timeout must be finite and positive")
    task = next((t for t in batch["tasks"] if t["task_id"] == task_id), None)
    if task is None:
        raise ValueError("Selected task is not in the batch")
    project = Path(batch["project_directory"]).resolve(strict=True)
    if not project.is_dir():
        raise ValueError("Project directory is not a directory")
    prompt_path = Path(task["prompt_file"])
    if not prompt_path.is_absolute():
        prompt_path = manifest_directory / prompt_path
    prompt = prompt_path.resolve(strict=True).read_bytes()
    if not prompt.strip():
        raise ValueError("Prompt is empty")
    capabilities = load_capabilities() if capabilities is None else capabilities
    root = (evidence_root or project / ".straight-runtime").resolve()
    if root.is_relative_to(project) and not root.is_relative_to(project / ".straight-runtime"):
        raise ValueError("Evidence inside the project must be under .straight-runtime")
    # Validate configuration before creating any evidence or launching a process.
    build_argv(executable, project, batch["model"], batch["reasoning_effort"], sandbox,
               root / "result.json", capabilities)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="task-", dir=root))
    result_path = directory / "result.json"
    argv = build_argv(executable, project, batch["model"], batch["reasoning_effort"],
                      sandbox, result_path, capabilities)
    events_path = directory / "events.jsonl"
    stderr_path = directory / "stderr.log"
    started = datetime.now(timezone.utc).isoformat()
    clock = time.monotonic()
    exit_code = None
    execution_error = None
    interrupted = False
    with _private_file(events_path) as stdout, _private_file(stderr_path) as stderr:
        try:
            process = subprocess.Popen(argv, cwd=project, stdin=subprocess.PIPE,
                                       stdout=stdout, stderr=stderr, start_new_session=True)
            try:
                process.communicate(input=prompt, timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                execution_error = "Execution timed out"
                _stop_process_group(process)
            except KeyboardInterrupt:
                interrupted = True
                execution_error = "Execution interrupted"
                _stop_process_group(process)
            except BaseException:
                _stop_process_group(process)
                raise
            exit_code = process.returncode
        except OSError as exc:
            execution_error = f"Process launch failed: {exc}"
    completed = datetime.now(timezone.utc).isoformat()
    elapsed = time.monotonic() - clock
    usage, malformed_events = _usage(events_path)
    result = None
    result_error = None
    try:
        result = validate_result(parse_json(result_path.read_text(encoding="utf-8")), task_id)
    except (OSError, UnicodeError, ContractError) as exc:
        result_error = str(exc)
    evidence = {
        "batch_id": batch["batch_id"], "task_id": task_id,
        "requested_model": batch["model"], "requested_reasoning_effort": batch["reasoning_effort"],
        "argv": _redact(argv), "sandbox": sandbox, "started_at": started,
        "completed_at": completed, "elapsed_seconds": elapsed, "exit_code": exit_code,
        "execution_error": execution_error, "interrupted": interrupted,
        "events_file": str(events_path), "stderr_file": str(stderr_path),
        "result_file": str(result_path), "evidence_directory": str(directory),
        "usage": usage, "malformed_event_lines": malformed_events,
        "result_valid": result is not None, "result_error": result_error,
        "reported_result": result, "implementation_verified": False,
        "process_succeeded": exit_code == 0 and execution_error is None,
    }
    with _private_file(directory / "evidence.json") as stream:
        stream.write((json.dumps(evidence, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return evidence
