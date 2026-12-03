# SENTINEL AI — Phase 1 Data Contracts & Schemas

## Purpose
This document defines the standardized Pydantic v2 data contracts for Neha's **Monitoring Agent** and **Reporting Agent** so they integrate cleanly with the Manager Agent (Delvin), Diagnosis Agent (Sahad), Repair Agent (Yadhulakshmi), Testing Agent (Sravan), and the React frontend.

## Models Overview

### Shared Enums & Envelopes (`backend/schemas/common.py`)
- **`IncidentSeverity`**: `low | medium | high | critical`
- **`IncidentStatus`**: Canonical `RunState` values (`detected`, `diagnosing`, `generating_patch`, `validating`, `revision_requested`, `awaiting_approval`, `approved`, `applying`, `verifying`, `restoring`, `resolved`, `rejected`, `manual_review`, `unresolved`, `error`, `reported`).
- **`AgentType` / `AgentStatus` / `CheckStatus` / `ReportOutcome`**: Canonical enum types aligned with `NEHA_BACKEND_MODULE_SPECIFICATION.md`.
- **`ApiResponse[T]` / `ApiErrorResponse` / `ApiMeta`**: Standard `{ "data": ..., "meta": { "request_id", "schema_version" } }` and `{ "error": ..., "meta": ... }` envelopes.
- **`WorkflowEnvelope`**: Shared workflow metadata (`schema_version`, `incident_id`, `run_id`, `stage`, `status`, `created_at`, `input_revision`, `error`).

### Monitoring Agent (`backend/schemas/incident.py`)
- **`ApplicationLog`**: Raw/structured log event (`source_event_id`, `timestamp`, `level`, `message`, `app_id`, `repository_revision`, `stack_trace`, `metadata`).
- **`DetectedIncident`**: Normalized incident emitted by Monitoring Agent for Manager Agent ingestion (`incident_id`, `run_id`, `source_event_id`, `error_type`, `message`, `severity`, `app_id`, `repository_revision`, `stack_trace`, `log_reference`, `fingerprint`, plus workflow envelope fields).

### Reporting Agent (`backend/schemas/report.py`)
- **`DiagnosisResult`**: Root-cause hypothesis, affected files, uncertainty, and artifact reference.
- **`RepairResult`**: Patch `candidate_id`, `patch_hash`, `version`, `changed_files`, and artifact reference.
- **`TestingResult`**: Validation `CheckStatus`, pass/fail counts, and artifact reference.
- **`ApprovalInfo` / `VerificationInfo`**: Human decision and post-application verification evidence.
- **`IncidentReport`**: Versioned report aggregating incident, diagnosis, patch, testing, approval, verification, `final_outcome`, and `limitations`.

## Assumptions Requiring Team Confirmation
1. **ID Ownership**: `DetectedIncident.incident_id` generates a default `inc_<hex>` ID if not supplied; confirm with Delvin whether Manager Agent overwrites or owns `incident_id` and `run_id` at ingestion.
2. **Canonical `BACKEND_ARCHITECTURE.md`**: Not yet present in this repository; schemas should be cross-checked against it once shared.
3. **Extra Fields**: Models use `extra="forbid"` to catch contract drift early; confirm if any upstream agent needs `extra="ignore"` during initial integration.
