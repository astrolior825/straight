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

The execution gate captures a successful pre-check before launching a task and retains that snapshot for the post-check. The Git module itself does not set implementation verification or authorize progression.

## Single-task execution gate (CR-03B)

`execution_verifier.verify_task(batch, task_id, manifest_directory=..., required_mcp=[...])` validates the batch and task, checks Git before launch, runs one task, inspects the saved runner evidence, checks Git afterward, and runs the approved verification commands in order. It rechecks Git and file content after each command. No successor is launched.

The returned dictionary contains pre/post Git evidence, the runner evidence location, the reported result, command results, final Git state, classified warnings and failures, stop reasons, and the two gate booleans. Both booleans start false. They become true only after all checks and `must_stop()` pass. This means the approved automated checks passed. Main PM acceptance and semantic correctness remain separate.

The gate requires a zero exit code, no execution error or interruption, a matching valid COMPLETE result, a complete single-turn JSONL stream, and no failed or ambiguous events. It recognizes the CLI's thread, turn, and item events. Unknown event types and incomplete streams stop the gate. Stderr is retained in the original runner evidence. Recognized informational and non-failure warning lines are nonblocking. Known authentication, usage, network, approval, and integration failures stop execution. Unrecognized failure evidence also stops it.

Required MCP servers are declared explicitly through `required_mcp` for the selected task. A successful completed tool-call event is required for each declared server. A named startup failure for a required server stops the gate. A named failure for a server outside the declaration is recorded as a nonblocking warning. A matching shutdown message is associated with the named startup failure. Unnamed or ambiguous MCP failures stop the gate. No MCP configuration is changed or recovered automatically.

Reported branch and HEAD must exactly match the post-execution snapshot. Reported file paths may have leading `./` components, which are removed. Absolute paths, traversal, backslashes, empty components, and duplicates are rejected. Case is preserved. The reported set must equal the union of observed committed, staged, unstaged, and untracked paths, including both sides of renames. This deliberately includes intermediate commit changes.

Verification commands are PM-approved argv arrays executed without a shell in the verified root. Each has a finite timeout and private stdout/stderr files. The first failure or repository change stops further commands. The gate compares Git snapshots and hashes visible worktree contents and index entries, including already modified files. Ignored untracked files, transient changes reverted before inspection, and changes outside the repository may remain invisible. Inspection is not atomic and commands run with the user's permissions. Only trusted approved commands should be supplied.

Evidence is retained in a private per-run directory outside the target repository, under the system temporary directory by default. An explicit external evidence root can be supplied. The runner's original evidence is preserved alongside command logs. Logs may contain sensitive information and should remain local.

CR-04 must use the gate's decision and stop on any false value or missing evidence. It must separately enforce approved ordering and verified predecessor handoff. CR-03B does not implement sequential execution, persistence, or resume.

## Task-level contracts and handoff (CR-04A)

The task-level batch contains `batch_id`, `project_directory`, `model`, `reasoning_effort`, `expected_branch`, `initial_head`, `sequential_authorized`, and an ordered `tasks` array. Each task contains exactly `task_id`, `prompt_file`, `allowed_scope`, `verification_commands`, and `required_mcp`. Scope and command arrays must be nonempty. Commands are argv arrays. An empty MCP list explicitly means no required integrations.

Task IDs and MCP names must be unique within their respective lists. Task paths must be canonical POSIX paths without traversal or backslashes. Scope entries are repository-relative and cannot target Git metadata or .straight-runtime. Prompt paths may be absolute or manifest-relative. Git verification additionally checks symlink boundaries.

`contracts.validate_task_batch` accepts the task-level format. `validate_batch` also retains the legacy format with batch-level scope and commands for existing single-task callers. Mixed formats are rejected. There is no fallback from missing task permissions to batch permissions.

`task_context.prepare_task_context` validates the task-level batch and independently checks the repository. It returns a `TaskContext` with a deep-copied, single-task legacy batch, the selected task's required MCP names, the expected HEAD, and an optional minimal predecessor handoff. Pass the batch and required MCP names separately to the existing execution verifier. Model and effort are unchanged.

The first task uses the approved initial HEAD. A successor requires the immediately preceding task's successful gate decision, with both gate booleans exactly true. The handoff checks the Git and command evidence and rechecks the retained runner evidence against the task's required integrations. It contains only the previous task ID, COMPLETE status, observed final HEAD, sorted verified changed paths, and a single-line summary capped at 400 characters.

Before preparing a successor, Git must independently confirm the same repository identity, origin, branch, and predecessor HEAD. The index and working tree must be clean and no Git operation may be unfinished. A verified task with uncommitted changes cannot authorize a successor. No Git repair or commit is performed.

`prepare_prompt` returns the original approved prompt text with a separately labeled informational JSON block for a successor. It never changes the original file. A future caller must deliver the returned text through a separate private temporary prompt file or an equivalent safe mechanism. The summary is data and cannot grant additional permissions.

The handoff assumes a trusted gate decision and retained local evidence. It cannot authenticate a forged decision or prove that an approved prompt file has remained unchanged. CR-04B preserves approved inputs and uses the gate as described below. No persistent state is implemented.

## Sequential execution (CR-04B)

`sequence_runner.run_batch(manifest_file, ...)` synchronously executes an approved task-level JSON manifest. Legacy permission manifests are rejected. The engine validates all prompt references, task scopes, model and effort selection, and the initial Git state before launch. It does not launch a successor automatically outside this explicitly authorized batch.

The engine captures immutable manifest and prompt bytes. SHA-256 digests cover the exact source bytes, including whitespace. Before each launch and after each task it rereads all approved inputs and checks both resolved paths and contents. Changed, missing, or aliased prompt references stop execution. Generated prompts use the captured original text and the minimal informational predecessor handoff. Original files are never modified.

Each task gets a separate CLI invocation through `execution_verifier.verify_task`, with only its own scope, commands and required MCP names. The gate's decision and retained evidence must validate before the task is counted as verified. A successor also requires a clean repository and index, no unfinished operations, the same repository and branch, and the independently verified predecessor HEAD. The engine never commits, pushes, repairs, retries or changes model selections.

The returned result contains the approved order, timestamps, task decisions, verified task IDs, stopped task and phase, reasons, unstarted tasks, last verified HEAD, final observed Git state and evidence references. Status is COMPLETE, STOPPED_BEFORE_EXECUTION, STOPPED or INTERRUPTED. A verified task remains in the verified list if its clean transition fails. A final verified task may leave uncommitted changes because no successor needs a clean transition. Automated completion remains subject to Main PM acceptance.

A private per-batch directory outside the target contains the input digests, generated prompts, runner and command evidence, and a final batch-result.json report. The default base is the system temporary directory. Logs and prompts may contain sensitive information. The caller is responsible for retention and cleanup. The result report is evidence only and cannot resume execution.

Input checks and Git inspection are not atomic. They cannot detect changes made and restored between checks. The local filesystem and approved commands must be trusted. CR-05 must design explicit, independently revalidated recovery without treating a saved report as authorization to resume.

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

## Persistent checkpoints (CR-05A)

`sequence_runner.run_batch(..., state_root=...)` stores each execution in a private
`straight-batch-*` directory under the supplied root. The default is
`~/.straight/state`. An explicit legacy `evidence_root` is used when
`state_root` is absent. Choose a durable local directory outside the target
repository. Existing roots must be owned by the current user and private.
The system temporary directory is never the default.

`state_store.load(checkpoint_path)` validates and loads a checkpoint.
`state_store.inspect(checkpoint_path)` returns COMPLETED, STOPPED,
INTERRUPTED, INCOMPLETE, UNKNOWN_TASK_OUTCOME or INVALID. Neither operation
launches a process or changes the target. Validation checks the state structure
and invariants. It does not authenticate evidence or revalidate the live Git
repository. A RUNNING record is classified as an unknown outcome even if the
owning process is still alive.

Schema version 1 records the execution UUID, batch and archived input references
with SHA-256 digests, task order, model and effort, repository identity and
origin fingerprint, branch, initial and last verified HEAD, last usable Git
observation, current task, decisions, stop information, UTC timestamps and
revision. The original input references are recorded in approved-inputs.json.
The archived manifest and prompts preserve the approved bytes. Generated prompts,
runner evidence, independent command outputs and complete gate decisions remain
in the private execution directory. Checkpoints include SHA-256 references to
the decision and its runner and verification evidence files. Decisions are separate from Codex's result
contract. Runtime evidence may contain sensitive material and must remain local.

The task lifecycle permits NOT_STARTED → RUNNING and RUNNING → VERIFIED,
STOPPED, INTERRUPTED or UNKNOWN. Terminal task states cannot be retried.
VERIFIED requires independent gate evidence and a validated handoff. A verified
task stays VERIFIED when the next clean transition is blocked. An unexpected
termination can leave RUNNING on disk; it never implies success. Exceptions
with uncertain execution are recorded as UNKNOWN when persistence is available.

The engine checkpoints after preflight, before launch, after the independent
decision, after verification and at batch termination, including blocked
transitions. Checkpoint failure prevents further launches. If a task already
ran, the last durable revision may remain RUNNING and the returned result
reports uncertainty. Writes use private temporary files, file flush and fsync,
atomic replacement and parent directory fsync where supported. Failed
replacement leaves the previous checkpoint intact. Corrupt or unsupported
state is rejected without automatic repair. A directory-sync error after
replacement can leave durability uncertain.

The engine holds a nonblocking cooperative flock on the Git common directory
for the batch. This creates no lock file in the target and releases on process
exit. Worktrees sharing the common directory share the lock. Other tools that
do not participate can still change the repository. Local filesystem locking,
trusted local users and storage durability are assumed. The lock does not
protect against external edits or authenticate checkpoint contents.

CR-05B must obtain explicit resume authorization and independently verify
checkpoint and evidence integrity, approved inputs, repository identity, Git
state and the predecessor chain before any further execution. It must treat
RUNNING and UNKNOWN outcomes as unresolved. CR-05A provides no resume, retry,
automatic recovery or remediation.

## Recovery assessment (CR-05B-1)

`recovery_verifier.assess_recovery(checkpoint, original_manifest=...)` is
read-only. Supply the canonical original manifest path from an independent
approval record. CR-05A checkpoints bind archived content but do not bind the
original manifest path. The retained input index alone cannot establish that
path. The assessment compares the supplied path, original inputs, archives,
and checkpoint digests. Paths must be absolute and free of symlinks.

The assessment reports identity, revision and checkpoint digest, verified
prefix, candidate and remaining tasks, expected HEAD, observed Git state,
evidence checks, blocking reasons and the authorization requirement. It checks
the archived decisions, generated prompts, evidence inventory and digests,
reported results, MCP requirements, command evidence and historical Git
commits. It rechecks the repository under the cooperative lock without
launching a task. The lock is released when assessment ends.

Classifications are ELIGIBLE, ALREADY_COMPLETE, PM_REVIEW_REQUIRED,
UNKNOWN_TASK_OUTCOME, INVALID_STATE, INPUT_MISMATCH, EVIDENCE_MISMATCH,
REPOSITORY_MISMATCH, ACTIVE_EXECUTION and UNSUPPORTED_RECOVERY. Only ELIGIBLE
can be considered for explicit authorization. A clean repository and a
contiguous verified prefix are required. RUNNING and UNKNOWN remain unresolved.
A stopped attempt is eligible only for a recorded usage-limit, authentication
or network failure before any turn or tool starts, with a terminated CLI
process, matching explicit error events and stderr, unchanged clean Git state,
no result and no verification commands. Other failures require review.
Partial clones, submodules and Git content filters require manual review.

`validate_resume_authorization(authorization, checkpoint, original_manifest=...)`
performs a fresh assessment and validates an exact object containing
`original_execution_id`, `original_checkpoint_revision`,
`original_checkpoint_sha256`, `batch_id`, `authorized_resume_task_id`,
`expected_recovery_head`, `approved_manifest_digest` and
`resume_authorized` set to the Boolean true. It neither consumes authorization
nor executes anything. Stale or mismatched values and failed assessments are
rejected.

The assessment trusts the local CLI's event semantics, the recorded process
exit and the integrity of the local filesystem. Pre-turn failure is deliberately
narrow because Git cleanliness alone cannot establish absence of side effects.
Logs and checksums are not cryptographically authenticated against an attacker
who can rewrite the entire record. Concurrent external edits and filesystem
races remain possible.

CR-05B-2 must obtain explicit authorization and repeat all critical checks while
holding the execution lock. It must create a new execution ID and checkpoint
linked to the parent execution ID, revision and digest, preserving historical
records and evidence. It must never reopen terminal task states or overwrite
the parent. Execution and authorization consumption remain unimplemented.

## Locked recovery and single-use claims (CR-05B-2A)

`state_store.repository_lock(common_dir)` now yields a process-local
ownership capability. Existing callers may ignore it. The capability is valid
only inside the context and in the owning process. `require_repository_lock`
checks the open descriptor against the resolved Git common directory and its
device/inode. Recovery also verifies the checkpoint's repository root, Git
directory identities and origin digest. Worktrees sharing a common directory
share the cooperative lock. Do not pass the capability to another process or
close its descriptor. This is an in-process contract for trusted callers.

The public read-only assessment and authorization interfaces remain unchanged.
The internal `_assess_recovery(..., lock=...)` checks an existing ownership
capability and does not reacquire the lock. It repeats checkpoint, input,
repository and historical evidence checks. Without a supplied capability it
acquires its own lock. Read-only calls never create a claim.

`resume_claim.claim_resume(authorization, checkpoint, original_manifest=...)`
is a context manager. It checks eligibility and authorization, acquires the
repository lock, repeats assessment and authorization under the lock, checks
for an existing claim and revalidates before publication. It yields a
`ClaimedResume` with the assessment, claim and the same owned lock. The lock
remains held until context exit. No task is launched and no authorization
is returned if persistence fails.

The version 1 claim contains a UUID, parent execution ID, checkpoint revision
and SHA-256, batch and authorized task IDs, recovery HEAD, approved manifest
digest, canonical authorization SHA-256, repository identity and UTC creation
time. The authorization digest uses UTF-8 JSON with sorted keys, compact
separators and ASCII escaping. The eight authorization fields are unchanged.

The canonical claim is `resume-claim.json` beside the validated
`checkpoint.json`. There is no child-root option. Symlink paths and hard-linked
parent checkpoints are rejected. A claim consumes the parent execution even
when a later authorization differs. Claims are never replaced or removed on
context exit. A private temporary file is flushed and fsynced, then linked
exclusively to the final name. Directory synchronization is required before
acknowledgment. An existing claim or leftover staging file blocks further use.
A failed write or synchronization leaves any created files in place for Main
PM review. A crash after publication does not release the claim.

This protection assumes a trusted local filesystem and one canonical parent
archive. A copied archive, restored backup or malicious rewrite of local state
can defeat namespace-based deduplication. Advisory locks do not constrain
uncooperative writers. Validation cannot eliminate races with external edits.
If storage reports an uncertain outcome, stop for Main PM review even if a
subsequent filesystem inspection finds no record. No reset or override is
provided.

CR-05B-2B must create a separate linked child checkpoint and execute only
after obtaining a claim while retaining the same lock. It must preserve the
parent and handle a crash after claim publication without automatically
reissuing authorization. Child checkpoint schema and execution remain outside
CR-05B-2A.

## Parent protection and child identity binding (CR-05B-2B-1)

Storage writes use a cooperative exclusive directory lock at the execution
record root. Claim publication and child binding use the same lock, acquired
after the repository lock. A claim, binding or unresolved control staging file
seals the parent against `Store.save`, `Store.evidence` and ordinary
`atomic_write`, including for an ACTIVE checkpoint. Evidence creation also
rejects existing files in unclaimed records. Checkpoint V1 and terminal
immutability remain unchanged. Reserved names are `checkpoint.json`,
`resume-claim.json`, `child-binding.json` and the prefixes
`.checkpoint-`, `.resume-claim-` and `.child-binding-`.

`child_binding.bind_child(context, checkpoint)` reserves an internally
generated child execution UUID in the canonical parent directory. It accepts
only a live `claim_resume` context, checks its owned repository lock without
reacquisition, compares its mutable contents against retained snapshots and
revalidates the durable claim, checkpoint, inputs and evidence. A released,
fabricated or changed context is rejected. There is no alternate root or
caller-selected child ID.

The strict version 1 binding contains `schema_version`, `binding_id`,
`parent_execution_id`, `parent_checkpoint_revision`,
`parent_checkpoint_sha256`, `resume_claim_id`, `resume_claim_sha256`,
`authorization_sha256`, `child_execution_id`, `batch_id`,
`authorized_resume_task_id`, `expected_recovery_head`,
`approved_manifest_digest`, `repository` and UTC `created_at`.
The claim digest covers its exact stored bytes. The authorization digest uses
the existing canonical eight-field authorization contract.

Publication fsyncs a private staging file, links it exclusively to the
reserved name, fsyncs the directory, removes the staging name and fsyncs the
directory again. Any failure returns no binding. A surviving staging file or
published binding blocks another attempt. An attempted publication cannot be
retried in the same context, and the consumed claim remains after context exit
or process termination. A crash after publication leaves the reserved ID in
place. Uncertain persistence or an incomplete child requires Main PM review.
No automatic reset, replacement or execution is provided.

These guarantees cover cooperating Straight storage interfaces and trusted
local callers and filesystems. Advisory locks and snapshots do not prevent
external writes, malicious Python callers, restored backups or copied archives.
A binding is an identity reservation only. CR-05B-2B-2 must define child
checkpoint persistence, verify the binding under the retained lock and
preserve parent evidence before any resumed execution. Recursive lineage
verification and execution are outside this unit.

## Child checkpoint V2 (CR-05B-2B-2)

`child_state_store.initialize_child(context, parent_checkpoint, binding,
original_manifest=...)` returns the canonical checkpoint path and initial
state. It requires the live claim context and its existing repository lock.
It checks the durable claim and binding, repeats V1 recovery assessment with
the independently retained original manifest, and verifies the inherited
prefix before creating anything. It consumes no additional authorization and
does not create a binding or launch a task.

The only layout is
`<parent execution directory>/children/<reserved child execution UUID>/checkpoint.json`.
The UUID comes from `child-binding.json`. The child directory is created
exclusively with mode 0700 and the checkpoint with mode 0600. Symlinks,
noncanonical paths and existing or incomplete child directories are rejected.
The parent checkpoint, claim, binding and historical evidence remain in place.

### V2 fields

The exact top-level fields are `schema_version` (integer 2), `execution_id`,
`batch_id`, `manifest`, `original_manifest`, `prompts`,
`original_prompts`, `task_order`, `model`, `reasoning_effort`,
`repository`, `expected_branch`, `lineage`, `initial_head`, `resume_head`,
`last_verified_head`, `last_git`, `current_task_id`, `tasks`, `status`,
`stop_phase`, `stop_reasons`, `created_at`, `updated_at` and `revision`.
References contain an absolute canonical `path` and a SHA-256 `sha256`.
Manifest and prompt archive references retain the V1 values. The original
references point to the independently retained approved inputs. Each prompt
entry contains `task_id` and `reference`. Repository identity and the Git
record use the V1 structures.

Lineage contains `parent_execution_id`, `parent_checkpoint`,
`parent_revision`, `resume_claim`, `resume_claim_id`, `child_binding`,
`child_binding_id`, `authorized_resume_task_id` and `authorization_sha256`.
The child execution ID must match the durable binding. The references bind
the exact parent checkpoint, claim and binding bytes. The original initial
HEAD remains `initial_head`. The verified parent frontier is `resume_head`
and initially also `last_verified_head`. The initial Git record is the
validated clean recovery state.

Each task contains `task_id`, `status`, `generated_prompt`, `decision` and
`inheritance`. The last field is null for newly executed tasks. An inherited
task retains its original prompt and decision references. Its inheritance
contains `source_execution_id`, `source_checkpoint`, `source_task_id`,
`verified_decision` and `verified_final_head`. These identify the execution
that actually produced the evidence. No historical evidence is copied into
the child as newly produced evidence. The source fields can represent the
actual evidence origin in future lineage work.

The contiguous inherited prefix is followed by the authorized resume task.
The remaining tasks begin as NOT_STARTED. The prefix may be empty.
INHERITED is distinct from VERIFIED and cannot transition to RUNNING.
The current task follows the V1 last-touched convention, including inherited
tasks. Newly executed task transitions follow NOT_STARTED to RUNNING and
RUNNING to VERIFIED, STOPPED, INTERRUPTED or UNKNOWN. Terminal task records,
inherited records and recorded references are immutable.

### Storage and failure handling

`child_state_store.validate` checks the exact V2 schema and uses the V1
structural invariants on a projection of inherited tasks. `load` reads V2
only. `transition` prepares a task transition in memory.
`ChildStore(path).save(state, lock=...)` requires the active repository
ownership capability, checks canonical storage and parent controls, rejects
stale revisions and persists one transition at a time. Successful saves
increment the revision. Terminal batches cannot be saved.
`ChildStore.evidence(name, value, lock=...)` creates new evidence exclusively.

Initialization fsyncs directory metadata and publishes the synced checkpoint
with an exclusive link. Updates use a durable pending marker, a synced
temporary checkpoint, atomic replacement and directory synchronization.
Incomplete staging records or a pending update block subsequent writes.
Failures retain any partial child directory and parent controls for Main PM
review. An initialization attempt cannot be repeated in the same context.
No automatic deletion, reset or recovery is provided.

These contracts assume trusted local callers, cooperating locks and a
trusted filesystem. External rewrites, copied archives and restored backups
are outside the guarantee. A checkpoint establishes durable state only.
V1 interfaces and the sequence engine remain unchanged. V2 recovery assessment,
recursive lineage verification and resumed task execution are deferred to
CR-05B-2B-3 or later work.

The nested Git record contains `root`, `git_dir`, `common_dir`, `identity`,
`origin_digest`, `branch`, `head`, `detached`, `operations`, `staged`,
`unstaged`, `untracked` and `errors`. A task decision uses the V1 fields
`implementation_verified`, `can_proceed`, `stop_reasons`, `evidence`,
`evidence_files` and `final_head`. Evidence references use the same
path and digest structure as other references. A null decision is permitted
for unfinished tasks under the V1 structural rules. V2 storage validates
record structure and lineage. Independent verification of new task results
remains the responsibility of the future execution integration.

## Read-only recursive lineage verification (CR-05B-2B-3A)

`lineage_verifier.verify_lineage(checkpoint, original_manifest=..., lock=None)`
checks a canonical V2 checkpoint back to its V1 root. The caller supplies the
independently retained original manifest. The root's approved-input inventory
and original prompt paths must agree with the archived input references and
bytes. All generations retain the same batch, task order, initial HEAD,
model, effort, branch and repository identity.

The canonical layout is `<straight-batch-root>/checkpoint.json` followed by
zero or more `children/<execution-uuid>/checkpoint.json` segments. Each parent
directory holds the claim and binding for its child. Their IDs, exact byte
digests, authorization digest, task, repository and recovery HEAD must agree
with the child and parent records. Paths must be canonical and free of
symlinks. Unresolved control staging files block verification.

An inherited task resolves to the actual ancestor that recorded VERIFIED.
Its checkpoint, task, generated prompt, decision, inventory and final HEAD
must match that source and the immediate parent's completed prefix. A
newly verified task is checked in its own execution directory. The verifier
rechecks archived execution events, results, required MCP evidence, recorded
verification command outcomes and file hashes. It checks Git commit ancestry,
approved scope and prompt handoff in task order without rerunning commands.
Each child resumes at its parent's verified HEAD. The current repository must
retain the recorded identity and Git objects, while its HEAD may have advanced.

An existing repository lock is checked without reacquisition. Otherwise the
verifier acquires one lock for the traversal. Traversal is limited to
32 checkpoints including the V1 root. Cycles, repeated IDs, invalid paths,
missing records, mismatched inputs, evidence, HEADs or controls block the
entire result. Failure returns BLOCKED with a classification and reason and
no verified prefix. Success returns VERIFIED with root and current IDs,
ordered ancestry, evidence sources, completed prefix and last verified HEAD.
Classifications include INVALID_STATE, INVALID_PATH, CYCLE,
REPEATED_IDENTITY, LIMIT_EXCEEDED, UNRESOLVED_STAGING, LOCK_UNAVAILABLE,
LINEAGE_MISMATCH, INPUT_MISMATCH, EVIDENCE_MISMATCH, HEAD_MISMATCH and
REPOSITORY_MISMATCH. Existing read-only evidence helpers can also report their
own blocking classifications.

This verifies recorded history under the trusted local filesystem and Git
object assumptions. Hashes do not authenticate a completely rewritten
archive. A verified lineage does not establish present recovery eligibility,
authorize a resume, consume a claim or execute a task. CR-05B-2B-3B must
separately define current eligibility and authorization before any V2 resume
workflow can be enabled. No production multigeneration initialization is
provided here.

## Execution record locking and claimed V2 protection (CR-05B-2B-3B-1)

`state_store.resolve_execution_record(directory)` resolves an existing canonical
directory to the V1 batch root or the nearest V2 record reached through direct
`children/<execution-uuid>` segments. It validates checkpoint structure,
execution IDs and parent checkpoint paths. Other directories, including evidence
directories with record-like names, belong to the enclosing record. Symlinks,
unsafe aliases and incomplete record boundaries are rejected. Legacy standalone
V1 stores remain supported by the storage lock helper.

`state_store.parent_record_lock(directory, *, lock=None)` locks the owning
directory using a nonblocking exclusive filesystem lock. V2 requires an active
repository lock for the checkpoint's Git common directory. When both are
needed, acquire the repository lock first, then the exact execution record
lock. Different records have independent locks. Reacquiring the same record
fails without waiting. V1 claim and binding publication pass their existing
repository lock to the same primitive. Legacy V1 `Store` writes and
`atomic_write` may omit the repository lock and still take the record lock.
New child initialization locks the exclusively created directory while retaining
the repository and parent locks.

V2 checkpoint and evidence writes check the current record under its lock.
Published claims or bindings, including malformed controls and dangling links,
seal the record even when its checkpoint is ACTIVE. Unresolved staging records
also block writes. Parent control validation remains in force. Ordinary evidence
interfaces reject control names and staging prefixes, and V2 evidence publication
is exclusive. No automatic cleanup or reset is provided.

These locks coordinate cooperating Straight processes on a filesystem supporting
the existing flock and persistence operations. They do not protect against
arbitrary filesystem edits or malicious Python callers. Production V2 claims,
binding issuance, recovery eligibility, grandchildren and resumed execution
remain deferred.

## Deterministic V2 persistence transitions (CR-05B-2B-3B-2A)

`child_state_store.validate_revision(state) -> int` validates the V2 schema
and exact revision for the persisted frontier. It returns the expected revision
or raises `StateError`. Inherited tasks do not consume revisions. This check
does not authenticate evidence or establish recovery eligibility.

Initialization creates revision 1. Each subsequent successful save performs
one event and increments the revision once. The caller supplies the current
revision and unchanged timestamps. The store updates the revision and timestamp.

| Event | Required changes |
|---|---|
| Start | First NOT_STARTED task becomes RUNNING, with a durable generated-prompt reference and no decision. Set current_task_id. |
| Record decision | RUNNING task gains its first durable decision and evidence references. No other state changes. |
| Verify | RUNNING becomes VERIFIED after a separately saved successful decision. Update last_verified_head and last_git to the verified HEAD. |
| Stop task | RUNNING becomes STOPPED, INTERRUPTED or UNKNOWN. A decision may be absent or may already record a non-proceeding outcome. |
| End batch | ACTIVE becomes COMPLETE after all tasks are verified, or STOPPED/INTERRUPTED with stop information at a task boundary or matching stopped frontier. A stop may record the last observed Git state. |

No-op saves, repeated decisions, combined events and other field changes are
rejected. A stopped task may briefly coexist with an ACTIVE batch until the
separate batch-ending save. UNKNOWN ends the batch as STOPPED. A successful
decision must be verified before normal completion. Unresolved outcomes remain
blocked for recovery review.

Let N count only newly VERIFIED tasks and B = 1 + 3N. An unstarted frontier
or an active batch with all tasks verified has revision B. A RUNNING frontier
has B + 1 before its decision and B + 2 after it. A stopped, interrupted or
unknown task has B + 2 without a decision and B + 3 with a non-proceeding
decision. The separate terminal batch save adds 1. A batch ending at an
unstarted boundary or after all verified tasks has B + 1.

The existing schema remains V2. Older checkpoints saved under the permissive
contract may fail exact validation and cannot be updated through `ChildStore`.
No migration or rewrite is performed. An old checkpoint matching the count
alone does not prove its historical transitions. Read-only lineage verification
and future recovery assessment must independently verify evidence. Production V2
claim issuance, binding and resumed execution remain disabled.

## Read-only V2 recovery eligibility (CR-05B-2B-3B-2B)

`assess_recovery(checkpoint, *, original_manifest)` dispatches by the
checkpoint schema. V1 retains its existing assessment and classifications.
V2 checks the canonical record and calls `child_state_store.validate_revision`
for the current checkpoint and each V2 ancestor. It reuses
`lineage_verifier.verify_lineage` with the owned repository lock to validate
the complete historical chain, original inputs, inherited source evidence,
newly verified task evidence and verified HEAD continuity.

The completed prefix consists of contiguous INHERITED and VERIFIED tasks.
The next task is the immediate frontier. RUNNING and UNKNOWN block assessment.
A NOT_STARTED frontier can be eligible after all checks pass. STOPPED and
INTERRUPTED frontiers require the same strict pre-turn evidence as V1, including
matching usage-limit, authentication or network events and stderr, unchanged
clean Git state, no result and no verification commands. An existing claim,
binding or unresolved staging in the current record blocks eligibility.

The repository lock is acquired once or a valid supplied capability is reused.
Under that lock the assessment checks checkpoint bytes, lineage, original
inputs, repository identity and origin, branch, HEAD, cleanliness and unfinished
Git operations. It rechecks the checkpoint and live Git state before returning
ELIGIBLE. Historical lineage alone does not grant current eligibility.

The existing eight-field authorization is checked against a fresh assessment.
For V2, `original_execution_id` is the immediate checkpoint's execution ID.
Authorization validation is read-only. No V2 claim, binding, descendant or
execution is created. The local filesystem and recorded evidence remain trusted
within the existing limitations of advisory locks and checksums.

The lineage regression fixture also checks the recovery contract. Its V1
parent has one verified task and its unclaimed V2 child inherits that task.
Assessment must select the next unstarted task at the parent's verified HEAD.
Lineage verification still rejects a V1 checkpoint as a V2 lineage input.
The test checks checkpoint and evidence bytes, Git index and execution trace
remain unchanged during assessment, and prevents execution or publication.

## V2 resume claim and child binding (CR-05B-2B-3B-3)

`resume_claim.claim_resume` accepts canonical V1 and V2 checkpoints. Both
use the existing version 1 claim schema and the same eight-field authorization.
The claim identifies the immediate execution, its revision and byte digest.
Eligibility is reassessed under the repository lock and exact record lock before
exclusive publication. Existing controls, staging or a V2 child namespace
block issuance. An uncertain publication is left for Main PM review.

`validate_active_claim` requires the original live context and owned repository
lock. For V2 it verifies the durable claim, checkpoint, recursive lineage,
approved inputs, frontier evidence and live Git state against the retained
assessment snapshot. This path does not make the claimed record eligible for
a second claim. A valid existing binding is checked against the claim, and
`child_binding.bind_child` permits only one exclusive binding attempt.

The binding reserves an internally generated child UUID beside the immediate
parent. No descendant directory, checkpoint or execution is created. Claimed
parent storage remains sealed. These guarantees assume cooperating processes
and the existing trusted local filesystem and Git evidence model.

## Read-only parent and inheritance resolution (CR-05B-2B-3B-4B-1)

`child_state_store.resolve_parent(checkpoint, *, lock)` validates the canonical
V1 or V2 record and requires the caller's existing repository lock. It returns
the path, validated state and checkpoint reference. V2 revisions are checked.
The helpers do not acquire record locks or publish files. Callers must retain
the repository lock and recheck snapshots before any future write.

`resolve_approved_inputs(checkpoint, *, original_manifest, lock)` resolves the
verified V1 root and checks the original inputs against its archive using
`recovery_verifier.inputs`. The returned references retain the original and
archived inputs, task order, initial HEAD, model and reasoning effort.

`resolve_inherited_prefix(checkpoint, *, original_manifest, lock)` derives
prospective inherited task records. V2 uses verified lineage to retain the
actual evidence-producing checkpoint across generations. V1 uses the existing
recovery assessment to verify its completed prefix. Immediate parent identity
remains separate from each task's evidence origin.

`check_child_generation(checkpoint, *, original_manifest, lock)` counts the
prospective child against `lineage_verifier.MAX_GENERATIONS`, including the
V1 root. These helpers grant no authorization and do not enable V2-parent
initialization or change checkpoint persistence. They rely on the existing
cooperative lock and trusted local evidence model.
