# Design

## Responsibilities

The Main PM investigates, designs, divides work into L1–L1.5 units, approves sequential execution, and accepts results. Straight executes approved tasks only. It must suspend on uncertainty and never repair or retry automatically.

## Planned architecture

Keep the implementation local and small. Python standard-library modules will handle subprocesses, JSON/JSONL, paths, logs, Git inspection, and persistent state. Codex CLI will use the existing local authentication and configuration. A later Tkinter interface will call the same execution layer.

The execution layer will launch one independent Codex session at a time, with the explicitly selected model and reasoning effort. It will collect events, a structured result, exit status, and verification evidence. It will pass only minimal verified predecessor information and Git HEAD to the next task. Independent validation will check repository identity and state, allowed changes, required commands, and results. Any stop condition suspends the batch and preserves evidence. Manual resume will require explicit resolution and repository verification. A consolidated report will support Main PM review.

No external LLM APIs, API-key fallback, autonomous agents, orchestration frameworks, databases, servers, containers, parallel execution, automatic model escalation, or third-party dependencies are planned.

## Batch contract

A batch is a JSON object with exactly these fields:

| Field | Meaning |
|---|---|
| batch_id | Nonempty batch identifier |
| project_directory | Absolute local repository path |
| model | Explicit model identifier |
| reasoning_effort | Explicit effort value |
| tasks | Nonempty ordered array of objects with unique task_id and prompt_file |
| expected_branch | Expected Git branch |
| initial_head | Full 40- or 64-digit hexadecimal Git object ID |
| allowed_scope | Nonempty array of repository-relative POSIX paths |
| verification_commands | Nonempty array of nonempty argument arrays |
| sequential_authorized | Boolean true, explicitly approving sequential execution |

Prompt references may be absolute or relative to the batch manifest location. CR-01 validates their presence only. Future execution must resolve and check files, repository identity, path boundaries including symlinks, and actual Git state before execution. Scope entries denote permitted paths or directory subtrees. Commands are argument arrays for shell-free execution.

Model and effort values are deliberately not enumerated. Future CLI integration must validate support without silently changing either selection.

## Result contract

The strict JSON schema requires task_id, status, summary, changed_files, verification_results, git, blockers, and pm_review_required. Each verification result contains command argv, nullable exit_code, and summary. Git contains nullable branch and head. Changed files are repository-relative paths.

Statuses are COMPLETE, BLOCKED, FAILED, AMBIGUOUS, PM_REVIEW, APPROVAL_REQUIRED, USAGE_LIMIT, AUTH_FAILURE, NETWORK_FAILURE, and INTEGRATION_FAILURE. A COMPLETE claim cannot contain blockers, require PM review, or report a failed or unrun verification. Other statuses always stop.

A result is a report from Codex. Contract validation cannot establish that its claims are true. The future verifier must independently check CLI exit status, required command evidence, Git changes and scope, and repository state. The must_stop helper defaults to stopping until the caller explicitly supplies independent verification. Missing or malformed results, unexpected changes, failed tests, unverified predecessors, and all other stop conditions must prevent subsequent execution.

The schema uses required properties, closed objects, arrays, primitive types, enums, and nullable fields. CR-02 verified actual CLI acceptance in one isolated read-only smoke test. Python validation additionally enforces semantic constraints.

## Single-task execution

`runner.run_task` validates a batch and selects exactly one task by ID. It resolves the project directory and reads the prompt from the manifest-relative or absolute path. It does not inspect Git state or execute verification commands. The caller selects read-only or workspace-write sandboxing. No shell, model fallback, retry, or sequential execution is used.

The argument vector is equivalent to

```text
/opt/homebrew/bin/codex exec --json --output-schema <schema> -o <result> -m <model> -c 'model_reasoning_effort="<effort>"' --sandbox <policy> --cd <project> -
```

The final dash reads the prompt from stdin. Codex CLI 0.172.0 documents `-c` as a TOML configuration override. The override uses the existing `model_reasoning_effort` setting. The selected model and effort must appear in the local Codex model catalog (`~/.codex/models_cache.json`); missing catalog entries stop execution. The isolated smoke test used the explicit model and effort without changing local configuration. The catalog is a local snapshot and does not guarantee future server availability or expose the server's actual model routing.

The default evidence directory is `<project>/.straight-runtime/task-*/`, excluded by Git. An explicit external evidence root is also supported. Each run retains `events.jsonl`, `stderr.log`, `result.json` when produced, and `evidence.json` with timestamps, elapsed time, exit code, requested settings, redacted argv, usage events and errors. Logs can contain sensitive data and should remain local. The prompt is sent through stdin and is not separately copied into evidence.

Process success and result validity are recorded separately. A valid COMPLETE report remains unverified. The POSIX process group is terminated on timeout or keyboard interruption. Processes that deliberately leave the group cannot be guaranteed to terminate.

CR-03 must independently inspect Git identity, HEAD, changes, allowed scope, and required verification commands. It must also classify execution errors and any required integration failures before any later progression.

## Independent Git verification (CR-03A)

`git_verifier.inspect_git(directory)` returns a `GitState` snapshot with the resolved root, Git directories and filesystem identity, branch, HEAD, origin URLs and configuration, staged and unstaged changes, untracked paths, operation markers, and inspection errors. Git is invoked without a shell, with NUL-delimited path output and optional locking disabled.

`verify_pre(directory, expected_branch=..., expected_head=..., allowed_scope=[...])` returns `PreVerification` with `ok`, `reasons`, `state`, and the approved scope. It requires the actual root, expected branch and HEAD, a clean index and working tree, and no unfinished operation. Scope entries must be explicit repository-relative paths. Root-wide scope, traversal, symlink components, Git metadata, and .straight-runtime are rejected.

`verify_post(pre)` returns `PostVerification` with `ok`, `reasons`, the new snapshot, commit IDs, and observed changes. It checks repository identity, branch, origin, and operation state. If HEAD moved, it requires ancestry and inspects each new commit against each parent. It checks both rename paths and staged, unstaged, and untracked paths against scope by path component. Changed symlinks and submodules are rejected for manual review.

An `ok` result covers Git scope checks only. Git cannot prove semantic correctness or detect every transient filesystem change. Ignored files and changes made and reverted between snapshots may be invisible. Git metadata and the filesystem can change during inspection, and checks are not a security sandbox. Shallow repositories and hidden index entries are rejected because they can make evidence incomplete.

CR-03B must capture and require a successful pre-check before launching the task, retain that snapshot, and require a successful post-check afterward. It must separately inspect process and result evidence and required verification commands. This module does not set implementation verification or authorize progression.

## Roadmap

| ID | Scope | Unit |
|---|---|---|
| CR-01 | Project initialization and input/result contracts | L1 |
| CR-02 | Single Codex CLI execution and log collection | L1 |
| CR-03 | Independent Git and result validation | L1.5 |
| CR-04 | Sequential execution and stop conditions | L1 |
| CR-05 | Persistent execution state and safe resume | L1.5 |
| CR-06 | Consolidated Main PM report | L1 |
| CR-07 | Basic Tkinter GUI | L1.5 |
| CR-08 | GUI and execution engine integration | L1.5 |
| CR-09 | Isolated integration verification | Verification |
| CR-10 | Practical acceptance testing and documentation | Verification |
