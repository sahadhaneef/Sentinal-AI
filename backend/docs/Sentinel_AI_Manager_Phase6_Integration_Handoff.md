# SENTINEL AI Manager Phase 6 — Diagnosis Integration Handoff

Date: 2026-12-01
Manager branch: `manager-backend`
Manager checkout head inspected: `49df65acfdcb7dd325d40953dd28d9d27978a9fb`
Diagnosis reference inspected: `Diagno-Agent` commit
`251a73105c4a48b2970f4603a3c1fbed34c75d0d`

## 0. Published Diagnosis contract compatibility

The published `backend/app/agents/diagnosis/quality/trusted_contract.py`
defines synchronous `Protocol` readers. Manager's added interfaces are also
synchronous DTO protocols so they can be passed into the isolated Diagnosis
worker without a live async session or ORM object. Manager's AsyncSession
repository adapter must load/validate/copy bytes within a short async operation
and return the detached DTO; it must not block or pass a session into the
worker. The protocol shapes are **not currently drop-in compatible** with the
published module; an explicit adapter or a reviewed Diagnosis DTO extension is
required.

| Published Diagnosis type | Manager implementation | Compatibility and adapter mapping |
| --- | --- | --- |
| `InvocationContext` (12 fields) | `InvocationAdmissionDTO` (same 12 field names) | Field-compatible immutable admission; strict Pydantic DTOs and identifier constraints differ. Manager mints/persists trusted admission; Diagnosis `SupervisedInvocation` still needs its instance constructed from it. |
| `ManifestReadRequest` (`application_id`, `repository_id`, `revision_id`, `snapshot_id`) | `RegisteredRevisionRequest` (`application_id`, `repository_id`, `revision_id`); Manager `ManifestReadRequest` carries all five registered scope fields including revision string and snapshot | Manager registration lookup omits snapshot and revision string until it returns `RegisteredRevisionDTO`. Resolve registration first, then construct Manager's manifest request. Not signature-compatible. |
| `RegisteredRevisionDTO` extends four-coordinate request with `revision`, `manifest_hash`, `manifest_artifact_id` | `RegisteredRevisionDTO` extends `ManifestScope`: application/repository/revision IDs, `repository_revision`, `snapshot_id`, plus `manifest_sha256`, `manifest_artifact_id` | Semantic mapping: Diagnosis `revision` ↔ Manager `repository_revision`; `manifest_hash` ↔ `manifest_sha256`; Manager adds returned immutable revision string and snapshot binding. Manager scope can be converted to Diagnosis DTO after checking all coordinates. |
| `ManifestReadResult` (`manifest_artifact_id`, `manifest_hash`, `content_size`, `content_bytes`) | `ManifestReadResponse` (application/repository/revision IDs, revision string, snapshot, `artifact_id`, `declared_sha256`, `declared_size_bytes`, bytes) | Manager response deliberately echoes full scope. Map `artifact_id` ↔ `manifest_artifact_id`, digest ↔ `manifest_hash`, declared size ↔ `content_size`; validate echoed scope first. |
| No source-file request/result or source-file reader protocol | `ScopedSourceFileReadRequest` / `ScopedSourceFileReadResponse`, `ScopedSourceFileReader` | Manager extension for D4C.1. Diagnosis must independently validate manifest membership, binding, declared metadata and exact bytes. Request binds path+artifact+digest+size and invocation scope. |
| `ScopedArtifactReadRequest` (`application_id`, `incident_id`, `run_id`, `execution_id`, `revision_id`, `artifact_id`, `max_bytes`) | `ScopedArtifactReadRequest` adds `repository_id`, `snapshot_id` | Manager extends scope; conversion to Diagnosis's request must retain and independently validate the extra coordinates, not discard them before authorization. |
| `ScopedArtifactReadResult` (`artifact_id`, `content_hash`, `content_size`, `content_bytes`) | `ScopedArtifactReadResponse` extends `AuthoritativeArtifactMetadataDTO` with all scope coordinates, digest (`sha256`), size and content type plus bytes | Map `sha256` ↔ `content_hash`, `size_bytes` ↔ `content_size`. Manager response addresses Diagnosis's missing response scope by echoing scope; Diagnosis-side adapter must compare every coordinate. |
| No authoritative artifact metadata lookup protocol | `AuthoritativeArtifactMetadataReader.get_authoritative_artifact_metadata(ArtifactMetadataRequest)` | Manager supplies independent persisted digest/size/scope. Do not source `expected_sha256` from Diagnosis output or the same untrusted response. |
| `ArtifactReader.read_scoped_artifact(request)` | `ScopedIncidentArtifactReader.read_scoped_incident_artifact(request)` | Name differs; response differs; both are synchronous. Adapter maps request/response and retains Manager's additional scope. |
| `RevisionReader.resolve_registered_revision` and `ManifestReader.read_registered_manifest` | Same operation names but Manager request/response DTOs differ | An explicit conversion adapter is required; the names alone do not establish substitutability. |
| Published worker binds result to application/incident/run/revision; worker context also has execution/repository/revision/snapshot/invocation/attempt/deadline | `InvocationAdmissionDTO` same field names | Structural field compatibility only. Manager admission authenticity and atomic acceptance are not provided by Diagnosis's object-local single-use check. |
| No evidence citation verifier in `trusted_contract.py` | `EvidenceCitationDTO` plus `verify_evidence_citation(...)` | Manager-only local primitive. It checks manifest path/artifact/revision, source-reader scope, SHA-256, exact inclusive line range and exact excerpt. Diagnosis's independent D4C.1 checks remain required. |

Both reader families are synchronous protocols in the current contracts.
Manager persistence is async. Implementations must therefore use an async
Manager-owned orchestration adapter which awaits database reads and only then
passes immutable detached DTOs/bytes to the worker, or a separately designed
bounded bridge. Calling async SQLAlchemy from the worker-facing synchronous
protocol, sharing sessions across threads, or blocking the Manager event loop
is prohibited.

## Status and scope

The named prior `Sentinel_AI_Manager_Phase6_Integration_Handoff.md` was not
present in this checkout or the `manager-backend` GitHub branch directory.
Diagnosis's `DIAGNOSIS_D4C1_TRUSTED_CONTRACT.md`,
`DIAGNOSIS_MANAGER_HANDOFF.md`, `DIAGNOSIS_D4_INTEGRATION_PLAN.md`, trusted
contract module and its tests were reviewed at the published commit.

This update finalizes the Manager-side **wire contract** for
`sentinel.source-manifest.v1` and supplies strict DTOs, reader protocols, byte
verification and citation verification in `app/diagnosis/contracts.py`.
These types do not claim that a Manager database registry, artifact store,
invocation supervisor, atomic result writer, or review API is already wired.
The Diagnosis developer can implement manifest validation against this
contract independently. D4C.2 and D4C.3 remain blocked on actual Manager
runtime implementation and review.

No Diagnosis files were copied or changed. The published contract change
contains only the contract package/module, its contract tests and this
handoff. Migration repair and its tests are a separate local change set and
must not be included in a contract-only publication commit. The contract
change is published as `5f2709da9d7386ec01c77ee369914a42f027c9e3`; migration
changes remain local and uncommitted.

## 1. Canonical operational database and transaction decision

**Decision:** Manager's existing asynchronous SQLAlchemy database and
Manager-owned ORM/repository boundary are the sole operational persistence
authority. Diagnosis remains an isolated worker and receives only frozen,
detached DTOs and bytes. It must not receive an `AsyncSession`, ORM object,
engine, or a second operational database.

- Keep the Manager ORM in `app/db/models.py` and its `AsyncSession` factory in
  `app/db/session.py`. Add revision, snapshot, invocation, provenance and
  review records only as reviewed Manager-owned models and one linear
  Manager Alembic history.
- Diagnosis's `Engine`/`Store`/`workflow_runs` migration history must not be
  applied to the Manager database. No copied incident rows or mirrored
  workflow state.
- Each Manager repository operation owns a short session/transaction and
  returns a DTO. Manifest and artifact bytes are read and hash-checked before
  inference. No transaction stays open during model inference.
- Invocation admission is durably committed before worker launch. Final
  acceptance uses one short transaction with a conditional compare-and-set
  on the current invocation, run, attempt, cancellation state and deadline.
  The accepted diagnosis, evidence, provenance, execution completion, state
  transition and event must commit together.
- The worker receives byte values and immutable IDs only. Manager owns source
  custody, artifact metadata, invocation status, cancellation, retries and
  result acceptance.

**Observed limitations:** `Artifact.content` is currently `Text`, not an
immutable byte store; `Application` and `Incident` have mutable revision
strings but no registered repository/revision/snapshot model; `Diagnosis`
does not persist revision or result digest. Those values must not be treated
as authoritative registration. Use a Manager-owned content-addressed blob
store adapter with database metadata and immutable object keys; for the
prototype the local implementation must use a private configured root, atomic
create-only writes, and no caller-supplied paths. The current text column is
legacy compatibility only, not the source-reader implementation.

## 2. `sentinel.source-manifest.v1` (final Manager contract)

The body is UTF-8 JSON with exactly these top-level members:

```json
{
  "schema_version": "sentinel.source-manifest.v1",
  "application_id": "app-1",
  "repository_id": "repo-1",
  "revision_id": "rev-1",
  "repository_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "snapshot_id": "snapshot-1",
  "files": [
    {
      "path": "src/example.py",
      "artifact_id": "source-1",
      "sha256": "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03",
      "size_bytes": 6
    }
  ]
}
```

The valid example declares the exact six bytes `hello\n`, whose SHA-256 is
`5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03`.

| Limit / rule | Final value |
| --- | ---: |
| Encoded manifest body | 1 MiB maximum |
| File entries | 1–10,000 |
| Individual source artifact | 4 MiB maximum |
| Sum of declared file bytes | 64 MiB maximum |
| Incident artifact reader | 16 MiB maximum |
| Digest | Exactly 64 lowercase hexadecimal SHA-256 characters |
| JSON fields | Strict types; unknown and duplicate object keys rejected |
| IDs | Opaque non-empty identifiers; never interpreted as paths |
| Revision | Must be registered and immutable; `HEAD`, `main`, `master`, `develop`
  and `latest` are rejected |
| Paths | Canonical NFC POSIX relative paths; no absolute, empty, `.`, `..`,
  backslash, drive/colon, NUL, non-portable or Windows reserved components |
| Duplicates | Reject duplicate paths case-insensitively and duplicate artifact
  IDs within one manifest |
| Binding | All five manifest scope coordinates must exactly match the registered revision
  and snapshot |
| Missing/conflicting items | Reject the whole manifest/read; no partial or
  fallback content |
| Integrity | SHA-256 is independently calculated over exact stored bytes; a
  declared digest or size alone is never proof |

A canonical JSON serialization is **not** used to compute the manifest
artifact hash. The trusted registry stores the hash of the exact UTF-8 bytes
that are returned by the manifest reader.

Invalid example: traversal, moving reference and duplicate entry. Reject it
before any source read:

```json
{
  "schema_version": "sentinel.source-manifest.v1",
  "application_id": "app-1",
  "repository_id": "repo-1",
  "revision_id": "rev-1",
  "repository_revision": "main",
  "snapshot_id": "snapshot-1",
  "files": [
    {"path": "../secret", "artifact_id": "same", "sha256": "0000000000000000000000000000000000000000000000000000000000000000", "size_bytes": 1},
    {"path": "../secret", "artifact_id": "same", "sha256": "0000000000000000000000000000000000000000000000000000000000000000", "size_bytes": 1}
  ]
}
```

The actual DTO and validation implementation is
[`backend/app/diagnosis/contracts.py`](../app/diagnosis/contracts.py).
`parse_source_manifest(bytes)` enforces byte limit, UTF-8, strict JSON,
duplicate-key rejection, strict Pydantic schema, paths, duplicates and total
snapshot size. The module also verifies registered scope, response scope,
exact content bytes, source-file metadata and citation excerpt/line binding.

## 3. Manager reader interfaces

The signatures below are implemented as protocols and immutable request /
response DTOs in `app/diagnosis/contracts.py`. They define the required
Manager adapter boundary; **database-backed implementations are outstanding**.
All readers must fail closed on missing records, scope mismatch, deleted or
conflicting associations, over-limit content and digest mismatch. They must
not accept filesystem paths, branch names, artifact fallback text or arbitrary
storage keys from Diagnosis.

```python
class RegisteredRevisionReader(Protocol):
    def resolve_registered_revision(
        self, request: RegisteredRevisionRequest
    ) -> RegisteredRevisionDTO: ...

class ScopedManifestReader(Protocol):
    def read_registered_manifest(
        self, request: ManifestReadRequest
    ) -> ManifestReadResponse: ...

class ScopedSourceFileReader(Protocol):
    def read_scoped_source_file(
        self, request: ScopedSourceFileReadRequest
    ) -> ScopedSourceFileReadResponse: ...

class AuthoritativeArtifactMetadataReader(Protocol):
    def get_authoritative_artifact_metadata(
        self, request: ArtifactMetadataRequest
    ) -> AuthoritativeArtifactMetadataDTO: ...

class ScopedIncidentArtifactReader(Protocol):
    def read_scoped_incident_artifact(
        self, request: ScopedArtifactReadRequest
    ) -> ScopedArtifactReadResponse: ...
```

`RegisteredRevisionRequest` takes application/repository/revision IDs.
`RegisteredRevisionDTO` adds the exact immutable revision string, snapshot ID,
manifest artifact ID and registered manifest SHA-256.

`ManifestReadRequest` takes all registered coordinates. Its response returns
application, repository, revision and snapshot IDs, manifest artifact ID,
declared SHA-256, declared byte count and bytes. Diagnosis independently checks
all coordinates against the registration and rehashes bytes.

`ScopedSourceFileReadRequest` takes application, incident, run, execution,
repository, revision, snapshot, exact manifest path, artifact ID, expected
digest, expected size and a bounded maximum. Its response repeats every scope
coordinate, path and artifact ID and includes declared digest/size and bytes.
The Manager adapter must establish path-to-artifact mapping from the registered
manifest; it must not resolve the path against a live checkout.

Incident artifact reads use a separate request carrying application,
incident, run, execution, revision, snapshot and artifact IDs and a maximum
byte count. The separately retrieved `AuthoritativeArtifactMetadataDTO`
repeats all scope IDs and provides trusted digest, size and content type. The
scoped content response repeats these values and includes bytes. This closes
the published Diagnosis response limitation where artifact scope coordinates
were not echoed.

`verify_evidence_citation` binds each citation's exact repository revision,
manifest path and artifact ID to one unique verified entry and source read.
Line numbers are one-based inclusive, must fit in the decoded source and the
excerpt must equal those exact UTF-8 source lines. Any missing, extra,
conflicting or unverifiable evidence rejects the result; no synthetic ID or
placeholder excerpt is allowed.

## 4. Invocation and atomic acceptance contract

`InvocationAdmissionDTO` in `app/diagnosis/contracts.py` is the frozen,
strict 12-field detached admission matching the published Diagnosis
`InvocationContext`: execution/run/incident/application/repository/revision
IDs, immutable revision string, snapshot ID, attempt number, invocation ID,
idempotency key and aware absolute `deadline_at`.

The required Manager implementation sequence is:

1. In a short transaction, authorize the requested run/revision, select the
   trusted worker, create a unique invocation/execution attempt and persist
   its `admitted` state, idempotency key, absolute stage deadline and scope.
   Commit before launching the isolated worker.
2. Before dispatch and after worker return, check that this exact invocation
   is still current, uncancelled, unsuperseded and before its deadline.
3. Use a 120-second absolute stage deadline, including any retry. The Diagnosis
   LLM socket timeout remains configurable with a 30-second default. Manager
   allows at most one retry only for an explicitly classified transient
   provider/network/timeout failure and only within the original deadline.
   Never retry invalid evidence, permanent/configuration failures, cancellation
   or expiry.
4. On return, perform one short transactional compare-and-set against current
   run, execution, attempt, invocation, deadline and cancellation/supersession
   state. A unique accepted-execution constraint plus the conditional update
   arbitrates independent supervisor instances and duplicate/stale results.
5. In that same transaction persist diagnosis, evidence, provenance,
   execution completion, lifecycle state/event and accepted-result identity.
   Roll back the complete result on any validation or database failure.

No Manager admission persistence model, authoritative current-state reader,
worker selector, CAS acceptance service or Manager-to-Diagnosis runtime
registration exists on this checkout. Do not treat
`AgentExecution` alone as sufficient invocation identity or accept a result
based only on worker-returned scope values.

## 5. Diagnosis review gate

Required lifecycle: `Diagnosis` → `awaiting_diagnosis_review` → authenticated
human decision → `Repair` → `Testing` → `awaiting_approval` → patch approval
→ `Apply` → `Verification` → `Reporting`.

**Policy finalized:** only an authenticated reviewer with a Manager-side
`diagnosis:review` permission may approve, reject or request another review.
Reviewer identity is derived from the verified session, never request JSON.
Approval binds immutable diagnosis ID, run ID, revision and SHA-256 digest.
The decision and audit event are persisted once. `request_review` remains in
the review state and records a reason; `reject` records a terminal rejected
decision; `approve` atomically advances to Repair eligibility. Duplicate final
decisions conflict and cannot enqueue another Repair. Existing patch approval
remains separate and mandatory.

The current Manager only exposes an actor ID from its session; it has no role
or permission model, no diagnosis-review route/table, and no diagnosis digest.
Therefore this permission policy is a contract, not an implemented control.
Until role authorization exists, the integrated diagnosis review API must not
be exposed. Direct Repair calls must enforce persisted review approval in the
Manager service itself, not only in UI, run-all, dispatcher or restart code.
Background dispatch and restart recovery must stop at the review state and
resume only after the one accepted approval.

## 6. Findings against current Manager branch

| Finding | Current evidence | Disposition |
| --- | --- | --- |
| Active-run race | `IncidentRun` partial unique index and conflict handling exist; index is SQLite-specific. Existing run selection is not a full admission CAS. | Basic race guard exists; multi-database and invocation fencing unverified. |
| Incident deduplication | `Incident.fingerprint` has a global unique constraint; query and retry are not application-scoped. | Unresolved; desired key is `(application_id, fingerprint)`. Existing duplicate fingerprints require an explicit data reconciliation migration before constraint change. |
| Synthetic evidence | Diagnosis stage accepts missing artifact IDs and creates `art_code_*` IDs and placeholder excerpts. Diagnosis stub emits `stub_art_*`. | Unresolved in workflow. New citation DTO rejects unverifiable evidence, but Manager stage is not wired to it. |
| Migration history | Initial migration `2dbc2c39ef2d` was empty; following revisions relied on tables/indexes from that absent baseline. | Repaired with explicit Alembic create operations for the original schema and existence guards for legacy ORM-created tables in the two additive revisions. The initial downgrade intentionally preserves original tables because migration ownership cannot be inferred safely. Fresh and initial-revision-to-head disposable upgrades pass. Existing current-head prototype DB copy remains at head with its application row and foreign-key check clean. Broader supported legacy DB variants still need a separately curated fixture. |
| Artifact storage | `Artifact.content` is text in the operational DB; no immutable byte storage adapter or revision/artifact scope registry. | Unresolved. New DTOs do not constitute storage implementation. |
| Restart recovery | Durable workflow jobs, leases and stale-job recovery exist. | Review gate and accepted invocation recovery are not implemented; recovery currently continues from `generating_patch`. |
| Dispatcher ownership/fencing | `WorkflowJob.worker_id` and leases exist, but stage commits are not comprehensively fenced on lease ownership. | Unresolved for Diagnosis acceptance and stale workers. |
| Retry/idempotency | API idempotency records exist; dispatcher retries general job failures up to configured job attempts. | Not equivalent to Diagnosis's single eligible transient retry. Admission idempotency/CAS is not implemented. |
| Repair bypass | Direct `/workflow/repair`, run-all and dispatcher call Manager repair. | No diagnosis approval guard currently exists. |

## 7. Files and verification status

Implemented locally in this update:

- `backend/app/diagnosis/__init__.py`
- `backend/app/diagnosis/contracts.py`
- `backend/tests/test_diagnosis_contracts.py`
- `backend/docs/Sentinel_AI_Manager_Phase6_Integration_Handoff.md`

Separately implemented locally for review, not part of the contract-only
publication candidate:

- `backend/alembic/versions/2dbc2c39ef2d_initial_schema.py`
- `backend/alembic/versions/edb3328a710f_add_idempotency_records.py`
- `backend/alembic/versions/e3849a79e6b2_add_workflow_jobs_and_active_run_unique_.py`
- `backend/tests/test_migrations.py`

Not implemented: DB-backed repository/artifact reader adapters; new ORM
records; worker/runtime registration;
invocation persistence, retry and atomic result acceptance; diagnosis review
permission/API/gate; concurrency/restart fencing changes; and the
application-scoped deduplication migration.

Contract tests cover strict valid/invalid JSON, duplicate keys and entries,
path traversal and portability, immutable admission, maximum encoded size,
file count, per-file and total size, response/admission scope, byte tampering,
independent artifact metadata and exact source citation lines.

Verification:

- Full Manager backend suite: 80 passed, 0 failed, 0 skipped.
- Ruff `check .`: passed.
- Ruff format check on changed Python and migration files: passed.
- `git diff --check`: passed.
- Fresh disposable Alembic upgrade: passed; all 17 ORM tables created,
  foreign-key check clean and version `e3849a79e6b2`.
- Disposable upgrade from `2dbc2c39ef2d` to head: passed; inserted application
  row preserved, foreign-key check clean and version `e3849a79e6b2`.
- Disposable copy of the checked-in ignored prototype DB at current head:
  upgrade was a no-op, `app_demo` row preserved, foreign-key check clean.
- `alembic check` after fresh upgrade: no schema differences from Manager ORM
  metadata.
- Exact schema matching against a broader set of supported deployed database
  variants and a migration smoke check on non-SQLite databases remain
  unverified. No project database was modified.
- Downgrading to base intentionally retains the original schema tables; this
  avoids deleting tables that may have predated Alembic ownership. It is not a
  schema-removal downgrade.

## 8. D4 readiness verdict

- **D4C.1 manifest wire contract:** finalized for independent Diagnosis-side
  implementation; DTOs and local verification primitives implemented here.
  End-to-end Manager registration, reader custody, source bytes and a real
  integrated invocation are not verified. Diagnosis must independently
  implement and test the schema.
- **D4C.2 trusted Manager invocation/result acceptance:** not ready. Admission,
  isolated runtime selection, authoritative state check, cancellation,
  deadline enforcement, retry classification and cross-supervisor atomic
  acceptance are still absent.
- **D4C.3 review/Repair integration:** not ready. No persisted diagnosis
  review decision, reviewer permission, mandatory service-side gate or
  recovery behavior exists.

Do not create `integration-manager-diagnosis` until both developers review the
canonical schema and these contracts, Manager implements the persistence and
gates, migration upgrades are verified against supported databases, and
runtime acceptance tests pass. This remains a controlled working prototype.

## 9. Current Manager implementation review (2026-12-02)

This section supersedes the “outstanding” implementation status in sections 5–8
for the current local worktree. The published Diagnosis implementation was
reviewed at `origin/Diagno-Agent` commit
`6bb1e452e38ed9f6fa4ce8b409f255d698df67d6`. Its independent backend was not
copied or merged into Manager. Manager uses the strict boundary in
`app/diagnosis/contracts.py` and an explicitly configured worker entrypoint.

### References and publication state

- Diagnosis reference: published `Diagno-Agent`
  `6bb1e452e38ed9f6fa4ce8b409f255d698df67d6`.
- Migration repair: published to `manager-backend` as
  `38882e27446ed92c1139891a82c211a0216e6cc7` (baseline migration repair and
  idempotent legacy upgrades).
- Manager integration: **local and uncommitted**, based on published
  `manager-backend` commit `38882e2`. There is no published Manager integration
  commit and no joint integration branch. Do not treat this worktree as an
  approval or readiness signal from the Diagnosis developer.

### Manager-owned persistence and service interfaces

The canonical operational database remains Manager's SQLAlchemy database.
The new Manager-owned ORM records in `app/db/models.py` are
`Repository`, `RegisteredRevision`, `SourceManifestEntry`,
`ScopedArtifactBinding`, `DiagnosisInvocation`, `DiagnosisProvenance` and
`DiagnosisReviewDecision`; the existing `Diagnosis`, `Incident`,
`AgentExecution` and `Artifact` records gained scope/provenance fields.
Alembic revision `69f64c252b64` adds these tables and fields on top of
`e3849a79e6b2`. That Phase 6 migration is local, unreviewed and unverified;
only the preceding baseline repair has been published.

`app/diagnosis/repository.py` supplies `ManagerDiagnosisStore`,
`SyncDatabaseDiagnosisReaders`, and `DetachedDiagnosisReaders`. Its async
registration operations are `register_repository`,
`register_immutable_revision` and `register_scoped_incident_artifact`.
Registration stores source/manifest bytes by content address and binds
manifest path, digest, size, application, repository, revision and snapshot
in Manager metadata. At admission, `build_detached_readers` verifies the
registered manifest and source blobs, then gives the worker detached bytes
and metadata. The authoritative metadata source is the Manager database
(`Artifact` plus `ScopedArtifactBinding`), cross-checked against immutable
blob bytes; worker-supplied metadata is never authoritative.

`app/services/diagnosis_supervisor.py` owns durable admission, current-state
checks, cancellation, retry classification, deadline/fence checks, citation
verification and transactional result acceptance. The Manager adapter
commits `DiagnosisInvocation` and `AgentExecution` before worker execution.
Atomic acceptance conditionally updates the invocation, run, incident and
workflow lease, then persists `Diagnosis`, `DiagnosisProvenance`, execution
completion and the incident event in one transaction. `ManagerAgent` invokes
this supervisor only for `RegisteredDiagnosisAgent`; configuration uses
`diagnosis_worker_entrypoint=module:factory` and the worker must be installed
in the Manager runtime. No module path is hardcoded to Diagnosis's independent
backend.
When no `RegisteredDiagnosisAgent` is configured, Manager stops at
`manual_review`; it refuses the prior stub/legacy execution route.

Incident creation accepts optional `repository_id`, `revision_id`,
`snapshot_id` and `source_log_artifact_id`; supervised admission requires one
active immutable registration matching that scope. The existing incident
`repository_revision` remains the exact immutable revision string. Callers
that have not registered a snapshot cannot enter the trusted Diagnosis path.

### Human review endpoint and authorization

`POST /api/v1/incidents/{incident_id}/diagnosis/review` accepts a strict
`DiagnosisReviewRequest` containing diagnosis ID, run ID, repository revision,
result SHA-256, decision and optional reason. `require_permission` enforces
`diagnosis:review` for reviewer/admin roles; the actor ID and role come from
the signed session identity, not the request body. The Manager service checks
the active run and awaiting-review state, recomputes the diagnosis digest from
persisted fields, and rejects mismatches or duplicate final decisions.
Approval advances to `diagnosis_approved`; rejection moves to `manual_review`;
`request_review` records a nonfinal event. Incident detail returns the review
state and exact digest. `run_repair_stage` independently requires persisted
approval, including for direct endpoint calls. Patch candidate approval and
the existing apply gate remain separate and unchanged.

Prototype limitation: the login endpoint checks server-configured username and
password pairs and assigns the associated role; a role supplied by the caller
is ignored. This is application-level credential handling, not authentication
against an external user directory or identity provider, and is not production
identity assurance. Configure a stable session signing secret across workers
and restarts before relying on sessions outside the controlled prototype.

### Verification and remaining readiness

The baseline migration repair commit's previous verification record is in
section 7: fresh and initial-schema-to-head disposable upgrade checks passed,
with preserved rows and clean SQLite foreign-key checks. Phase 6 verification
was run on Windows through the installed Python 3.13 launcher because `python`
and `py` are not on PATH and `.venv/Scripts/python.exe` still points to the
inaccessible Windows Store alias. Attempts to refresh/repoint that venv did not
make its executable usable; the checked-in project files were preserved.

- Complete backend suite: **99 passed, 2 skipped**.
- Focused Phase 6, contract, migration, workflow and security suite:
  **65 passed**.
- Migration module: **3 passed**. This includes empty database to head,
  upgrade from the repaired initial baseline with row preservation, and
  upgrade from Phase 5 with row preservation; SQLite foreign-key checks are
  clean and the final revision is `69f64c252b64`.
- Ruff lint across the backend: passed.
- Ruff format check on all 24 Phase 6-modified Python/migration files: passed.
- Whole-repository Ruff format check: **19 untouched files remain unformatted**;
  those unrelated files were not reformatted.
- `git diff --check`: passed.
- Focused regression coverage now exercises admission replay and duplicate
  fencing, Manager worker registration, atomic acceptance/provenance, eligible
  retry, cancellation, stale-worker rejection, source/manifest/blob integrity,
  authoritative metadata conflict, reviewer authorization, Repair service/API
  gates, and Windows superscript device names.

Remaining before joint integration: Linux verification; a normal runnable
project virtualenv; stronger review-digest tamper and cross-database concurrency
coverage; runtime testing against the published Diagnosis worker package and
supported production database; and agreement/review by the Diagnosis developer.
The Manager Phase 6 changes are **ready for review**, but not ready for joint
integration or production use. Publishing this integration as a commit or
creating the joint branch remains pending. SENTINEL AI remains a controlled
working prototype.

## Current Manager Phase 6 reconciliation (2026-12-12)

The current Manager worktree supersedes earlier statements above that
dispatcher fencing, review authorization, or active-run candidate binding are
unimplemented. Manager now applies these controls:

- Repair dispatch and result acceptance conditionally bind the workflow job,
  worker, lease generation, active status, cancellation state, expiry, and
  active incident run. Successful and failed late Repair results are rejected.
- Approval and Apply require the candidate to be the latest appropriate
  candidate for the active run. Conditional updates guard concurrent run or
  status changes.
- Start/cancel workflow APIs use `workflow:run`. That permission is assigned
  to reviewer, admin and operator, and withheld from viewer.
- Dispatcher retry/failure, completion and task-cancellation writes require
  the original job ID, worker ID and lease generation, an active status, no
  cancellation request, and an unexpired lease in the conditional update.

### Deadline boundary

Manager enforces its configured 120-second Diagnosis stage deadline with
remaining-time checks and `asyncio.wait_for` around asynchronous preparation,
worker execution and acceptance. Manager passes `request_timeout_seconds` to
the configured worker adapter when applicable. That is a Manager-side timeout
boundary; it does not establish that an external LLM provider enforces a
socket/request timeout or stops inference remotely. The external provider
implementation/runtime was not verified, so the earlier reference to a
30-second configurable LLM socket timeout is a configuration/contract
statement, not a verified external enforcement claim.

### Current verification and limits

- Full backend tests: **151 passed**.
- Focused Diagnosis supervisor and dispatcher/concurrency tests: **49 passed**.
- Ruff lint and changed-Python formatting: **passed**; `git diff --check`:
  **passed**.
- The existing migration was previously verified using fresh upgrade,
  downgrade, re-upgrade and Alembic check. The dispatcher correction introduced
  no schema change, so no additional migration check was necessary.
- The repository-wide formatter still identifies 16 files. Fifteen are
  unchanged tracked files; the Phase 6 status document was already modified
  before this corrective work. No unrelated files were reformatted.
- Real external Diagnosis/LLM timeout behavior and Live Code RAG remain
  unverified. Concurrency tests use SQLite; other database engines have not
  been verified. SENTINEL AI remains a controlled working prototype and this
  documentation does not authorize joint integration or publication.

## Final worker bridge contract and verification (2026-12-16)

### Manager-side contract

The Manager supervisor owns invocation admission, the absolute stage deadline, retry eligibility, cancellation/supersession state, lease fencing and final acceptance. The configured worker adapter must be callable through `RegisteredDiagnosisAgent.diagnose(admission, readers, context, request_timeout_seconds=...)`. It must propagate Manager cancellation and return a typed trusted outcome. Manager validates response scope and evidence against the admitted revision and persists the accepted Diagnosis, provenance, execution, lifecycle state and event transactionally.

The original stage deadline is established once at admission and remains unchanged across retries. Manager bounds the outer worker await by the remaining stage time. At most one retry is allowed for an explicitly classified transient provider/network/timeout failure while stage time remains. Cancellation, superseded invocation, invalid/permanent failure and total-stage expiry are not retryable. A provider socket timeout is a separate cap, not the complete HTTP request duration: a provider/client may spend time outside socket reads, and cancelling Manager's coroutine does not prove that remote inference stopped.

### Diagnosis-side published call

The published Diagnosis worker call is:

```python
await worker.diagnose(
    request,
    deadline=original_stage_deadline,
    request_timeout_seconds=30.0,
)
```

The bridge must map the Manager admission and trusted context into the typed Diagnosis request, map the absolute deadline without resetting it on retry, and pass the provider timeout separately. The timeout value configures a provider socket/request cap only to the extent the actual provider client honors it; it is not a strict wall-clock bound for the whole HTTP request. The configured adapter/isolated worker bridge remains external and has not been executed in this verification.

### Acceptance, revocation and audit ordering

Diagnosis acceptance and registered-revision revocation serialize through a conditional update of the same `RegisteredRevision` row inside their transactions. The transaction that obtains and commits the active row first defines the order. If revocation commits first, acceptance fails closed. If acceptance commits first, the Diagnosis result and its provenance/audit state are committed together; subsequent review checks and locks the revision row, and Repair rechecks registration before dispatch. A later revocation therefore blocks workflow progression. Lease acceptance similarly requires the current owner, exact generation, active uncancelled job and unexpired lease at the acceptance boundary. Rejected results retain invocation failure state and an incident audit event while leaving the active workflow state unchanged.

The deterministic tests use independent SQLAlchemy sessions and a file-backed SQLite database. They cover stale/missing generation, lease expiry and reclamation, revision revocation during worker execution, revocation after acceptance before review, and rejection without workflow advancement. SQLite does not establish locking behavior on other supported database engines.

### Final verification snapshot

- Exact candidate `0319cdc32e7902fa0c0b248a827b53b50879c7c7`, detached worktree, Windows Python 3.12: full backend suite **155 passed** before the follow-up.
- Focused supervisor and dispatcher/concurrency suites: **52 passed**; migration regression: **4 passed**.
- Ruff lint passed. The candidate's changed Python files required formatting; those files were formatted in the follow-up and rechecked after its changes.
- Alembic migration regression and disposable schema checks are recorded in the final status document.
- Linux verification was unavailable: WSL is not installed on this host.
- The integrated worker bridge, provider behavior and Live Code RAG remain unverified. No production database engine beyond SQLite was exercised.

### Final post-correction results (2026-12-16)

The exact candidate on a detached Windows Python 3.12 worktree passed **155 tests** before follow-up. The shared worktree, including the follow-up and the pre-existing local Manager/concurrency edits, passed **159 tests**; focused supervisor/dispatcher/concurrency passed **56 tests**; migration regressions passed **4 tests**. Ruff lint, changed-Python formatting (**5 files already formatted**) and `git diff --check` passed. Disposable SQLite Alembic upgrade reached `a7c3e91f4b02`, and `alembic check` reported no new operations.

Independent-session race coverage exercises two concurrent acceptance attempts; revision revocation before acceptance; revocation after acceptance but before human review; missing or outdated lease generation; expiry and reclamation at the authoritative Diagnosis acceptance boundary; and late-result rejection with audit evidence and unchanged active run state. These tests use SQLite. No Linux environment was available because WSL is not installed. The published Diagnosis worker bridge/provider behavior and production database locking are unverified.
