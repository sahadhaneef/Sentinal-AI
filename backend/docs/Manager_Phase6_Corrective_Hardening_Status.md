# Manager Phase 6 corrective hardening status

This is a cumulative Manager Phase 6 corrective candidate on `manager-backend`.
Published/committed Manager `HEAD` is `c573a18` (building on prior baseline
`afd70db437cd93159ca0333df12e075a1c996dc0`), with newer local, **unpublished**
changes in `backend/app/services/diagnosis_supervisor.py`,
`backend/tests/test_diagnosis_supervisor.py`, and the two Phase 6 review
documents. It is not a joint Diagnosis integration. The Diagnosis developer's
separately named `READINESS_REVIEW.md` was not present in the supplied
attachment, local tree, or the published Diagnosis commit tree. The attached
blocker report and the branch's `DIAGNOSIS_MANAGER_HANDOFF.md` /
`DIAGNOSIS_D4_INTEGRATION_PLAN.md` were used.

## Corrections in this candidate

- `app/api/v1/auth.py`: login requires configured username/password pairs and
  assigns roles from server settings. A request `role` is ignored; credentials
  are never committed. Empty account settings disable login. The session signing
  key is generated randomly per process when unset; a configured 32+ character
  secret is needed to keep sessions valid across restarts or multiple workers.
- `app/core/security.py`, `app/main.py`: development no longer grants an
  unauthenticated reviewer or skips CSRF checks. Invalid, tampered, expired,
  future-dated and legacy role-less session claims fail closed. The automatic
  privileged cookie middleware was removed.
- `app/api/v1/approvals.py`: patch approval requires `patch:approve`; applying
  requires the distinct `patch:apply` permission. Existing exact-candidate,
  human approval and Apply state checks remain in the Manager service.
- `app/services/manager.py`: Repair now requires an active unfinished run,
  current run state, exact Diagnosis/run ID, an immutable revision and snapshot
  match, a final persisted approval matching the revision and digest, canonical
  digest recomputation, matching provenance, and the accepted invocation linked
  to that Diagnosis. Review state changes use conditional run and active-incident
  updates in the decision transaction.
- `app/diagnosis/worker.py`: `RegisteredDiagnosisAgent.diagnose(...)` delegates to
  `execute_trusted(...)` so the registered agent satisfies both `AgentProtocol`
  and `TrustedDiagnosisWorker`.
- `app/services/diagnosis_supervisor.py`: invocation admission commits before
  manifest validation; verified reader construction and context loading end in
  a commit before worker inference. Failure execution writes are conditioned on
  winning the invocation state compare-and-set, `mark_invocation_failed`
  preserves already-cancelled/superseded invocations without rolling back
  external cancellation state, and failure lifecycle changes cannot advance a run
  if the invocation is stale, superseded, or already accepted. Successful
  execution completion is also conditionally fenced.
- `app/services/manager.py`: unreachable legacy stub code after the fail-closed
  return in `run_diagnosis_stage` was removed.
- `app/db/session.py`: SQLite foreign keys are enabled on every operational
  DBAPI connection. Tests install the same hook and include an invalid-reference
  regression.
- `app/diagnosis/contracts.py`: portable path validation now rejects C1 controls
  as well as C0/DEL controls and reserved Windows device names.
- `backend/pyproject.toml`: SQLAlchemy's asyncio extra is declared (bringing in
  greenlet), `build-backend` is set to `setuptools.build_meta` with
  `[tool.setuptools.packages.find] include = ["app*"]`, and `pip install -e ".[dev]"`
  succeeds in a fresh Python 3.12 environment. There is no backend lockfile in
  this repository.
- `tests/test_integration.py`: `test_8_human_approval` and `test_9_human_rejection`
  now execute the complete workflow (`POST /workflow/diagnose` → `409 DIAGNOSIS_APPROVAL_REQUIRED`
  gate → `POST /diagnosis/review` → `POST /workflow/repair` → `POST /workflow/test`
  → `409 APPROVAL_REQUIRED` gate → `POST /decision` → `POST /apply` as `operator`,
  and `403` when `reviewer` attempts `/apply`) using the controlled `_Worker` and
  an isolated `tmp_path` demo workspace for `app_demo`.
- `tests/test_dispatcher_and_concurrency.py`: includes file-backed SQLite
  independent-session concurrency tests (`test_independent_sessions_concurrent_diagnosis_acceptance_and_review`
  and `test_independent_sessions_concurrent_job_claim_and_patch_approval`) with
  `PRAGMA foreign_keys=ON`.

## Proposed worker bridge for mutual approval

The contract below preserves the Diagnosis D4B isolated worker. It is a proposal
for both developers to approve before adapter work or registration; it does not
authorize importing Diagnosis into Manager or running it in Manager's process.

### Exact boundary status

The names in the illustrative sketch below are not all implemented Manager
types. The exact Manager-side DTOs in this candidate are
`InvocationAdmissionDTO`, `TrustedDiagnosisContext`, `DiagnosisReadersBundle`,
and `TrustedDiagnosisOutcome` in `app/diagnosis/contracts.py` and
`app/diagnosis/worker.py`. `DiagnosisInvocationContextDTO`,
`DiagnosisReaderSnapshotDTO`, `DiagnosisRequest`, `WorkerOutcome`,
`diagnose_from_manager()` and the spool bundle are proposed Diagnosis-side wire
contract names. Diagnosis must review these exact fields and signatures before
either side implements the adapter. No live database session, engine, ORM
instance, callback closing over a session, or open transaction may cross into
the child process.

### Proposed exact DTO and call contract

All wire models are strict, frozen, reject unknown fields, and encode to UTF-8
JSON. Byte content is stored as files in the bundle (not base64 in JSON).
Every request field below is copied from a Manager-validated admission or
Manager-owned incident/artifact records; caller-supplied Diagnosis fields cannot
override it.

```python
@dataclass(frozen=True)
class DiagnosisInvocationContextDTO:
    admission: InvocationAdmissionDTO
    error_type: str
    error_message: str
    selected_log: str
    selected_log_artifact_id: str | None

@dataclass(frozen=True)
class DiagnosisReaderSnapshotDTO:
    admission: InvocationAdmissionDTO
    registration: RegisteredRevisionDTO
    manifest_entries: tuple[SourceManifestFile, ...]
    artifact_metadata: tuple[AuthoritativeArtifactMetadataDTO, ...]
    bundle_root: str                  # private Manager-issued spool path/handle
    manifest_sha256: str
    bundle_sha256: str                # SHA-256 of canonical manifest bytes

async def diagnose_from_manager(
    request: DiagnosisRequest,
    worker: IsolatedDiagnosisWorker,
    *,
    context: DiagnosisInvocationContextDTO,
    readers: DiagnosisReaderSnapshotDTO,
    deadline_monotonic: float,
) -> WorkerOutcome: ...
```

The existing Diagnosis `DiagnosisRequest` remains the typed domain request; its
adapter mapping is: `incident_id`, `run_id`, `application_id`, and immutable
`repository_revision` from admission; error type/message and selected log from
the context DTO; manifest and content scope from the snapshot DTO. The adapter
must assert the request's identity/revision fields equal the admission before
launch. The process call remains
`IsolatedDiagnosisWorker.diagnose(request, *, deadline)` with the translated
monotonic deadline. Proposed `diagnose_from_manager` is the Diagnosis-side
adapter facade around that call, not a Manager implementation.

The current Manager result equivalent is `TrustedDiagnosisOutcome`; the
Diagnosis native result remains `WorkerOutcome`, carrying `QualityResult` or a
typed `ExecutionFailure`. The adapter serializes only JSON-safe strict DTOs:
result status/outcome, hypotheses, facts, verified citations, confidence,
uncertainty and suggested direction; provenance includes provider/model,
retrieval status/reason, query hash, embedding profile, source/revision hashes,
verified evidence IDs, quality findings, and duration. Non-finite numbers,
unknown fields, raw exceptions, and unbounded strings are rejected. Manager
revalidates all citations/content against its authoritative readers and commits
the accepted diagnosis, provenance, execution and workflow event atomically.

### Spool bundle format, ownership, and verification

Manager creates a fresh private directory for each `(invocation_id,
attempt_number, snapshot_id)` under a configured spool root with restrictive
directory/file permissions. It never derives a path from untrusted identifiers;
it uses a random directory name and records its handle in a Manager-owned
in-memory launch record. Manager reads source bytes only through its scoped
readers, verifies declared size and SHA-256, and writes the bytes with exclusive
create semantics. Layout:

```text
<random-private-dir>/
  request.json                 # admission scope, attempt and context IDs
  manifest.json                # exact validated source manifest bytes
  bundle-manifest.json         # canonical JSON, schema sentinel.spool.v1
  files/<sha256>               # immutable verified source/artifact bytes
```

`bundle-manifest.json` contains the invocation, execution, run, incident,
attempt, revision, snapshot IDs; manifest digest; and sorted entries of
`{relative_path, artifact_id, sha256, size_bytes, content_type, role}`. `role`
is `source` or `incident_artifact`. Canonicalization is UTF-8 JSON with sorted
keys, compact separators, no NaN/Infinity, and a trailing newline excluded
from the digest. `bundle_sha256` is the SHA-256 of those canonical bytes. The
digest is passed in the out-of-band launch DTO, so replacing both bundle and
its internal manifest cannot silently change the expected value.

The child receives the directory handle and expected digest, opens files only
relative to the held directory descriptor (no symlink following), rejects
absolute paths, `..`, duplicate/case-colliding names, symlinks, hard links,
unexpected files, oversized files, and mismatched invocation/attempt/snapshot
scope. It recomputes the canonical bundle digest and each file's size/SHA-256
before exposing in-memory scoped readers. Expected hashes come independently
from Manager's verified source manifest and authoritative artifact metadata,
not from the worker's bundle. It rejects a manifest entry whose content hash
does not match that independent metadata. A bundle is single-use and attempt
bound; a retry gets a fresh invocation ID, attempt 2 and fresh spool directory.
Stale handles are rejected by checking the parent launch record and exact scope.

Manager owns creation, validation, permissions and deletion. The child may read
but may not mutate the bundle. Manager keeps it until process termination and
reaping, then removes it in `finally`; on cancellation/timeout Manager signals
cancellation, waits a bounded grace period, terminates, then kills if needed,
reaps the process, closes pipes/descriptors, and removes the directory. Startup
failure and partial preparation use the same cleanup. A startup janitor may
remove only directories carrying a Manager-owned marker and older than the
maximum stage window; it must never follow symlinks.

### Deadline, cancellation, retry and failure rules

Admission stores one absolute UTC `deadline_at`, at most 120 seconds from stage
admission. Every preparation, manager read, serialization, child startup,
bundle retrieval/verification, inference, result retrieval/validation, process
reaping and cleanup consumes that same budget. Before each phase Manager
computes `remaining = deadline_at - utc_now`; if exhausted it stops. At child
launch Manager converts remaining once to `deadline_monotonic =
monotonic() + remaining`; it sends that absolute monotonic deadline and never
resets it for a retry. The 30-second configurable LLM socket timeout is capped
by remaining stage time. Cleanup is attempted within the same budget; if it
cannot finish before expiry, Manager continues forced termination/reaping and
records timeout rather than accepting output.

Cancellation is Manager-owned: it marks the invocation cancel-requested, sends
a cooperative cancellation message/event to the child, then escalates to
terminate/kill and reaps. The adapter maps `CancelledError`/explicit cancel to
`CANCELLED`; it must not claim cancellation of server-side Ollama inference.
Manager alone retries once, only for `TRANSIENT_PROVIDER`, `NETWORK`, or
`PROVIDER_TIMEOUT`, only while the original absolute deadline remains, with a
new invocation/execution identity and attempt number 2. Diagnosis must not
retry or persist Manager operational state. Configuration, malformed provider
response, invalid request/context/revision/artifact/citation, insufficient or
conflicting evidence, cancellation, deadline, capacity, startup and worker
protocol failures are terminal. Late, cancelled, superseded or stale results
are rejected by Manager's current-invocation compare-and-set and deadline
check. Worker process termination does not prove that remote Ollama inference
stopped.

### Total stage deadline caveat

This is the proposed cross-process accounting contract. The current candidate
enforces the 120-second timeout around the worker call and fences admission and
acceptance, but its detached-reader/bundle preparation occurs before that
`asyncio.wait_for` block. Therefore the current implementation does not yet
demonstrate that preparation and cleanup are inside the 120-second wall-clock
budget. The Diagnosis adapter and Manager supervisor must be changed and tested
to enforce the full end-to-end budget before claiming this requirement met.

```python
@dataclass(frozen=True)
class DiagnosisInvocationContextDTO:
    admission: InvocationAdmissionDTO
    error_type: str
    error_message: str
    selected_log: str
    selected_log_artifact_id: str | None

@dataclass(frozen=True)
class DiagnosisReaderSnapshotDTO:
    admission: InvocationAdmissionDTO
    registration: RegisteredRevisionDTO
    manifest_entries: tuple[SourceManifestFile, ...]
    artifact_metadata: tuple[AuthoritativeArtifactMetadataDTO, ...]
    content_bundle_handle: str
    content_bundle_sha256: str

async def diagnose_from_manager(
    request: DiagnosisRequest,
    worker: IsolatedDiagnosisWorker,
    *,
    context: DiagnosisInvocationContextDTO,
    readers: DiagnosisReaderSnapshotDTO,
    deadline_monotonic: float,
) -> WorkerOutcome: ...
```

Manager owns admission, the absolute 120-second wall-clock deadline, conversion
to a remaining monotonic budget at worker launch, cancellation persistence,
process creation/termination/reaping, a single eligible transient retry under
the same absolute deadline, evidence revalidation, and the atomic acceptance
transaction. `InvocationAdmissionDTO` remains the Manager-issued immutable scope.
The context builder reads authoritative incident/error/log fields and constructs
the typed `DiagnosisRequest`; client body fields never override these values.

The published Diagnosis worker currently accepts a typed `DiagnosisRequest` and
absolute monotonic `deadline`, then returns `WorkerOutcome`. Its work-item JSON
frame is limited to 256 KiB, below the Manager snapshot limit. The proposal is
for the Diagnosis-side adapter to accept a Manager-created, per-invocation
read-only spool bundle: Manager first fetches and verifies bounded bytes through
its scoped readers, writes the detached immutable bundle, binds its SHA-256 in
`DiagnosisReaderSnapshotDTO`, and passes the opaque handle to the isolated
process. The child validates the bundle and uses in-memory scoped readers; it
does not open Diagnosis's standalone repository factory. Manager deletes the
spool only after process exit and reaping.

The worker process receives only serialized immutable DTOs and that Manager-made
read-only bundle handle, never an ORM object, `AsyncSession`, Manager engine, or
open transaction. Diagnosis owns `IsolatedDiagnosisWorker`, typed request
validation, reasoning/Code RAG, evidence quality checks, and the rich internal
`WorkerOutcome`; it does not persist workflow/audit records in Manager's DB.

The outcome contract reuses the actual Diagnosis types:

```python
ManagerAcceptedOutcome = (
    WorkerOutcome(quality: QualityResult, failure: None)
    | WorkerOutcome(quality: QualityResult, failure: ExecutionFailure)
    | WorkerOutcome(quality: None, failure: ExecutionFailure)
)
```

`QualityResult` retains hypotheses, facts, verified citations, provider,
retrieval, source hashes and quality reasons. Manager rechecks citations against
its authoritative readers and persists the accepted
Diagnosis, provenance, execution and workflow event atomically. Failure outcomes
carry safe structured codes, never raw exceptions. Process termination does not
claim to stop inference already running inside an external model server.

The Diagnosis-side developer owns the adapter from these serialized DTOs to the
existing typed `DiagnosisRequest`, the detached reader implementations and
worker-process serialization. The Diagnosis backend stays independent and its
D4B boundary and 30-second configurable LLM socket timeout remain intact. The
Manager stage budget stays 120 seconds, with at most one eligible transient
retry before the original absolute deadline.

## Final total-stage deadline correction

The follow-up deadline correction in `app/services/diagnosis_supervisor.py`
starts one monotonic deadline before Manager invocation admission and persists
the corresponding UTC deadline for database fencing. The same monotonic
deadline is used for attempt 1 and the existing single eligible retry; retry
admission carries forward the original persisted UTC deadline. Remaining time
now bounds admission, current-invocation checks, detached-reader preparation,
worker execution, result-current checks, the operational read-transaction
commit, and atomic result acceptance. A preparation timeout cancels the
preparation coroutine, marks the invocation timed out, and prevents worker
launch. Acceptance retains the existing conditional database CAS and deadline
predicate, so results that are late or superseded cannot be accepted.

The timeout uses `asyncio.wait_for`, which propagates cancellation to
cooperative async operations. Synchronous reader/hash/citation validation work
cannot be interrupted while it is running on the event loop; the result is
checked against the remaining deadline before later async steps and again by
the atomic acceptance deadline/fencing checks. No spool-bundle implementation
was added by this correction; the bridge remains a separately gated proposal.

Focused verification added to `tests/test_diagnosis_supervisor.py` covers
deadline expiry and cancellation during reader preparation, identical original
deadlines across both retry attempts, cancellation fencing, and rejection of
stale worker output. See the current turn's verification record for actual
commands and results.

## Verification status and publication gate

Verified on Python 3.12.4 (`C:\Users\delvi\AppData\Local\Python\pythoncore-3.12-64\python.exe`)
using a fresh disposable external venv (`py312-pkg-test`, preserving
`backend/.venv` untouched) installed via `pip install -e ".[dev]"`:

- Editable install (`pip install -e ".[dev]"`): **passed** (exit code 0);
  application imports, `pytest`, and `ruff` verified.
- Full backend pytest suite (`pytest tests/ -q`): **120 passed, 0 failed, 0 skipped**
  (exit code 0; including migration tests, runtime SQLite foreign-key test,
  independent-session concurrency tests, `test_8_human_approval`,
  `test_9_human_rejection`, and authentication/authorization regression tests).
- Focused supervisor tests (`pytest tests/test_diagnosis_supervisor.py -q`):
  **13 passed, 0 failed, 0 skipped** (exit code 0).
- Ruff lint (`ruff check .`): **All checks passed** (0 errors, exit code 0).
- Ruff format (`ruff format --check` on changed Python files `app/services/diagnosis_supervisor.py` and `tests/test_diagnosis_supervisor.py`): **passed** (`2 files already formatted`, exit code 0);
  repo-wide `ruff format --check .` reports **16 files would be reformatted, 48 files already formatted**
  (13 unmodified baseline `.py` files and 3 `.md` files; exit code 1).
- Alembic (`alembic upgrade head` + `alembic check` on disposable SQLite DB):
  **No new upgrade operations detected** (exit code 0).
- `git diff --check`: **passed** with 0 whitespace errors (exit code 0).

Remaining blockers before publication/integration:

1. Repo-wide `ruff format --check .` has 16 unformatted files (13 unmodified
   baseline `.py` files and 3 `.md` files).
2. Actual isolated Diagnosis worker (`IsolatedDiagnosisWorker`) and Live Code RAG
   integration remain incomplete and untested; D4C.2/D4C.3 and joint integration
   remain gated on mutual approval of the worker bridge contract and Manager review.

No commit, push, branch creation, migration against a project database, or
Diagnosis/main modification was performed.

## Current release reconciliation (2026-12-12)

This section supersedes earlier implementation, test-count, and formatter
statements above where they conflict with the current `manager-backend`
worktree. Earlier counts and dispositions remain as historical records.

### Current corrective controls

- Repair dispatch and result acceptance are fenced by the job/incident/run
  binding, worker ID, lease generation, active status, cancellation flag and
  lease expiry. Conditional updates keep the lease check and final workflow
  state change in one transaction. Repair success, agent failure, malformed
  output, lease expiry, reassignment and cancellation have regression coverage.
- Approval and Apply require the candidate to belong to the active run and be
  its latest candidate. Approval requires `validated`; Apply requires
  `approved`. Active-run/run-state/candidate-state updates are conditional.
- `start_run` and `cancel_workflow` use the existing `workflow:run`
  permission. The role map grants it to reviewer, admin and operator, not
  viewer.
- Dispatcher failure/retry, completion and task-cancellation writes use one
  conditional update bound to the original job ID, worker ID and lease
  generation, requiring an active status, no cancellation request and an
  unexpired lease. Stale or cancelled workers cannot overwrite a newer claim.
- Diagnosis result admission and acceptance use Manager-side absolute stage
  deadlines, cancellation/supersession checks and conditional database
  acceptance. `asyncio.wait_for` bounds Manager's async operations and worker
  call; the same original deadline applies to its eligible retry.

### Diagnosis timeout boundary and limitations

The Manager-configured stage budget defaults to 120 seconds. Manager checks
remaining time around asynchronous preparation, worker execution and result
acceptance. It passes a remaining `request_timeout_seconds` value to a
configured worker adapter and applies its own `asyncio.wait_for` boundary.
This is Manager-side coroutine/deadline enforcement. The repository does not
verify that an external Diagnosis or LLM provider uses that value to configure
its HTTP socket/request timeout, nor that a remote inference stops after
cancellation. Do not describe a 30-second provider socket timeout as enforced
unless that provider implementation and its runtime behavior are separately
verified.

Independent-session concurrency coverage uses SQLite. Cross-database locking
and production database behavior have not been verified. The isolated
Diagnosis provider/Live Code RAG integration remains external and unverified.

### Current verification

- Full backend suite: **151 passed** (latest run after dispatcher fencing).
- Focused Diagnosis supervisor and dispatcher/concurrency suites: **49 passed**.
- Ruff lint: **passed**.
- Ruff formatting check on changed Python files: **passed**.
- `git diff --check`: **passed**.
- The existing Phase 6 migration was previously checked using fresh-database
  upgrade, downgrade, re-upgrade and Alembic check. The dispatcher correction
  adds no schema changes, so no additional migration check was necessary.
- Repository-wide format check still reports 16 files. Fifteen are unchanged
  tracked files; `docs/Manager_Phase6_Corrective_Hardening_Status.md` was
  already modified before the corrective changes. None of the changed Python
  files require formatting. No unrelated files were reformatted.

## Final Phase 6 verification (2026-12-16)

Candidate preserved: `0319cdc32e7902fa0c0b248a827b53b50879c7c7`. Exact-candidate Windows Python 3.12 verification in a detached worktree completed the full backend suite (**155 passed**), focused supervisor plus dispatcher/concurrency suites (**52 passed**), migration regressions (**4 passed**) and Ruff lint. Ruff formatting initially identified four committed Python files; the follow-up formats those files and adds the revision-revocation review fence plus regression coverage. The final post-follow-up suite and schema checks are recorded below after rerun.

The acceptance/revocation order is a conditional write to the same registered revision row in the transaction. If revocation wins, acceptance fails closed. If acceptance wins, later review serializes on that row and Repair rechecks the active registration before dispatch. A result rejected at acceptance records invocation failure and an incident event, without changing active workflow state. Independent-session tests use SQLite; production-database lock behavior is unverified.

Worker bridge contract: keep the original absolute stage deadline across retries and use it for Manager's outer remaining-time wait. Pass `request_timeout_seconds` separately as the provider socket/request cap. Retry at most once, only for an eligible transient failure and before total-stage expiry. Do not retry cancellation or superseded execution. The provider socket timeout does not guarantee a strict complete HTTP request duration. The actual integrated worker bridge remains outside this correction.

Linux Python 3.12 verification was unavailable because WSL is not installed. No D4C.2/D4C.3 work or joint integration branch was started.

### Final post-correction results (2026-12-16)

- Shared-worktree full backend suite: **159 passed**. The run includes the pre-existing local Manager/concurrency edits and the Phase 6 follow-up.
- Focused Diagnosis supervisor plus dispatcher/concurrency suites: **56 passed**; direct Phase 6 migration tests: **4 passed**.
- Ruff lint: passed. Ruff format check: **5 changed Python files already formatted**. `git diff --check`: passed.
- Disposable SQLite `alembic upgrade head`: passed through `a7c3e91f4b02`; `alembic check`: **No new upgrade operations detected**. The disposable database was removed.
- New authoritative-boundary tests reject missing generation, expired lease, reclaimed generation, and registered revision revocation; rejection audit is retained and run/incident remain in their current `diagnosing` state. A post-acceptance revocation blocks review approval.
- Linux verification remains unavailable because WSL is not installed. The integrated Diagnosis adapter/provider and non-SQLite production locking remain unverified.
