# SENTINEL AI - Phase 7 Integration Readiness

## 1. Purpose

This document prepares the Monitoring Agent, Incident Tracking module,
and Reporting Agent for integration with the shared SENTINEL AI backend.

This phase is preparation only. No shared API, database, Manager Agent,
or other team-owned implementation is assumed to be available yet.

## 2. Current Verified Modules

### Monitoring Agent
- Rule-based log monitoring and error classification.
- Sensitive information redaction.
- Incident fingerprinting and deduplication.
- DetectedIncident payload generation.
- Manager handoff protocol.
- Optional integration with IncidentTrackingService.

### Incident Tracking
- Incident repository protocol.
- In-memory repository implementation.
- Incident lifecycle tracking.
- Lifecycle history.
- Incident registration and retrieval.
- Filtering by application, status, scope and severity.
- Sorting support.
- Resolution evidence requirements.

### Reporting Agent
- Report generation from downstream agent results.
- Conservative outcome classification.
- Evidence-aware resolution decisions.
- Manual review when required evidence is missing.
- Markdown and HTML report rendering.
- Sensitive information redaction.
- HTML escaping.
- Artifact writing, versioning and cleanup on partial failure.

### Verification Baseline
- Python version: 3.12.4
- Pytest version: 8.4.2
- Last verified backend test suite: 50 passed.

## 3. Shared Architecture Dependencies

The following components require review before integration:

- Manager Agent implementation.
- Shared backend architecture specification.
- Shared API route structure.
- Database and repository implementation.
- Incident ID ownership.
- Run ID ownership.
- Lifecycle event persistence.
- Reporting artifact and report version persistence.
- Shared API response and error contracts.

## 4. Incident ID and Run ID Ownership

The following questions must be confirmed with the shared backend owner:

- Which component creates incident_id?
- Does the Monitoring Agent-generated incident ID remain authoritative?
- Does the Manager Agent assign or replace incident IDs?
- Which component creates run_id?
- How are incident IDs and run IDs linked?
- How are duplicate incidents handled across applications?
- How are incident IDs and run IDs preserved across agent handoffs?

No ID ownership changes should be implemented until the shared architecture is confirmed.

## 5. Incident Projection Mapping

The current Monitoring Agent incident model and the shared
frontend IncidentProjection may have different field names and
requirements.

Potential mapping differences:

- incident_id versus id
- app_id versus application_id
- created_at versus detected_at
- optional fingerprint versus required fingerprint
- optional repository_revision versus required repository_revision

An explicit mapping or adapter may be required.

The shared projection must not be populated with fabricated values.
Missing information must be handled according to the agreed contract.

## 6. Incident Lifecycle Integration

The shared integration must establish:

- Canonical incident status definitions.
- Allowed lifecycle transitions.
- Lifecycle event persistence.
- UTC timestamp handling.
- Agent attribution.
- Run ID association.
- Evidence references.
- Incident history retrieval.
- Transactional consistency between lifecycle events and incident updates.

The current in-memory implementation is a reference implementation
for testing and integration preparation, not the shared persistent database.

## 7. Reporting Integration Requirements

The shared workflow must provide the Reporting Agent with:

- Incident details.
- Incident lifecycle history.
- Diagnosis results.
- Repair candidate details.
- Repair evidence.
- Testing and validation results.
- Approval information.
- Verification results.
- Relevant run IDs.
- Relevant candidate IDs or hashes.
- Evidence references.
- Report version information.

Evidence must be associated with the correct incident and workflow.

Missing, conflicting, or incomplete evidence must not result in
a falsely resolved incident.

## 8. Report Outcome and Status Compatibility

The Reporting Agent uses ReportOutcome.

The shared incident lifecycle uses IncidentStatus.

These enums must not be treated as interchangeable.

The integration must either:

- Preserve ReportOutcome as the reporting-specific outcome, or
- Define and validate an explicit mapping to the shared incident status.

The mapping must account for outcomes such as verification_failed
and manual_review.

## 9. Shared API Integration

The shared backend owner is expected to define and implement
the shared API routes and their ownership.

Integration review must cover:

- API base path.
- Request and response schemas.
- Response envelopes.
- Error envelopes.
- Incident retrieval.
- Incident filtering.
- Incident history.
- Report retrieval.
- Report version retrieval.
- Monitoring start and stop.
- Application registration.
- Dashboard integration.

The Monitoring and Reporting modules must not create duplicate
shared API routes without team agreement.

## 10. Database Integration

The current incident repository and deduplication store are
in-memory implementations.

Integration must determine:

- Shared persistent repository implementation.
- Persistent deduplication storage.
- Lifecycle event persistence.
- Transaction and rollback behavior.
- Incident retrieval and filtering.
- Report storage.
- Report version history.
- Artifact storage location.
- Restart and recovery behavior.

The current in-memory implementation should remain available
for isolated tests unless the agreed architecture requires changes.

## 11. Security and Safety Requirements

- Sensitive information must remain redacted in logs and reports.
- HTML report output must remain escaped.
- Arbitrary code execution must not be permitted.
- Repairs must be tested in an isolated environment.
- Approval requirements must be preserved.
- Production changes must not be applied without the agreed approval workflow.
- Repository paths and sensitive filesystem details must not be exposed to the frontend.
- Evidence must be validated before incidents are marked resolved.

## 12. Integration Acceptance Criteria

Integration will be considered ready for acceptance when:

- Monitoring can submit incidents to the shared workflow.
- Incident IDs and run IDs remain consistent.
- Duplicate incidents are handled correctly.
- Incident lifecycle events are persisted.
- Shared incident projections are correctly mapped.
- Diagnosis, repair, testing and approval evidence is linked.
- Reporting receives the correct workflow evidence.
- Reports are generated for the correct incidents.
- Report outcomes and incident statuses are compatible.
- Shared API responses match the agreed contract.
- Report retrieval works through the shared API.
- Database persistence works correctly.
- Existing unit tests remain successful.
- Integration tests pass.
- Security and approval requirements are preserved.

## 13. Pending Team Coordination

Awaiting the shared backend owner:

- Latest backend architecture specification.
- Manager Agent implementation.
- Shared database and repository structure.
- Shared API route implementation.
- Incident ID ownership confirmation.
- Run ID ownership confirmation.
- Lifecycle event persistence design.
- Report persistence and retrieval design.

## 14. Current Phase Status

Phase 7A - Integration Preparation: IN PROGRESS

Phase 7B - Shared Architecture Review: PENDING

Phase 7C - Integration: PENDING

Phase 7D - Integration Testing: PENDING

Phase 7E - Finalization: PENDING

No integration implementation should proceed until the shared
architecture and ownership decisions have been reviewed.
