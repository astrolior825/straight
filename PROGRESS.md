# Progress

## v0.1.0 — CR-01

- Scope: project foundation and input/result contracts.
- Implemented strict batch and reported-result validation, JSON parsing, and fail-closed stop classification.
- Verification: `python3 -m unittest discover -s tests -v` passed 12 tests.
- The JSON schema is checked for required fields and closed objects in unit tests.
- Codex was not invoked. Actual CLI schema acceptance, model and effort support, source modification, cancellation, commit verification, and safe resume remain unverified.
- No execution engine, persistence, GUI, or integrations were implemented.
- Next recommended task: CR-02, after Main PM approval.

## CR-01-R2 — Straight migration

- Copied the seven approved CR-01 files to the active Straight directory. The source directory and its Git metadata were left in place.
- Updated the project name in README.md and DESIGN.md and expanded .gitignore for local runtime and credential files.
- Initialized local Git on main and configured the authorized origin. No commit or push was made.
- GitHub repository metadata confirmed public visibility and default branch main. The branches endpoint returned an empty list.
- Byte comparisons confirmed contracts.py, schemas/result.schema.json, and tests/test_contracts.py are identical to the source.
- From the destination, `python3 -m unittest discover -s tests -v` passed all 12 tests.
- `git diff --check` passed. Each untracked publication candidate was also checked with `git diff --no-index --check`.
- Reviewed all seven publication candidates for credentials, local paths, and runtime data. No sensitive values were found. Verified representative ignore rules using `git check-ignore`.
- CR-02 remains unimplemented pending Main PM approval.

## CR-02 — Single execution and evidence

- Baseline: main at `9489376043cf5dbd9d57b483ebb0347a1f49ce3a`, clean working tree and expected origin.
- Added a single-task subprocess interface with explicit model, effort, sandbox, timeout, and local evidence collection.
- All 19 tests passed with `python3 -m unittest discover -s tests -v`, including fake CLI failure and process-group timeout tests.
- One real Codex CLI 0.172.0 smoke test ran in a disposable Git repository with read-only sandbox, model `gpt-6-luna`, and effort `medium`. The local catalog contained this combination.
- The CLI exited 0, accepted the schema, and produced a valid COMPLETE result. The disposable Git working tree was unchanged. The JSONL stream contained a usage event with 22,150 input tokens and 62 output tokens, and no malformed lines.
- The smoke prompt prohibited modifications and tool calls. The event log contained no tool-call items. Stderr included a startup warning for an existing MCP server and plugin manifest warnings. No MCP tool was required for this smoke test.
- Smoke evidence was retained in a temporary directory outside the project. No raw logs or prompts were added to Git.
- Independent implementation verification, Git checks, required test execution and sequential progression remain out of scope. CR-03 is the next task after Main PM approval.

## CR-03A — Independent Git verification

- Baseline: main at `1dcbe1bbada836306c00020ef61e705bf251c3d0`, clean working tree and expected origin.
- Added read-only Git inspection, pre-execution checks, and post-execution scope checks including commit ancestry and per-commit changes.
- Disposable Git tests cover dirty and detached states, unfinished operations, staged and unstaged changes, untracked paths, renames, deletions, intermediate unauthorized commits, traversal, symlinks, history rewrites, identity and origin changes, and command failures.
- The final full suite passed all 34 tests with `python3 -m unittest discover -s tests -v` (12 contract, 7 runner, 15 Git verifier).
- Git checks cannot establish semantic correctness or detect every transient or ignored filesystem change. No real Codex invocation was made.
- CR-03B must integrate the pre/post snapshots with process, result, and required verification evidence before deciding progression.

## CR-03B — Independent execution gate

- Baseline: main at `40a93e0c0e8a23c74c0dee25ead3dfb1c69f3212`. Local and remote HEAD matched and the working tree was clean.
- Added single-task execution verification, explicit required MCP declarations, independent command execution, and a fail-closed progression decision.
- Added a Git worktree and index fingerprint to detect verification-command changes, including changes to already modified files.
- Disposable Git repositories and a fake CLI cover successful and failed execution, event and result validation, MCP classification, scope mismatches, command failures and timeouts, repository mutations, and unexpected exceptions.
- No real Codex CLI was invoked. The final full suite passed 48 tests with `python3 -m unittest discover -s tests -v` (34 existing and 14 execution gate tests).
- Git inspection cannot prove semantic correctness or detect all ignored, transient, or external filesystem changes. CR-04 must enforce ordered execution and verified predecessor handoff.

## CR-04A — Task-level contracts and predecessor handoff

- Baseline: main at `4ad8b6a78fb4b77b50609a84d1aaad1d6c27f1f0`. Local and remote HEAD matched and the working tree was clean.
- Added explicit task-level scope, verification commands and MCP requirements. Existing single-task contracts remain supported through a narrow adapter.
- Added clean Git transition checks, minimal verified predecessor handoff and prompt preparation without modifying original prompts.
- Disposable Git and fake CLI fixtures cover verified and dirty transitions, mismatched evidence, distinct permissions, immutability and compatibility. No real Codex CLI was invoked.
- The complete suite passed 59 tests with `python3 -m unittest discover -s tests -v` (48 existing, 3 task-contract, 8 task-context tests).
- CR-04B must preserve approved inputs, integrate the effective configuration and prepared prompt, and enforce ordering. No sequential execution or resume was implemented.

## CR-04B — Sequential execution and stop control

- Baseline: main at `a839bd2da72f86a6b88161338f5532894065f72d`. Local and remote HEAD matched and the working tree was clean.
- Added synchronous task-level execution, immutable input snapshots and SHA-256 integrity checks, private prompt and evidence retention, and fail-closed transitions.
- A three-task integration test uses the existing runner and verification gate with a controlled fake CLI and disposable Git repository. It checks order, separate processes, task permissions, predecessor HEAD and prompt handoff.
- Tests also cover changed inputs, invalid later inputs, failed verification, MCP and service failures, timeouts, interruption, dirty transitions, identity and HEAD changes, and evidence retention.
- No real Codex CLI was invoked. The full suite passed 74 tests with `python3 -m unittest discover -s tests -v` (59 existing and 15 sequence tests).
- Git and input checks cannot detect all transient changes. CR-05 must define explicit recovery authorization and independently revalidate repository and input state. No resume is implemented.

## CR-05A — Persistent batch state and atomic checkpoints

- Baseline: main at `6697b053715311ca7c7b36a03b37627321843af1`. Local and remote HEAD matched before implementation.
- Added versioned private JSON checkpoints, explicit task transitions, read-only inspection, atomic replacement and cooperative repository locking.
- Integrated checkpoints with sequential execution. Archived approved inputs, generated prompts, independent decisions and evidence digests remain outside the target repository.
- A failed checkpoint blocks additional launches. A running task left by unexpected termination has an unknown outcome. A verified task remains verified when its successor transition is blocked.
- The complete suite passed 89 tests with `python3 -m unittest discover -s tests -v` (74 existing and 15 new). Tests used disposable repositories and fake CLI fixtures. No real Codex CLI was invoked.
- Whitespace checks passed for tracked and new files. Publication candidates were reviewed for credentials and local runtime data. The credential-bearing URL in the state-store test is synthetic and tests rejection.
- CR-05B remains unimplemented. Resume requires explicit authorization and independent revalidation of the checkpoint, evidence, inputs and live repository. Publication awaits explicit approval.

## CR-05B-1 — Recovery eligibility and explicit authorization

- Baseline: main at `3579987cf73d237d2a63e357032bae27330040d0`. Local and remote HEAD matched before implementation.
- Added read-only recovery assessment and a separately validated, checkpoint-bound resume authorization contract.
- Assessment rechecks archived and original inputs, historical decisions and evidence, the Git commit chain, current repository state and lock availability. An independently retained original manifest path is required because CR-05A did not bind that path in the checkpoint.
- Supported attempted-task cases are limited to explicit pre-turn usage-limit, authentication or network failures with terminated process evidence and unchanged clean Git state. Other uncertain attempts require review.
- The complete suite passed 123 tests with `python3 -m unittest discover -s tests -v` (89 existing and 34 new). Tests used disposable repositories and fake CLI fixtures. No real Codex CLI was invoked.
- Historical files are read only. Checksums do not authenticate a fully rewritten local record. CR-05B-2 must repeat critical checks under the execution lock and create a linked child execution.
- No resume execution was implemented. Publication awaits explicit approval.

## CR-05B-2A — Locked recovery validation and single-use claims

- Baseline: main at `9bcf5ac29a00ad71e6ee19fc074f75ac21ab6b19`. Local and remote HEAD matched before implementation.
- Added process-local repository lock ownership capabilities and repeated recovery validation under the same lock.
- Added a versioned, exclusive, durable parent-associated resume claim. Existing claims and unresolved staging files block reuse.
- The full suite passed 138 tests with `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v` (123 existing and 15 new). Tests used disposable repositories and fake CLI fixtures. No real Codex CLI was invoked.
- Crash and uncertain persistence outcomes require Main PM review. Copied or maliciously rewritten archives remain outside the deduplication guarantee.
- No child checkpoint or resumed execution was implemented. Publication requires separate explicit approval.

## CR-05B-2B-1 — Parent protection and child identity binding

- Baseline: main at `719914460d047253232c82ae41961e84d330c1a5`. Local and remote HEAD matched before implementation.
- Protected claimed parent checkpoints and evidence through cooperating storage interfaces. Claim publication and binding share the parent record lock with storage writes.
- Added exclusive, synchronized child identity reservation under the active repository lock. The durable claim, context snapshots, checkpoint and recovery evidence are revalidated before publication.
- The complete suite passed 155 tests with `PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0 python3 -m unittest discover -s tests -v` (138 existing and 17 new). Disposable fixtures cover duplicate bindings, mutations, persistence failures and process termination. No real Codex CLI was invoked.
- Whitespace and publication-candidate sensitive-information checks passed. No child checkpoint or resumed execution was implemented. Uncertain persistence requires Main PM review. Commit and push await separate approval.

## CR-05B-2B-2 — Child checkpoint V2 and durable storage

- Baseline: main at `dc4532a805600c34145dda35c1e81a46b47dd056`. Local and remote HEAD matched before implementation.
- Added a separate V2 checkpoint contract and exclusive child initialization using the existing durable binding and active repository lock.
- Preserved original inputs, initial HEAD, verified parent evidence and the resume frontier. Child updates enforce immutable lineage, ordered transitions and monotonic revisions.
- The complete suite passed 176 tests with `PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0 python3 -m unittest discover -s tests -v` (155 existing and 21 new).
- Disposable fixtures covered initialization, mutation and lock rejection, duplicate directories, persistence failures and V1 separation. No real Codex CLI was invoked.
- V2 recovery assessment, recursive lineage verification and resumed execution remain deferred. Commit and push require separate approval.

## CR-05B-2B-3A — Read-only recursive lineage verification

- Baseline: main at `40d9fd619843f070980cead9d10b7ab6ab2c66a8`. Local and remote HEAD matched before implementation.
- Added read-only V2 ancestry, original approval, claim and binding, inherited evidence and historical HEAD verification. The traversal is limited to 32 checkpoints.
- The full suite passed 193 tests with `PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0 python3 -m unittest discover -s tests -v` (176 existing and 17 new).
- Disposable Git fixtures covered synthetic multigeneration provenance, tampering, unsafe paths, staging records, lock ownership and read-only behavior. No real Codex CLI was invoked.
- Lineage verification grants no recovery authorization. V2 eligibility, claim consumption and resumed execution remain deferred. Publication awaits explicit approval.

## CR-05B-2B-3B-1 — Execution record locking and claimed V2 protection

- Baseline: main at `cec55b8f57cf1b7fe8fe1db5b76c94c6003ff79b`. Local and remote HEAD matched before implementation.
- Added canonical record resolution for V1, V2 and nested record boundaries. Evidence directories inherit their enclosing record's lock.
- Unified storage and existing V1 claim/binding publication on the same nonblocking record lock. Repository ownership is validated before acquiring V2 record locks. Legacy V1 storage operations may omit the repository lock.
- Claimed V2 records and unresolved recovery or child staging records reject checkpoint and evidence writes. No controls are reset or cleaned up automatically.
- The final full suite passed 200 tests with `PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0 python3 -m unittest discover -s tests -v` (193 existing and 7 new). The run took 330.014 seconds. Four targeted tests also passed after strengthening synthetic control and process contention assertions.
- Disposable fixtures covered record resolution, lock ownership and contention, claim/binding protection and preservation of existing bytes. No real Codex CLI or resumed execution was invoked.
- V2 claim issuance, binding issuance, recovery eligibility and grandchild initialization remain disabled. Commit and push await separate Main PM approval.

## CR-05B-2B-3B-2A — Deterministic V2 checkpoint persistence

- Baseline: main at `bc8a1f5c0b0b28085f71d71ec4da99c95a3004b3`. Local and remote HEAD matched before implementation.
- Restricted V2 saves to separate start, decision, verification, task-stop and batch-end events. No-op, repeated, combined and stale saves are rejected.
- Added `child_state_store.validate_revision(state)` to validate exact revision counts, excluding inherited tasks. Existing V2 checkpoints are never migrated automatically.
- The focused child-store tests passed 33 tests, followed by one additional passing boundary and legacy-revision test. The complete suite passed 206 tests with `PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0 python3 -m unittest discover -s tests -v` in 344.587 seconds.
- Disposable fixtures covered multiple verified tasks, interruption and failure sequences, immutable controls, persistence failure and V1 regression. No real Codex CLI was invoked.
- Revision consistency alone cannot establish historical evidence or recovery safety. V2 recovery eligibility remains unimplemented. Commit and push await separate Main PM approval.

## CR-05B-2B-3B-2B — Read-only V2 recovery eligibility

- Baseline: main at `b50c59ca089a2a3bc1b82640ecfda9077f687b0f`. Local and remote HEAD matched before implementation.
- Added schema-aware assessment, reusing V2 revision and recursive lineage validation under the repository lock. V1 assessment and authorization remain available.
- Focused recovery tests passed 47 tests, and two additional targeted checks passed. The full suite ran 220 tests in 431.207 seconds with one failure.
- The failure is `tests/test_lineage_verifier.py:328`. Its previous assertion requires a valid V2 checkpoint to remain ineligible, conflicting with this task's approved eligibility behavior. That test file is outside the authorized change scope and was left unchanged.
- Main PM approval is needed to update the obsolete assertion and rerun the complete suite. Publication remains blocked. No real Codex CLI, V2 claim issuance or resumed execution was invoked.

## CR-05B-2B-3B-2B-R1 — Legacy lineage test contract alignment

- Confirmed the existing fixture is eligible with T-01 inherited, T-02 unstarted and the recovery HEAD equal to the parent verified HEAD and current Git HEAD.
- Updated the obsolete lineage test expectation to ELIGIBLE. The test retains V1 separation and evidence checks, and now checks the assessment's read-only behavior and prevents execution, verification commands, claim publication, binding and initialization.
- Focused lineage and recovery tests passed 65 tests. The complete suite passed 220 tests in 413.536 seconds with no failures, errors or skips.
- No production implementation changes were made for R1. Commit and push await separate approval.

## CR-05B-2B-3B-3 — V2 resume claim and child binding

- Baseline: main at `34391510e5da469c6189122dfa65a13ac3da5052`. Local and remote HEAD matched before implementation.
- Extended the existing claim schema to canonical V2 parents. Issuance reassesses eligibility under the repository and exact record locks.
- Active V2 claims are revalidated against the retained context, durable controls, recursive lineage, approved inputs and live Git state. The ordinary eligibility assessment continues to reject claimed records.
- Child binding reserves an exclusive UUID for the immediate parent. No descendant checkpoint or execution is created. Uncertain publication and existing controls require review.
- The final complete suite passed 230 tests with `PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0 python3 -m unittest discover -s tests -v` in 480.252 seconds. Disposable fixtures cover concurrent claims, failed synchronization, recursive ancestry and immutable claimed records.
- Final focused claim and binding tests passed 42 tests in 130.251 seconds.
- An earlier focused run exposed a compatibility issue with the V1 claim check's call signature. The call was corrected and the regression and full suite passed. No real Codex CLI or resumed execution was invoked.
- Commit and push await separate Main PM approval.

## CR-05B-2B-3B-4B-1 — Shared parent and inheritance resolution

- Baseline: main at `31b0d1caeada1608a7557921d595d4439b92827a`.
- Added read-only canonical parent, original approved input, inherited prefix and prospective generation resolution. Existing lineage verification supplies actual V2 evidence origins.
- The caller retains the existing repository lock. No initialization, persistence, claim or binding behavior was enabled or changed.
- Six focused tests passed on disposable repositories. The final full unittest suite passed 236 tests in 494.688 seconds with `PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0 python3 -m unittest discover -s tests -v`.
- Focused coverage includes V1/V2 paths, invalid revisions and locks, modified inputs, mixed provenance, tampering and the prospective depth limit. No real Codex CLI was invoked.
- V2-parent initialization and multigeneration persistence remain disabled. Commit and push await separate Main PM approval.
