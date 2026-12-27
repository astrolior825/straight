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

The schema uses required properties, closed objects, arrays, primitive types, enums, and nullable fields. Codex CLI acceptance and actual structured output remain unverified until CR-02. Python validation additionally enforces semantic constraints.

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
