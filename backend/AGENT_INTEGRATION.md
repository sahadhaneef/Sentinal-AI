# SENTINEL AI ? Agent Integration Guide

## Manager trust and agent evidence contract

Manager is the only authority for repository trust, validation identity, workflow identity, approval, and evidence acceptance. Diagnosis, Repair, and Testing receive a Manager-issued trust context and must echo it exactly. Manager compares the echo with durable rows before accepting any result. Unknown, missing, stale, or mismatched identity fails closed.

### Repository and revision/snapshot lifecycle

`RepositoryTrustService` owns registration, adoption of legacy repositories, revocation, reactivation, and revision validation. New repositories start active at generation 1. Every actual active↔revoked transition increments the generation; repeating the resulting state is idempotent. Generations are never decremented or reused. Old repositories migrated from SQLite retain `trust_status=untrusted` and a null generation until explicit administrative adoption with actor and reason.

One `RegisteredRevision` row represents one exact registered revision/snapshot identity. The database enforces globally unique snapshot IDs; the same repository revision string may have multiple rows for distinct revision IDs and snapshots. Each row has its own monotonically increasing validation epoch and fresh validation ID. Revocation increments the epoch and clears the active ID; successful revalidation of the exact stored manifest increments it again and issues a new ID. A repository generation change also makes an existing validation stale until revalidated. Historical evidence retains its original values.

To revalidate legacy evidence, an authorized operator adopts the repository, verifies the preserved registered manifest against its stored content hash, and invokes revision revalidation with actor and reason. Legacy candidates and Testing results remain ineligible: create a new workflow run, candidate, and Testing run to produce current evidence. Never copy a current generation or validation identity onto an old record.

### Strict DTO contract

All Pydantic DTOs in `app.trust.contracts` are frozen, strict, and reject extra fields. `TrustContextDTO` has exactly `application_id`, `repository_id`, `repository_trust_generation`, `revision_id`, `repository_revision`, `snapshot_id`, `revision_validation_id`, and `revision_validation_epoch`.

Diagnosis receives `DiagnosisDispatchDTO` (`invocation_id`, `execution_id`, `incident_id`, `workflow_run_id`, aware `deadline_at`, `trust_context`). It returns `DiagnosisResultDTO` (the invocation/execution/incident/workflow IDs, `trust_context`, status `completed|manual_review`, and lowercase SHA-256 `result_sha256`).

Repair receives `RepairDispatchDTO` (`repair_invocation_id`, `incident_id`, `workflow_run_id`, `candidate_id`, `testing_run_id`, `accepted_diagnosis_id`, `diagnosis_sha256`, `trust_context`). It returns `RepairCandidateDTO` with those Repair/incident/workflow/candidate/Testing IDs and context, `patch_hash`, `base_revision`, optional `diff_artifact_id`, `diff`, `changed_files`, and `rationale`. Manager also validates patch bytes, paths, diff headers, and revision identity before persisting.

Testing receives `TestingDispatchDTO` (`testing_invocation_id`, `incident_id`, `workflow_run_id`, `testing_run_id`, `candidate_id`, `patch_hash`, `base_revision`, `trust_context`). It returns `TestingResultDTO` with those exact bindings, final `status`, `testing_attempt_number`, `is_final_attempt=true`, prior internal `attempts`, final `checks`, `environment_id`, and `duration_ms`. Check DTOs contain `name`, `status`, `exit_code`, `duration_ms`, optional `evidence_artifact_id`, and `evidence`; internal attempt DTOs contain `attempt_number`, `status`, `checks`, and `duration_ms`.

Internal retries are sequential attempts within one `testing_run_id`; only their final result is accepted and persisted. An intentional retest gets a new workflow run, candidate ID, and Testing run ID. A result cannot replace another run's result, even when candidate and patch bytes match. Manager persists accepted results with complete provenance and attempt metadata.

### Authorization and feature gate

Diagnosis review, Repair admission, Testing acceptance, candidate approval, and Controlled Apply compare complete evidence identity with current Manager records. Approval binds repository ID/generation, revision ID, snapshot ID, validation ID/epoch, candidate ID, patch hash, workflow run ID, and Testing run ID. Controlled Apply repeats those checks against immutable approval and final Testing evidence.

Controlled Apply is disabled by `CONTROLLED_APPLY_ENABLED=false` (the default) at both API route and service layer. Administrator role or `patch:apply` permission does not bypass the gate. Keep it false until joint integration and security verification are explicitly approved. Workflow lease owner, generation, expiry, and cancellation protections remain in force. Trust serialization occurs with final evidence acceptance; SQLite write locks are not held while an agent runs.

## Team Responsibilities

| Member | Agent / Component | Status in Codebase |
|---|---|---|
| **Delvin** | **Manager Agent, Shared Backend, DB, State Machine, Apply & Integration** | **Complete & Tested** |
| **Sahad** | **Diagnosis Agent & Code RAG** | Interface Defined / Development Stub |
| **Yadhulakshmi** | **Repair Agent** | Interface Defined / Development Stub |
| **Neha** | **Monitoring Agent & Reporting Agent** | Interface Defined / Development Stub |
| **Sravan** | **Testing Agent** | Interface Defined / Development Stub |

---

## Standard Agent Protocol

All agents implement the standard `AgentProtocol` abstract class defined in `backend/app/agents/registry.py`:

```python
from app.agents.registry import AgentProtocol, AgentType, AgentInput, AgentOutput

class MyAgent(AgentProtocol):
    agent_type = AgentType.DIAGNOSIS # or MONITORING, REPAIR, TESTING, REPORTING
    name = "Diagnosis Agent"
    owner = "Sahad"
    responsibility = "Connects errors to revision-bound code evidence with Code RAG."
    inputs = ["Error context, exact repository revision"]
    outputs = ["Cited hypothesis, uncertainty, suggested direction"]
    timeout_seconds = 120

    async def execute(self, inp: AgentInput) -> AgentOutput:
        # inp.incident_id: ID of the incident
        # inp.run_id: current active run ID
        # inp.repository_revision: application revision at time of detection
        # inp.extra: contextual dictionary (e.g. candidate_id, outcome, etc.)
        
        # Return structured AgentOutput
        return AgentOutput(
            success=True,
            data={ ... },
            duration_ms=450
        )
```

---

## How Teammates Plug In Their Agent

To replace a development stub with your completed module:

1. Place your agent implementation in `backend/app/agents/<your_agent>/`.
2. Implement `AgentProtocol`.
3. In `backend/app/agents/registry.py`:
   ```python
   from .my_agent import MyAgent
   
   registry = get_registry()
   registry.register(MyAgent())
   ```
4. The Manager Agent will automatically dispatch to your agent at the appropriate workflow stage!

---

## Specific Handoff Contracts

### 1. Sahad ? Diagnosis Agent (`AgentType.DIAGNOSIS`)
- **Input (`inp`)**:
  - `inp.incident_id`: Unique incident ID (e.g. `inc_001`).
  - `inp.run_id`: Active workflow run ID.
  - `inp.repository_revision`: Exact Git revision of the application when failure occurred.
  - `inp.extra["source_log"]`: Redacted stack trace/log snippet.
  - `inp.extra["error_type"]`: Classified error name (e.g. `NullReferenceError`, `ZeroDivisionError`).
  - `inp.extra["error_message"]`: High-level error description.
  - `inp.extra["application_id"]`: Application identifier (`app_demo`).
- **Output `data` schema**:
  ```json
  {
    "status": "completed", // or "manual_review" if no evidence / uncertain
    "hypothesis": "Root cause explanation",
    "confidence_label": "low" | "medium" | "high",
    "uncertainty": "Boundaries and limitations of hypothesis",
    "suggested_direction": "Recommended direction for repair",
    "evidence": [
      {
        "file_path": "src/registration.py",
        "symbol": "register_user",
        "start_line": 8,
        "end_line": 13,
        "repository_revision": "abc123",
        "artifact_id": "art_code_001",
        "excerpt": "name = payload[\"profile\"][\"name\"]"
      }
    ]
  }
  ```
  *(Note: The Manager Agent also automatically accepts alias fields `root_cause`, `suggested_fix`, and `affected_files` without error).*

### 2. Yadhulakshmi ? Repair Agent (`AgentType.REPAIR`)
- **Input**:
  - `inp.incident_id`
  - `inp.repository_revision`
- **Output `data` schema**:
  ```json
  {
    "diff": "--- a/src/registration.py\n+++ b/src/registration.py\n...",
    "patch_hash": "sha256:<sha256-hex-of-diff>",
    "changed_files": ["src/registration.py"],
    "rationale": "Guard null profile before accessing name",
    "base_revision": "abc123"
  }
  ```

### 3. Sravan ? Testing Agent (`AgentType.TESTING`)
- **Input**:
  - `inp.incident_id`
  - `inp.extra["candidate_id"]`
  - `inp.extra["patch_hash"]`
- **Output `data` schema**:
  ```json
  {
    "status": "passed", // or "failed"
    "checks": [
      {
        "name": "registration_reproduction",
        "status": "passed",
        "exit_code": 0,
        "duration_ms": 320,
        "evidence_artifact_id": "art_test_01",
        "evidence": "Reproduction test output"
      }
    ],
    "environment_id": "isolated_sandbox",
    "duration_ms": 500
  }
  ```

### 4. Neha ? Monitoring & Reporting (`AgentType.MONITORING` & `AgentType.REPORTING`)
- **Reporting Agent output `data` schema**:
  ```json
  {
    "summary": "Full incident summary narrative",
    "outcome": "resolved" | "rejected" | "unresolved",
    "limitations": [
      "Simulated reproduction only",
      "No production deployment attempted"
    ]
  }
  ```
# Manager trust and agent evidence contract

Manager is the only authority for repository trust, validation identity, workflow identity, approval, and evidence acceptance. Diagnosis, Repair, and Testing receive a Manager-issued trust context and must echo it exactly. Manager compares the echo with durable rows before accepting any result. Unknown, missing, stale, or mismatched identity fails closed.

## Repository and revision/snapshot lifecycle

`RepositoryTrustService` owns registration, adoption of legacy repositories, revocation, reactivation, and revision validation. New repositories start active at generation 1. Every actual active↔revoked transition increments the generation; repeating the resulting state is idempotent. Generations are never decremented or reused. Old repositories migrated from SQLite retain `trust_status=untrusted` and a null generation until explicit administrative adoption with actor and reason.

One `RegisteredRevision` row represents one exact `(repository_id, revision_id, snapshot_id)` identity. The database enforces globally unique snapshot IDs and an immutable revision row; a repository revision string can have multiple rows with distinct revision and snapshot IDs. Each row has its own monotonically increasing validation epoch and fresh validation ID. Revocation clears the active ID and increments the epoch; successful revalidation of the exact stored manifest increments it again and issues a new ID. A repository generation change also makes existing validation stale until the revision is revalidated. Historical evidence remains attached to its original values and is never rewritten during adoption, revocation, or revalidation.

To explicitly revalidate legacy evidence, an authorized operator first registers/adopts the repository, verifies the preserved registered manifest against its content hash, and invokes Manager's revision revalidation operation with an actor and reason. Legacy candidates and Testing results remain ineligible: create a new workflow run, candidate, and Testing run to produce fresh evidence. Do not copy a current generation or validation identity onto an old record.

## DTOs and exact agent payloads

All Pydantic DTOs in `app.trust.contracts` are frozen, strict, and reject extra fields. `TrustContextDTO` has exactly: `application_id`, `repository_id`, `repository_trust_generation`, `revision_id`, `repository_revision`, `snapshot_id`, `revision_validation_id`, and `revision_validation_epoch`.

Diagnosis receives `DiagnosisDispatchDTO`: `invocation_id`, `execution_id`, `incident_id`, `workflow_run_id`, aware `deadline_at`, and `trust_context`. It returns `DiagnosisResultDTO`: those invocation/execution/incident/workflow IDs, `trust_context`, status (`completed` or `manual_review`), and a lowercase SHA-256 `result_sha256`.

Repair receives `RepairDispatchDTO`: `repair_invocation_id`, `incident_id`, `workflow_run_id`, `candidate_id`, `testing_run_id`, `accepted_diagnosis_id`, `diagnosis_sha256`, and `trust_context`. It returns `RepairCandidateDTO`: the same Repair/incident/workflow/candidate/Testing IDs and context, `patch_hash`, `base_revision`, optional `diff_artifact_id`, `diff`, `changed_files`, and `rationale`. Manager additionally validates patch bytes, diff paths and headers, and revision identity before persisting the candidate.

Testing receives `TestingDispatchDTO`: `testing_invocation_id`, `incident_id`, `workflow_run_id`, `testing_run_id`, `candidate_id`, `patch_hash`, `base_revision`, and `trust_context`. It returns `TestingResultDTO` with those exact bindings, final `status`, `testing_attempt_number`, `is_final_attempt=true`, prior internal `attempts`, final `checks`, `environment_id`, and `duration_ms`. Check DTOs contain exactly `name`, `status`, `exit_code`, `duration_ms`, optional `evidence_artifact_id`, and `evidence`. Internal attempt DTOs contain exactly `attempt_number`, `status`, `checks`, and `duration_ms`.

Internal retries are sequential attempts within one `testing_run_id`; only the final result is accepted and persisted. An intentional retest gets a new workflow run, candidate ID, and Testing run ID. A result cannot replace another run's result, even if candidate and patch bytes are otherwise identical. Manager persists each accepted result with the complete trust context, candidate/patch/workflow/Testing IDs, attempt metadata, and final flag.

## Authorization and feature gate

Diagnosis review, Repair admission, Testing acceptance, candidate approval, and Controlled Apply each compare the complete evidence identity with current Manager records. Approval binds repository ID/generation, revision ID, snapshot ID, validation ID/epoch, candidate ID, patch hash, workflow run ID, and Testing run ID. Controlled Apply repeats those checks against the immutable approval and final Testing result.

Controlled Apply is disabled by `CONTROLLED_APPLY_ENABLED=false` (the default) at both the API route and service layer. Administrator role or `patch:apply` permission does not bypass the gate. Keep it false until joint integration and security verification are explicitly approved.

Workflow leases retain their existing owner, generation, expiry, and cancellation checks. Trust acceptance serialization occurs in the same short database transaction as final evidence acceptance; no SQLite write lock is held while an external agent runs.
