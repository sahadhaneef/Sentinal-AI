# SENTINEL AI - Phase 7 Integration Contract Gap Analysis

## 1. Purpose

This document identifies potential contract mismatches, integration
dependencies and unresolved decisions in the Monitoring Agent,
Incident Tracking and Reporting Agent modules.

This analysis is based on the current module audit and previously
shared frontend contract information.

It is a preparation document. Findings must be verified against
the actual shared backend implementation before integration.

## 2. Gap Classification

- CRITICAL: Must be resolved to avoid unsafe, inconsistent or
  incorrect workflow behavior.
- HIGH: Must be resolved for reliable shared integration.
- MEDIUM: Requires clarification or improvement.
- PENDING: Requires confirmation from the shared backend owner.

## 3. Identified Contract Gaps

### GAP-01: Incident ID Ownership

Priority: CRITICAL
Status: PENDING CONFIRMATION

Current observation:
- DetectedIncident can generate an incident_id.
- The shared backend may also assign incident IDs.

Risk:
- Duplicate, conflicting or overwritten incident identifiers.
- Tracking and reporting records may refer to different incidents.

Required resolution:
- Confirm the canonical incident ID owner.
- Define whether the Monitoring Agent generates or receives
  the incident ID.
- Define how duplicate submissions are handled.
- Ensure all downstream records use the canonical ID.

Owner for confirmation:
- Shared Backend / Manager Agent owner.

### GAP-02: Run ID Ownership and Propagation

Priority: HIGH
Status: PENDING CONFIRMATION

Current observation:
- run_id can be absent from the initial monitoring incident.
- The shared Manager Agent may create the workflow run.

Risk:
- Agent results, lifecycle events and reports may not be linked
  to the same workflow execution.

Required resolution:
- Confirm run_id creation and ownership.
- Define when run_id is assigned.
- Define propagation to all agents.
- Define handling for failed or interrupted runs.

Owner for confirmation:
- Shared Backend / Manager Agent owner.

### GAP-03: DetectedIncident to IncidentProjection Mapping

Priority: HIGH
Status: IDENTIFIED

Current observation:
- Monitoring and tracking projections have different field
  names or requirements.

Potential field differences:
- incident_id versus id.
- app_id versus application_id.
- created_at versus detected_at.
- Optional fingerprint versus required fingerprint.
- Optional repository_revision versus required revision.

Risk:
- Validation failures.
- Incorrect projection data.
- Missing or fabricated values during conversion.

Required resolution:
- Create an explicit adapter at the integration boundary.
- Confirm canonical field names.
- Preserve original incident data where required.
- Never fabricate missing revision or fingerprint data.
- Define behavior when required fields are unavailable.

Owner:
- Monitoring / Incident Tracking / Shared Backend.

### GAP-04: ReportOutcome versus IncidentStatus

Priority: CRITICAL
Status: IDENTIFIED

Current observation:
- ReportOutcome and IncidentStatus represent different
  concepts and contain different values.
- ReportProjection currently uses an IncidentStatus-based
  outcome field.
- Reporting results include ReportOutcome values.
- verification_failed is not directly represented as
  an IncidentStatus value in the audited status set.

Risk:
- Invalid status conversion.
- Reports showing incorrect lifecycle status.
- Incorrect outcome classification.

Required resolution:
- Define separate lifecycle status and report outcome fields
  wherever the shared contract requires both.
- Define explicit outcome-to-status mapping only where needed.
- Preserve verification failure as a meaningful report outcome.
- Avoid silently converting distinct outcomes into one status.

Owner:
- Reporting Agent / Shared Backend owner.

### GAP-05: Canonical Lifecycle Status Transitions

Priority: HIGH
Status: PENDING CONFIRMATION

Current observation:
- Incident Tracking currently implements lifecycle behavior.
- The shared Manager Agent may coordinate workflow status.

Risk:
- Conflicting lifecycle transition logic.
- Invalid state transitions.
- Incorrect lifecycle history.

Required resolution:
- Confirm the canonical lifecycle status set.
- Confirm valid transition rules.
- Identify the lifecycle transition owner.
- Ensure tracking does not duplicate Manager orchestration.
- Confirm how error, rejection and manual review transitions
  are recorded.

Owner:
- Shared Backend / Manager Agent / Incident Tracking.

### GAP-06: In-Memory Tracking versus Shared Persistence

Priority: CRITICAL
Status: IDENTIFIED

Current observation:
- Existing tracking reference implementations use in-memory
  repositories and deduplication stores.

Risk:
- Data loss after restart.
- Tracking data unavailable across backend components.
- Duplicate or inconsistent records across workflow services.

Required resolution:
- Confirm the shared database and persistence architecture.
- Identify shared repository interfaces.
- Replace or adapt in-memory implementations only after
  shared persistence is confirmed.
- Preserve deduplication and incident retrieval behavior.
- Ensure test isolation.

Owner:
- Shared Backend / Database owner / Incident Tracking.

### GAP-07: Lifecycle Event and Incident State Consistency

Priority: HIGH
Status: IDENTIFIED

Current observation:
- Lifecycle events and incident repository updates are
  separate integration concerns.

Risk:
- Incident status updated without corresponding event.
- Lifecycle history recorded without updated incident state.
- Inconsistent reporting.

Required resolution:
- Define transaction or consistency strategy.
- Confirm persistence behavior for lifecycle events.
- Define recovery behavior when a persistence operation fails.
- Avoid silently losing lifecycle history.

Owner:
- Shared Backend / Incident Tracking.

### GAP-08: Reporting Agent Workflow Input

Priority: HIGH
Status: IDENTIFIED

Current observation:
- Reporting Agent accepts workflow result data and produces
  reports.
- Shared persistence and workflow history retrieval are
  not yet confirmed.

Risk:
- Reports may omit agent stages or evidence.
- Reporting may depend on manually supplied incomplete data.

Required resolution:
- Confirm the source of incident lifecycle history.
- Confirm how diagnosis, repair, testing, approval and
  verification results are retrieved.
- Define the canonical report input contract.
- Ensure evidence is linked to the correct incident and run.

Owner:
- Reporting Agent / Shared Backend.

### GAP-09: Evidence and Repair Candidate Association

Priority: CRITICAL
Status: PENDING CONFIRMATION

Current observation:
- Multiple workflow stages produce evidence.
- Repair candidates and their results require association
  with the correct incident and workflow.

Risk:
- Testing evidence may refer to a different repair candidate.
- Approval may apply to an incorrect candidate.
- Verification may not prove recovery of the approved change.

Required resolution:
- Confirm candidate ID ownership.
- Confirm candidate hash requirements.
- Link testing, approval and verification evidence to
  the correct candidate.
- Define evidence reference storage.
- Validate evidence associations before report generation.

Owner:
- Shared Backend / Repair / Testing / Approval / Verification.

### GAP-10: Reporting Artifact Persistence and Retrieval

Priority: HIGH
Status: IDENTIFIED

Current observation:
- Reporting Agent creates Markdown and HTML artifacts.
- Shared report persistence and retrieval routes are not
  confirmed.

Risk:
- Reports unavailable through the frontend.
- Report files disconnected from incident records.
- Report versions overwritten or lost.

Required resolution:
- Confirm shared report storage.
- Define report versioning.
- Define report-to-incident association.
- Define report retrieval API.
- Confirm safe artifact storage and access controls.

Owner:
- Reporting Agent / Shared Backend.

### GAP-11: Frontend API Response Envelope

Priority: HIGH
Status: PENDING CONFIRMATION

Previously shared frontend contract:

API base:
- /api/v1

Expected response:
- data
- meta
- request_id
- schema_version

Expected error response:
- error
- code
- message
- details
- meta

Risk:
- Backend response incompatibility.
- Frontend parsing failures.
- Error handling inconsistencies.

Required resolution:
- Confirm the shared API envelope.
- Ensure all shared routes use the agreed response format.
- Confirm validation error format.
- Confirm schema version compatibility.
- Avoid introducing independent response formats.

Owner:
- Shared Backend / Frontend owner.

### GAP-12: Incident API Projection and Filters

Priority: MEDIUM
Status: PENDING CONFIRMATION

Previously shared frontend contract references:
- IncidentDetail projections.
- Incident query scopes: all, open, closed, candidates,
  pending.
- Sort values: detected_desc, detected_asc, severity_desc.

Risk:
- Frontend filters cannot be supported consistently.
- Backend may expose incompatible field names.
- Candidate or pending incidents may be incorrectly classified.

Required resolution:
- Confirm canonical IncidentDetail projection.
- Confirm filter definitions.
- Confirm sort behavior.
- Confirm pagination and response metadata if applicable.
- Ensure projections do not expose filesystem paths.

Owner:
- Shared Backend / Frontend owner / Incident Tracking.

### GAP-13: Schema Version Compatibility

Priority: MEDIUM
Status: PENDING CONFIRMATION

Current observation:
- Existing module schemas use versioned contract information.
- Frontend contract references schema_version 1.0.

Risk:
- Contract drift between agents and API.
- Incompatible changes introduced without coordination.

Required resolution:
- Confirm canonical schema version.
- Define version compatibility rules.
- Confirm how breaking changes are handled.
- Ensure schema versions are consistent across shared responses
  and relevant agent handoffs.

Owner:
- Shared Backend / Frontend owner.

### GAP-14: Failure, Retry and Recovery Behavior

Priority: HIGH
Status: PENDING CONFIRMATION

Current observation:
- Agent failures, handoff failures and workflow interruptions
  require coordinated handling.

Risk:
- Lost incidents.
- Duplicate workflow executions.
- Inconsistent incident status.
- Unclear recovery behavior.

Required resolution:
- Define retry ownership and limits.
- Define failure recording behavior.
- Confirm retry safety and idempotency.
- Define workflow interruption handling.
- Confirm rollback or restoration ownership.
- Define manual review behavior.

Owner:
- Shared Backend / Manager Agent owner.

### GAP-15: Sensitive Information and Evidence Redaction

Priority: HIGH
Status: REVIEW REQUIRED

Current observation:
- Monitoring and Reporting require sensitive information
  handling and safe artifact generation.

Risk:
- Sensitive log data, secrets or repository information
  may appear in incident records or reports.

Required resolution:
- Confirm shared redaction policy.
- Ensure log redaction occurs before persistence and handoff
  where appropriate.
- Ensure report artifacts are redacted.
- Confirm safe evidence reference handling.
- Avoid exposing local repository paths through API responses.

Owner:
- Monitoring Agent / Reporting Agent / Shared Backend.

## 4. Frontend Integration Constraints

The integration must preserve the previously shared frontend
contract where confirmed by the team:

- API base path: /api/v1.
- snake_case field naming.
- Standard response envelope.
- Standard error envelope.
- IncidentDetail projection.
- Supported incident scope filters.
- Supported incident sorting.
- No browser-facing repository paths.
- Report retrieval through the agreed shared API.

These constraints must be verified against the current
frontend and backend implementation before final integration.

## 5. Integration Readiness Checklist

[ ] Canonical incident ID ownership confirmed.
[ ] run_id ownership confirmed.
[ ] Canonical incident payload confirmed.
[ ] Monitoring handoff adapter agreed.
[ ] Incident projection mapping agreed.
[ ] Lifecycle status transition ownership agreed.
[ ] Shared repository and persistence architecture confirmed.
[ ] Lifecycle persistence consistency strategy confirmed.
[ ] Candidate ID and hash association confirmed.
[ ] Testing evidence association confirmed.
[ ] Approval evidence association confirmed.
[ ] Verification evidence association confirmed.
[ ] ReportOutcome and IncidentStatus mapping resolved.
[ ] Reporting input contract confirmed.
[ ] Report persistence and versioning confirmed.
[ ] Report retrieval API confirmed.
[ ] API response and error envelopes confirmed.
[ ] Incident query filters and sorting confirmed.
[ ] Schema version compatibility confirmed.
[ ] Retry, failure and recovery strategy confirmed.
[ ] Redaction and safe artifact handling confirmed.
[ ] Integration tests defined.

## 6. Ownership and Confirmation

Monitoring Agent and Reporting Agent module preparation:
- Neha.

Shared architecture, orchestration and persistence:
- Requires confirmation from shared backend owner.

Frontend compatibility:
- Requires confirmation against the current frontend.

Cross-agent evidence contracts:
- Requires confirmation from the respective agent owners.

## 7. Current Status

Contract gap analysis: PREPARED.

Gap identification from current module audit: COMPLETED.

Shared backend verification: PENDING.

Team contract confirmation: PENDING.

Integration code changes: NOT STARTED.

Integration testing: PENDING.

This document must be updated as confirmed decisions replace
pending assumptions.
