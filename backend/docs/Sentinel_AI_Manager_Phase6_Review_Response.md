# Sentinel AI Manager Phase 6 Review Response

Review baseline: published Manager commit `c573a18` (building on prior baseline `afd70db437cd93159ca0333df12e075a1c996dc0`).

This is a cumulative corrective candidate on `manager-backend` with newer local, **unpublished** changes in `backend/app/services/diagnosis_supervisor.py`, `backend/tests/test_diagnosis_supervisor.py`, and the two Phase 6 review documents. No changes were committed, pushed, merged, or made to `main`, `Diagno-Agent`, or `Repair-Agent-Integration`. The Manager-to-Diagnosis bridge remains a proposal pending review by both developers; D4C.2, D4C.3, and joint integration remain on hold.

## 1. The two skipped tests

At the published baseline, both tests are in `backend/tests/test_integration.py`:

| Test | Skip reason in source | Classification and coverage |
| --- | --- | --- |
| `test_8_human_approval` | `Incident in state {inc['status']}, not awaiting_approval` | Conditional on the state reached by `workflow/run-all`; it covers approving the most recent patch candidate after the automated workflow. |
| `test_9_human_rejection` | `Incident in state {inc['status']}, not awaiting_approval` | Conditional on the state reached by `workflow/run-all`; it covers rejecting the most recent patch candidate after the automated workflow. |

The exact source condition in each test is `if inc["status"] != "awaiting_approval"`, followed by `pytest.skip(f"Incident in state {inc['status']}, not awaiting_approval")`. The skipped state is therefore a runtime value. No pytest transcript or retained output containing that interpolated value was available in this workspace, so the actual state values cannot be reported as fact. The historical handoff records `99 passed, 2 skipped`, but does not include the skip reasons or values.

These are workflow-state-dependent skips, not intentional skips or explicit environment/dependency skips. In the current local candidate, both `test_8_human_approval` and `test_9_human_rejection` have been rewritten to use the controlled `_Worker` and an isolated `tmp_path` demo workspace (`app_demo`) and now execute and pass the complete workflow (`POST /workflow/diagnose` → `409 DIAGNOSIS_APPROVAL_REQUIRED` gate → `POST /diagnosis/review` → `POST /workflow/repair` → `POST /workflow/test` → `409 APPROVAL_REQUIRED` gate → `POST /decision` → `POST /apply` as `operator` / blocked `409` after rejection). The original skip source was inspected at the published commit before relying on those edits.

## 2. Git state and local changes

- Branch: `manager-backend`
- HEAD: `c573a18` (`Harden Phase 6 manager backend integration`, building on `afd70db437cd93159ca0333df12e075a1c996dc0`)
- Additional local, **unpublished** changes on top of `c573a18`:

```text
M backend/app/services/diagnosis_supervisor.py
M backend/docs/Manager_Phase6_Corrective_Hardening_Status.md
M backend/docs/Sentinel_AI_Manager_Phase6_Review_Response.md
M backend/tests/test_diagnosis_supervisor.py
M skills-lock.json
```

`git diff --check` completed without whitespace errors (exit code 0); Git emitted line-ending conversion warnings for modified files.

## 3. Authentication remediation

### Design

Roles are assigned from server-configured account records after a username/password pair is checked. A role sent in the login request is ignored. An empty configured account set disables login. Signed sessions use an application secret; absent configuration gets a random per-process key, so operators must configure a stable key across restarts and workers. This is application-level credential handling, not a real trusted identity provider and not production-grade authentication.

Automatic reviewer sessions are permitted only when both `APP_ENV=development` and the explicit `DEVELOPMENT_AUTO_REVIEWER_SESSION=true` switch are set. The default is false. The cookie is signed and has CSRF protection; invalid existing session cookies do not trigger fallback access.

Authorization is checked at the action routes: diagnosis review requires `diagnosis:review`; patch approval requires `patch:approve`; patch application requires `patch:apply`; workflow execution endpoints require `workflow:run`. The role map grants reviewer diagnosis-review and patch-approval permissions, admin includes those plus patch application, operator can run workflows and apply patches but cannot review Diagnosis or approve patches, and viewer is read-only. Existing candidate, state, and explicit human-approval checks remain in the Manager service.

### Changes and regression coverage added

The local candidate updates login/session handling, adds the explicit development-only reviewer switch, adds action-level permission checks (`diagnosis:review`, `patch:approve`, `patch:apply`, `workflow:run`), and adds regression coverage for caller-selected role escalation, unconfigured accounts, invalid signed claims, unauthenticated callers in both development (default `development_auto_reviewer_session=False`) and production (`app_env="production"`), unauthorized Diagnosis review, unauthorized repair, patch approval versus application, and the development-session setting. All security regression tests executed and passed under Python 3.12.4.

## 4. Manager-to-Diagnosis contract review

### Exact proposed bridge contract for Diagnosis-side review

The full proposed contract, including exact candidate DTO fields and function
signature, deterministic spool layout, ownership, independent hash validation,
safe path handling, cleanup, typed request/result mappings, cancellation, retry
classification and full-stage deadline accounting is documented in
`Manager_Phase6_Corrective_Hardening_Status.md` under “Proposed worker bridge
for mutual approval.” That document distinguishes current Manager types from
proposed Diagnosis adapter types. Its key exact points are:

- `InvocationAdmissionDTO`, `TrustedDiagnosisContext`,
  `DiagnosisReadersBundle`, and `TrustedDiagnosisOutcome` are the current
  Manager contracts. `DiagnosisInvocationContextDTO`,
  `DiagnosisReaderSnapshotDTO`, `DiagnosisRequest`, `WorkerOutcome`, and
  `diagnose_from_manager(...)` describe the proposed Diagnosis boundary and
  require Diagnosis developer approval before implementation.
- The Diagnosis request identity and immutable revision are derived from the
  Manager admission. The source manifest and authoritative artifact metadata
  independently supply expected file hashes. No database session, ORM object,
  engine or open transaction enters the isolated process.
- Manager creates a fresh attempt-bound, read-only spool bundle. Diagnosis
  rejects traversal, links, unexpected files, scope mismatches, stale handles,
  and any content or bundle hash mismatch. Manager deletes it only after child
  exit/reaping, including timeout, cancellation and startup-failure paths.
- The total 120-second deadline includes preparation, launch, retrieval,
  inference, result validation and cleanup; retries use a new invocation and
  attempt identity but retain the original absolute deadline. Manager alone
  retries explicitly eligible transient failures, at most once. The document
  explicitly flags that this is not fully enforced by the current candidate:
  detached reads happen before its worker-call timeout, so code changes and
  verification are required before this boundary can be claimed implemented.

This gives the Diagnosis developer complete proposed contract text in the
repository for inspection. It is not approval or evidence of a functioning
cross-branch adapter.

### Manager contract as implemented locally

- **Database and migrations:** Manager owns its workflow, run, diagnosis, approval, provenance, and audit persistence. Diagnosis must not write into the Manager database. The local change set does not add a schema migration; this must be checked against the Manager developer's migration policy before acceptance.
- **Revision and repository scope:** Manager admission supplies the registered repository/revision and immutable invocation scope. The worker must not choose a different repository or revision from caller-controlled fields.
- **Manifest and source:** Manager reader protocols include `RegisteredRevisionReader.resolve_registered_revision(RegisteredRevisionRequest)`, `ScopedManifestReader.read_registered_manifest(ManifestReadRequest)`, and `ScopedSourceFileReader.read_scoped_source_file(ScopedSourceFileReadRequest)`. Requests and responses are typed DTOs with bounded, validated paths and content.
- **Artifacts:** Manager separates `AuthoritativeArtifactMetadataReader.get_authoritative_artifact_metadata(ArtifactMetadataRequest)` from `ScopedIncidentArtifactReader.read_scoped_incident_artifact(ScopedArtifactReadRequest)`. These readers enforce incident and invocation scope.
- **Worker registration/configuration:** `DIAGNOSIS_WORKER_ENTRYPOINT` is an optional `module.path:factory_or_worker` setting. The configured object is registered in Manager's agent registry and must implement the Manager supervisor's `diagnose(admission, bundle, context)` worker protocol. `REQUIRE_TRUSTED_DIAGNOSIS` can require the trusted worker rather than a fallback.
- **Invocation/idempotency:** Manager creates and persists an invocation admission, with incident/run/revision scope, before calling the worker. The worker receives trusted context built from Manager records, not authority from request-body fields. Repeated or superseded invocation IDs must not replace an accepted result.
- **Atomic acceptance:** Manager validates returned evidence against its scoped readers, then commits the accepted diagnosis, provenance, execution outcome, and workflow state/event through Manager-owned persistence. Admission and completion use state checks/conditional updates.
- **Cancellation, retry, fencing:** The Manager supervisor owns deadline and cancellation state, fencing stale or superseded writes, and limiting eligible transient retry to the same invocation/deadline. Process termination cannot guarantee cancellation of inference already running in an external model service.
- **Evidence and provenance:** Diagnosis produces hypotheses, facts, citations, and retrieval/provider provenance. Manager owns authoritative artifact/revision validation and final acceptance/persistence. The worker must preserve enough source identifiers and hashes for Manager revalidation.
- **Human review:** Diagnosis review is an authenticated, authorized Manager action. Review decisions are persisted against the active run/incident and accepted diagnosis; repair requires the reviewed Diagnosis and current immutable revision/snapshot to match. Patch approval and patch application remain separate, explicit authorization steps.
- **Live Code RAG:** The Manager contracts do not establish a live Code RAG implementation. Diagnosis must identify its retrieval providers, their configuration/secrets, source scope, network behavior, and provenance fields. Runtime availability and compatibility remain unverified.

### Published Diagnosis comparison and mismatches

The published Diagnosis implementation inspected for this review is commit `6bb1e452e38ed9f6fa4ce8b409f255d698df67d6`. The available published documents are `backend/docs/DIAGNOSIS_MANAGER_HANDOFF.md` and `backend/docs/DIAGNOSIS_D4_INTEGRATION_PLAN.md`. A document named `READINESS_REVIEW.md` was not present in the supplied material or that published tree.

| Area | Manager local contract | Published Diagnosis contract / gap |
| --- | --- | --- |
| Worker call | Manager expects a registered worker taking Manager admission, reader bundle, and trusted context. | Diagnosis exposes `IsolatedDiagnosisWorker.diagnose(request: DiagnosisRequest, *, deadline: float) -> WorkerOutcome`; there is no adapter for the Manager call signature. |
| Request/context | Manager owns registration, error/log context, and reader scope. | Diagnosis `DiagnosisRequest` contains retrieval/application/revision and incident/run fields, but no published mapping from Manager's trusted context and admission to that request. |
| Readers and DB | Manager owns database records and supplies scoped readers/data. | Diagnosis's standalone service/factory uses its own context; `diagnose_from_manager(value, worker, deadline=...)` converts with `from_manager(value)` and takes no Manager reader bundle. Shared database/schema ownership and field mappings remain to be agreed. |
| Process transport and payload | Proposed adapter passes immutable typed DTOs and a Manager-created, content-hashed read-only bundle handle. | Diagnosis's isolated process currently serializes a `WorkItem` with request and monotonic deadline, with a 256 KiB message limit. There is no published reader-bundle handle protocol or spool reader. Manager snapshot bounds may exceed that transport limit. |
| Deadline/retry/cancel | Manager owns absolute stage deadline, cancellation persistence, retry policy, and stale-result fencing. | Diagnosis accepts a monotonic deadline and controls its isolated worker/process lifecycle. The ownership boundary for cancellation, retries, and deadline conversion is not implemented between the branches. |
| Result/evidence | Manager must revalidate and atomically accept outcome/provenance. | Diagnosis returns `WorkerOutcome` with `QualityResult` and structured failure information, but no Manager acceptance transaction or cross-repository evidence revalidation exists. |
| Persistence/review | Manager owns final workflow, provenance, review and audit records. | Diagnosis's standalone schema/workflow is separate; the D4 plan describes proposed ownership but does not implement Manager review or persistence integration. |
| Live Code RAG | Must be configured and proven inside the agreed scoped worker boundary. | Published planning calls out future integration; there is no D4C live bridge or Manager-provided scoped RAG adapter in the inspected implementation. |

The proposed bridge sketch is in `Manager_Phase6_Corrective_Hardening_Status.md`. It is for contract review only. In particular, a content-hashed spool bundle is a proposal to address the Diagnosis process message-size limit, not an existing Diagnosis interface. No runtime compatibility is claimed or tested.

## 5. Verification and questions for Sahad

### Environment recovery follow-up (2026-12-09)

- `backend/.venv` remains bound to an inaccessible Windows Store Python 3.13 alias and was preserved untouched.
- `py -0p` located an accessible Python 3.12.4 installation at `C:\Users\delvi\AppData\Local\Python\pythoncore-3.12-64\python.exe`.
- A fresh disposable external Python 3.12.4 virtual environment (`py312-pkg-test` in the conversation scratch directory) was created without modifying `backend/.venv`.
- `backend/pyproject.toml` was updated to `build-backend = "setuptools.build_meta"` with `[tool.setuptools.packages.find] include = ["app*"]`, and `pip install -e ".[dev]"` succeeded cleanly with application imports, `pytest`, and `ruff` verified.

### Exact verification results

- Editable install (`pip install -e ".[dev]"` under Python 3.12.4): **passed** (exit code 0; application imports, `pytest`, and `ruff` verified).
- Full backend pytest suite (`pytest tests/ -q` under Python 3.12.4): **120 passed, 0 failed, 0 skipped** (exit code 0).
  - Focused supervisor tests (`pytest tests/test_diagnosis_supervisor.py -q`): **13 passed, 0 failed, 0 skipped** (exit code 0; covering total-stage 120s deadline expiry/cancellation during reader preparation, identical original deadlines across both retry attempts, cancellation fencing, and stale worker output rejection).
  - Migration tests (`test_migrations.py`): passed.
  - Runtime SQLite foreign-key test (`test_operational_sqlite_connection_enforces_foreign_keys`): passed.
  - Dispatcher & independent-session concurrency tests (`test_dispatcher_and_concurrency.py`): passed (including file-backed SQLite concurrent `accept_diagnosis_atomically`, `review_diagnosis`, `claim_job`, and `approve_candidate`).
  - Human approval/rejection workflow tests (`test_8_human_approval`, `test_9_human_rejection`): passed (exercising Diagnosis -> Diagnosis review gate -> Repair -> Testing -> Patch approval/rejection gate -> Apply/blocked Apply).
  - Security & auth regression tests (`test_security.py`): passed.
- Ruff lint (`ruff check .`): **All checks passed** (0 errors, exit code 0).
- Ruff format (`ruff format --check` on changed Python files `app/services/diagnosis_supervisor.py` and `tests/test_diagnosis_supervisor.py`): **passed** (`2 files already formatted`, exit code 0).
- Ruff format repo-wide (`ruff format --check .`): **16 files would be reformatted, 48 files already formatted** (13 unmodified baseline `.py` files and 3 `.md` files; exit code 1).
- Alembic (`alembic upgrade head` + `alembic check` on disposable SQLite DB): **No new upgrade operations detected** (exit code 0).
- `git diff --check`: **passed** with 0 whitespace errors (exit code 0); Git reported LF->CRLF warnings on modified files.
- Actual isolated Diagnosis worker (`IsolatedDiagnosisWorker`) and Live Code RAG integration: **incomplete / not executed** (D4C.2 and D4C.3 remain on hold pending mutual bridge approval).

### Decisions and evidence needed from Sahad

1. Please provide the pytest transcript (or the two actual `inc["status"]` values) from the run that produced the two skips, so the runtime skip reasons can be recorded exactly.
2. Review and approve or revise the proposed worker adapter, typed `DiagnosisRequest` mapping, and the Manager-owned read-only spool-bundle transport needed when content exceeds Diagnosis's 256 KiB process message limit.
3. Confirm which Manager database tables and migration/revision ownership apply, and which Manager records supply Diagnosis request fields, selected logs, and artifact metadata.
4. Confirm Diagnosis's cancellation/retry semantics and the Live Code RAG provider/configuration and provenance requirements at the worker boundary.
5. The Manager developer should review the local security and workflow changes and their tests. Integration remains gated on this review and mutual approval of the contracts.

No joint integration should begin until both developers approve the contracts.

## Current implementation and verification reconciliation (2026-12-12)

The historical counts and unresolved dispositions above describe earlier
snapshots. For the current `manager-backend` worktree, the corrective controls
are implemented as follows:

- Diagnosis results are subject to the Manager's absolute stage deadline,
  cancellation and supersession checks, plus conditional transactional
  acceptance. Repair dispatch and both Repair result paths are fenced by job,
  worker, lease generation, cancellation, expiry and active-run state.
- Patch approval and Apply both bind the candidate to the current active run
  and latest candidate for that run. Approval and Apply use conditional state
  transitions to guard concurrent run changes.
- Workflow start/cancel require the established `workflow:run` permission.
  Reviewer, admin and operator have it; viewer does not.
- Dispatcher retry/failure, completion and task-cancellation state changes are
  conditional on the original job ID, worker and lease generation, active job
  status, uncancelled state and unexpired lease.

Diagnosis deadlines must be described at the correct boundary. Manager applies
its own 120-second default stage deadline using remaining-time checks and
`asyncio.wait_for` around asynchronous work and the configured worker call. It
passes `request_timeout_seconds` to the configured adapter when supported and
requires the configured callable to accept that argument. This does not prove
that an external LLM provider enforces a socket/request timeout or stops remote
inference on cancellation. The external provider implementation and runtime
behavior were not verified here; therefore no 30-second provider socket
timeout is claimed.

Current verification: full backend suite **151 passed**; focused Diagnosis
supervisor plus dispatcher/concurrency suites **49 passed**; Ruff lint passed;
Ruff format check on changed Python files passed; `git diff --check` passed.
The repository-wide format check still reports 16 files: 15 are unchanged
tracked files and the remaining file, this status document, was already
modified before the corrective implementation. No unrelated file was
reformatted. The existing migration was previously verified through fresh
upgrade, downgrade, re-upgrade and Alembic check; the latest dispatcher change
has no schema change and required no additional migration check.

Remaining limits: real external Diagnosis/LLM provider timeout enforcement and
Live Code RAG operation are unverified; database concurrency testing is
SQLite-based and does not establish behavior on other database engines.

## Final verification addendum (2026-12-16)

The published corrective candidate is `0319cdc32e7902fa0c0b248a827b53b50879c7c7`. Its detached Windows Python 3.12 full backend suite passed (**155 passed**); focused supervisor and dispatcher/concurrency suites passed (**52 passed**); migration regressions passed (**4 passed**); Ruff lint passed. A follow-up adds a fail-closed Diagnosis review check when the registered source revision is revoked after worker acceptance and formats the candidate's changed Python files. Final post-follow-up validation is recorded in the status and integration handoff documents.

Acceptance and revocation are ordered transactionally through a conditional update of the same `RegisteredRevision` row. If revocation commits first, acceptance fails. If acceptance commits first, review and Repair each recheck registration before progressing. A new regression uses a separate database session to revoke after acceptance and verifies review fails without changing the awaiting-review workflow or creating a review decision. Existing tests also cover revocation during worker execution, missing/outdated lease generation, expired/reclaimed leases, stale results, audit retention and unchanged workflow state on rejection.

The Manager's original stage deadline governs the outer worker wait and stays unchanged across retries. Manager passes `request_timeout_seconds` separately. Only one eligible transient retry is allowed while the original deadline remains; cancellation, superseded execution and total-stage expiry are not retried. The provider socket/request cap is not a strict complete HTTP request duration. The integrated Diagnosis worker bridge remains unverified.

Linux verification could not run because WSL is not installed. No D4C.2/D4C.3 work or joint integration branch was started.

### Final post-correction results (2026-12-16)

- Shared-worktree full backend suite: **159 passed**; focused supervisor plus dispatcher/concurrency suites: **56 passed**; migration tests: **4 passed**.
- Ruff lint passed; changed Python format check passed (**5 files already formatted**); `git diff --check` passed.
- Disposable SQLite Alembic upgrade reached `a7c3e91f4b02`; `alembic check` reported no new operations. The disposable DB was removed.
- The acceptance fence now rereads the persisted lease-expiry column instead of relying on a possibly cached ORM instance. Expiry, reclamation and missing generation at acceptance are rejected; each rejected result records invocation failure and `diagnosis_result_rejected` evidence without changing active run/incident state. Revision revocation is serialized against acceptance and review; revocation after acceptance prevents review approval, and Repair rechecks before dispatch.
- Linux run unavailable (WSL not installed). Actual integrated Diagnosis worker/provider behavior and non-SQLite locking remain limitations.
