# Manager Phase 6 corrective hardening status

This is a local corrective candidate on `manager-backend`, based on commit
`afd70db437cd93159ca0333df12e075a1c996dc0`. It is not published and is not a
joint Diagnosis integration. The Diagnosis developer's separately named
`READINESS_REVIEW.md` was not present in the supplied attachment, local tree, or
the published Diagnosis commit tree. The attached blocker report and the branch's
`DIAGNOSIS_MANAGER_HANDOFF.md` / `DIAGNOSIS_D4_INTEGRATION_PLAN.md` were used.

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

## Verification status and publication gate

Verified on Python 3.12.4 (`C:\Users\delvi\AppData\Local\Python\pythoncore-3.12-64\python.exe`)
using a fresh disposable external venv (`py312-pkg-test`, preserving
`backend/.venv` untouched) installed via `pip install -e ".[dev]"`:

- Editable install (`pip install -e ".[dev]"`): **succeeded** (exit code 0);
  application imports, `pytest`, and `ruff` verified.
- Full backend pytest suite (`pytest tests/ -v`): **117 passed, 0 failed, 0 skipped**
  (including migration tests, runtime SQLite foreign-key test, independent-session
  concurrency tests, `test_8_human_approval`, `test_9_human_rejection`, and
  authentication/authorization regression tests).
- Ruff lint (`ruff check .`): **All checks passed** (0 errors).
- Ruff format (`ruff format --check` on all modified Python files): **passed**;
  repo-wide `ruff format --check .` reports **16 files would be reformatted, 48 files already formatted**
  (13 unmodified baseline `.py` files and 3 `.md` files; exit code 1).
- Alembic (`alembic upgrade head` + `alembic check` on disposable SQLite DB):
  **No new upgrade operations detected.**
- `git diff --check`: passed with 0 whitespace errors.

Remaining blockers before publication/integration:

1. Repo-wide `ruff format --check .` has 16 unformatted files (13 unmodified
   baseline `.py` files and 3 `.md` files).
2. Actual isolated Diagnosis worker (`IsolatedDiagnosisWorker`) and Live Code RAG
   integration remain incomplete and untested; D4C.2/D4C.3 and joint integration
   remain gated on mutual approval of the worker bridge contract and Manager review.

No commit, push, branch creation, migration against a project database, or
Diagnosis/main modification was performed.
