# SENTINEL AI - Phase 7 Integration Validation and Test Plan

## 1. Purpose

This document defines the validation strategy for integrating the Monitoring Agent, Incident Tracking, Reporting Agent and shared SENTINEL AI backend.

The objective is to verify that integrated modules exchange consistent data, maintain incident lifecycle integrity, preserve evidence associations, handle failures safely and remain compatible with the frontend.

This is a preparation plan. Actual integration tests must be adapted to the confirmed shared architecture and implementation.

## 2. Current Baseline

Local module baseline:

- Python: 3.12.4
- pytest: 8.4.2
- Existing backend test suite: 50 passing tests
- Monitoring Agent: implemented and tested.
- Incident Tracking: implemented and tested.
- Reporting Agent: implemented and tested.
- Report artifact generation: implemented and tested.

The baseline must be revalidated before integration changes are introduced.

## 3. Testing Principles

- Preserve existing unit tests.
- Do not replace passing tests with weaker tests.
- Validate contracts at integration boundaries.
- Use isolated test data and temporary storage.
- Avoid using real production applications or credentials.
- Never apply unapproved repairs during integration testing.
- Use controlled sample logs and test applications.
- Verify failure handling, not only successful workflows.
- Verify report generation without exposing sensitive information.
- Ensure test runs do not depend on another team member's local machine.
- Keep integration changes separate from unrelated module changes.

## 4. Integration Test Categories

### IT-01: Monitoring Agent to Manager Handoff

Objective:

Verify that the Monitoring Agent submits valid incident data to the shared orchestration layer.

Validation:

- Incident payload conforms to the agreed schema.
- Application identifier is preserved.
- Incident severity is preserved.
- Detection timestamp is valid.
- Fingerprint and deduplication behavior are preserved.
- Relevant log evidence is included safely.
- Handoff failure is handled appropriately.
- Duplicate incident submissions follow the agreed policy.
- No sensitive information is unnecessarily exposed.

Expected result:

A valid incident is accepted by the shared backend according to the confirmed handoff contract.

### IT-02: Incident ID and Run ID Consistency

Objective:

Verify identifier ownership and consistency across the workflow.

Validation:

- Incident ID is assigned by the confirmed owner.
- Run ID is assigned by the confirmed owner.
- IDs remain consistent across workflow stages.
- Downstream agent results refer to the correct incident and run.
- Reports refer to the correct incident and run.
- Duplicate or conflicting identifiers are handled safely.

Expected result:

All integrated records refer to the same canonical incident and workflow execution.

### IT-03: Incident Projection and Adapter Validation

Objective:

Verify the conversion between Monitoring Agent output, tracking records and shared API projections.

Validation:

- Field names are mapped correctly.
- Required fields are validated.
- Optional fields are preserved where applicable.
- Missing required information is handled without fabrication.
- Severity and status values are mapped consistently.
- Projection conversion errors are handled appropriately.

Expected result:

Valid incident data can be converted into the agreed shared incident representation.

### IT-04: Incident Lifecycle Integration

Objective:

Verify incident lifecycle behavior within the shared orchestration workflow.

Validation:

- Initial incident state is recorded correctly.
- Lifecycle transitions follow agreed rules.
- Invalid transitions are rejected or handled appropriately.
- Lifecycle events are associated with the correct incident.
- State updates and history remain consistent.
- Interrupted workflows can be represented correctly.
- Rejected and manual-review cases are handled.

Expected result:

Incident lifecycle history and incident state remain consistent throughout the workflow.

### IT-05: Repository and Persistence Integration

Objective:

Verify incident tracking against the confirmed shared persistence implementation.

Validation:

- Incident records can be created and retrieved.
- Lifecycle history can be retrieved.
- Deduplication behavior is preserved.
- Data persists across application restart where persistence is expected.
- Repository operations follow agreed interfaces.
- Failure during persistence is handled safely.
- Test data remains isolated.

Expected result:

Shared persistence provides consistent incident and lifecycle data.

### IT-06: Cross-Agent Evidence Association

Objective:

Verify that downstream evidence is associated with the correct incident, run and repair candidate.

Validation:

- Diagnosis evidence is associated correctly.
- Repair candidate identifiers are preserved.
- Testing results refer to the correct candidate.
- Approval refers to the correct candidate.
- Verification refers to the correct candidate and approved change.
- Evidence associations are validated.
- Invalid or missing evidence references are handled safely.

Expected result:

Evidence cannot silently become associated with an unrelated incident or candidate.

### IT-07: Repair, Testing and Approval Safety

Objective:

Verify safe interaction between the shared workflow, repair and testing stages.

Validation:

- Repair candidates are represented consistently.
- Candidate identifiers and hashes are preserved where required.
- Testing occurs in the agreed isolated environment.
- Failed tests prevent unsafe progression according to the workflow policy.
- Approval is required where specified.
- Approval is associated with the correct candidate.
- Unauthorized repair application is prevented.

Expected result:

The workflow enforces the agreed testing and approval requirements.

### IT-08: Verification and Recovery

Objective:

Verify post-repair verification and recovery handling.

Validation:

- Verification results are associated with the correct candidate.
- Verification evidence is retained.
- Failed verification is represented correctly.
- Restoration or rollback is handled by the confirmed owner.
- Recovery status is recorded correctly.
- Manual review is possible where automated recovery is not appropriate.

Expected result:

Verification and recovery outcomes are accurately represented without unsafe automated actions.

### IT-09: Reporting Agent Integration

Objective:

Verify Reporting Agent integration with shared workflow data.

Validation:

- Canonical incident data is retrieved.
- Diagnosis results are included.
- Repair information is included.
- Testing evidence is included.
- Approval information is included where applicable.
- Verification information is included.
- Lifecycle history is included where required.
- Report outcomes are represented correctly.
- Missing workflow stages are handled honestly.
- Report generation failures are handled safely.

Expected result:

Reports accurately reflect the workflow data available for the incident.

### IT-10: Report Artifact and Retrieval Integration

Objective:

Verify report generation, storage and retrieval.

Validation:

- Markdown artifacts can be generated.
- HTML artifacts can be generated.
- Artifacts are linked to the correct incident.
- Report versions are preserved where required.
- Shared storage behavior is confirmed.
- Report retrieval follows the agreed API.
- Unauthorized access is prevented.
- Artifacts do not expose sensitive data.

Expected result:

Reports can be stored and retrieved using the confirmed shared architecture.

### IT-11: Frontend API Compatibility

Objective:

Verify compatibility with the shared frontend contract.

Validation:

- API base path follows the agreed contract.
- Response field naming follows snake_case.
- Response envelope is consistent.
- Error envelope is consistent.
- Request IDs and schema versions are handled correctly.
- Incident projections are compatible.
- Incident scopes are supported as agreed.
- Sorting is supported as agreed.
- Pagination is handled where applicable.
- Repository paths are not exposed to the browser.

Expected result:

Integrated backend responses can be consumed by the shared frontend.

### IT-12: Failure, Retry and Idempotency

Objective:

Verify failure handling at integration boundaries.

Validation:

- Failed handoffs are recorded or handled appropriately.
- Retry behavior follows the agreed policy.
- Retry limits are respected.
- Duplicate requests are handled safely.
- Repeated requests do not cause unintended duplicate actions.
- Interrupted workflows are represented correctly.
- Recovery behavior is documented.
- Manual review is available where required.

Expected result:

Failures do not silently corrupt workflow state or trigger unsafe duplicate actions.

### IT-13: Sensitive Information and Redaction

Objective:

Verify safe handling of logs, evidence and report artifacts.

Validation:

- Secrets are not exposed in reports.
- Sensitive log values are redacted according to policy.
- Evidence references are handled safely.
- API responses do not expose local filesystem paths.
- Report artifacts follow safe access controls.
- Error messages do not disclose unnecessary internal information.

Expected result:

Sensitive information is protected across monitoring, handoff, reporting and frontend delivery.

### IT-14: End-to-End Workflow

Objective:

Validate the integrated workflow using a controlled test application and sample data.

Workflow:

1. Monitoring Agent detects a configured issue.
2. Incident is submitted to the shared backend.
3. Manager Agent coordinates the workflow.
4. Diagnosis Agent returns diagnostic results.
5. Repair Agent provides a repair candidate.
6. Testing Agent validates the candidate.
7. Approval is recorded according to policy.
8. Repair application occurs only within the approved test environment and authorization policy.
9. Verification Agent or agreed verification component validates the result.
10. Incident lifecycle and evidence are recorded.
11. Reporting Agent generates the final incident report.
12. Frontend retrieves the incident and report using the agreed API.

Expected result:

The complete workflow is traceable, consistent, safe and compatible with the shared system.

## 5. Regression Testing

After integration changes:

- Run all existing backend tests.
- Run new integration tests.
- Run schema and contract validation.
- Run artifact generation tests.
- Run lifecycle and persistence tests.
- Run the end-to-end workflow test.
- Investigate failures before declaring integration complete.

Existing baseline command:

    ..\..\ .venv\Scripts\python.exe -m pytest backend\tests -v

The command above is a reference only. Use the correct project-relative path when executing it.

## 6. Integration Completion Criteria

Integration is considered ready for review when:

- [ ] Existing tests remain passing.
- [ ] Shared backend architecture has been confirmed.
- [ ] Monitoring handoff contract is validated.
- [ ] Incident ID and run ID ownership are confirmed.
- [ ] Incident projection mapping is validated.
- [ ] Lifecycle integration is validated.
- [ ] Shared persistence integration is validated.
- [ ] Evidence associations are validated.
- [ ] Repair and testing safety requirements are validated.
- [ ] Approval requirements are validated.
- [ ] Verification and recovery behavior is validated.
- [ ] Reporting Agent consumes confirmed workflow data.
- [ ] Report artifacts are generated and retrieved.
- [ ] Frontend contract compatibility is validated.
- [ ] Failure and retry behavior is validated.
- [ ] Redaction and security requirements are validated.
- [ ] End-to-end workflow is tested in an isolated environment.
- [ ] Integration findings are documented.
- [ ] Team review is completed.

## 7. Current Status

Integration validation plan: PREPARED.

Existing local module tests: BASELINE VERIFIED.

Shared backend integration tests: PENDING.

Cross-agent integration tests: PENDING.

End-to-end workflow tests: PENDING.

Integration code changes: PENDING SHARED ARCHITECTURE CONFIRMATION.

Final integration review: PENDING.

This plan must be updated as the shared implementation and integration requirements are confirmed.
