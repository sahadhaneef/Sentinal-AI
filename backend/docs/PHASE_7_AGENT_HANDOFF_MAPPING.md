# SENTINEL AI - Phase 7 Agent Handoff and Evidence Mapping

## 1. Purpose

This document defines the expected information flow between the
SENTINEL AI agents and identifies the data and evidence required
for the Monitoring Agent, Incident Tracking module and Reporting Agent.

This mapping is a preparation document. It does not represent a
confirmed shared backend implementation.

## 2. Workflow Overview

Expected conceptual workflow:

1. Monitoring Agent detects an application failure.
2. Monitoring Agent creates and submits an incident payload.
3. Manager Agent accepts and orchestrates the workflow.
4. Diagnosis Agent investigates the incident.
5. Repair Agent generates a proposed repair.
6. Testing Agent validates the proposed repair.
7. Approval is obtained according to the project's approval policy.
8. Repair is applied in the approved isolated workflow.
9. Verification determines whether the application recovered.
10. Reporting Agent generates the final incident report.

The exact orchestration, ordering, retry and rollback behavior
must be confirmed with the shared backend owner.

## 3. Monitoring Agent Handoff

### Producer
Monitoring Agent.

### Expected receiver
Manager Agent or shared incident ingestion service.

### Information expected in the incident payload

- incident_id, subject to shared ID ownership confirmation.
- run_id, when available or assigned by the shared workflow.
- app_id.
- detected_at.
- severity.
- error_type.
- message.
- fingerprint.
- source log information.
- metadata.
- input revision or repository revision, when available.
- schema version.
- stage information.

### Handoff requirements

- Validate the payload against the agreed shared schema.
- Preserve sensitive information redaction.
- Preserve deduplication behavior.
- Preserve application isolation.
- Avoid creating conflicting incident identifiers.
- Record handoff failure where supported.
- Define retry behavior with the shared backend.

## 4. Manager Agent Responsibilities

The Manager Agent is expected to coordinate the workflow.

Responsibilities requiring confirmation:

- Incident ingestion.
- Incident ID ownership.
- Run ID creation.
- Agent invocation.
- Lifecycle status coordination.
- Agent result collection.
- Evidence association.
- Retry and failure handling.
- Approval workflow coordination.
- Workflow termination.
- Reporting invocation or report retrieval integration.

The Monitoring Agent and Reporting Agent must not independently
duplicate Manager Agent orchestration responsibilities.

## 5. Diagnosis Agent Handoff

### Producer
Diagnosis Agent.

### Expected receiver
Manager Agent and downstream Repair Agent.

### Expected information

- incident_id.
- run_id.
- diagnosis summary.
- suspected cause.
- diagnostic evidence.
- relevant source references.
- affected component.
- severity or impact information, when applicable.
- diagnosis status.

### Reporting relevance

Diagnosis information may be included in the incident report.

The report must distinguish a suspected cause from a confirmed cause.

## 6. Repair Agent Handoff

### Producer
Repair Agent.

### Expected receiver
Manager Agent and Testing Agent.

### Expected information

- incident_id.
- run_id.
- repair candidate identifier.
- repair description.
- patch or change reference.
- candidate hash, where applicable.
- repair status.
- relevant evidence references.

### Safety requirements

- Proposed changes must be traceable.
- Repair candidates must be associated with the correct incident.
- Repairs must not be applied without the required approval.
- Arbitrary execution must not be permitted.
- Repair evidence must be available to downstream agents.

## 7. Testing Agent Handoff

### Producer
Testing Agent.

### Expected receiver
Manager Agent and approval or verification workflow.

### Expected information

- incident_id.
- run_id.
- candidate identifier.
- candidate hash, where applicable.
- test execution status.
- test results.
- validation summary.
- failed checks.
- evidence references.

### Reporting relevance

Testing results must be associated with the correct repair candidate.

A failed or incomplete test must not be treated as successful validation.

## 8. Approval Handoff

### Producer
Shared approval workflow or authorized approver.

### Expected receiver
Manager Agent and repair execution workflow.

### Expected information

- incident_id.
- run_id.
- repair candidate identifier.
- candidate hash, where applicable.
- approval decision.
- approval status.
- approval evidence reference.
- approver identity or approved attribution format.
- approval timestamp.

### Safety requirements

- Approval must apply to the correct candidate.
- Approval must not be inferred from successful tests.
- Rejected or missing approval must not be treated as authorization.
- Approval requirements must be preserved during integration.

## 9. Verification Handoff

### Producer
Verification workflow or Testing Agent, as confirmed by
the shared architecture.

### Expected receiver
Manager Agent and Reporting Agent.

### Expected information

- incident_id.
- run_id.
- repair candidate identifier.
- candidate hash, where applicable.
- verification status.
- verification summary.
- verification evidence reference.
- verification timestamp.
- recovery confirmation, when available.

### Reporting relevance

Verification evidence must support the reported incident outcome.

Missing or conflicting verification evidence must not result
in a falsely resolved incident.

## 10. Incident Tracking Integration

Incident Tracking must preserve:

- incident_id.
- application association.
- run_id association.
- incident status.
- lifecycle history.
- timestamps.
- responsible agent.
- evidence references.
- relevant status transitions.

The shared persistent repository must be confirmed before
the current in-memory implementation is replaced.

Lifecycle event persistence and incident updates must be
coordinated to avoid inconsistent state and history.

## 11. Reporting Agent Inputs

The Reporting Agent is expected to receive or be provided with:

### Incident information
- Incident identity.
- Application information.
- Detection timestamp.
- Severity.
- Incident description.
- Incident status.
- Incident lifecycle history.

### Diagnosis information
- Diagnosis summary.
- Suspected cause.
- Diagnostic evidence.

### Repair information
- Repair candidate identifier.
- Repair description.
- Candidate hash, where applicable.
- Repair status.
- Repair evidence.

### Testing information
- Test status.
- Test results.
- Validation summary.
- Testing evidence.

### Approval information
- Approval decision.
- Approval status.
- Approval evidence.
- Candidate association.

### Verification information
- Verification status.
- Verification evidence.
- Recovery result.

### Workflow information
- run_id.
- Relevant agent stages.
- Workflow outcome.
- Failure or rejection reasons.

All evidence must be associated with the correct incident
and workflow.

## 12. Reporting Output

The Reporting Agent is responsible for:

- Report generation.
- Outcome classification.
- Incident summary.
- Workflow history.
- Diagnosis summary.
- Repair summary.
- Testing summary.
- Approval summary.
- Verification summary.
- Evidence references.
- Report timestamps.
- Report version.
- Markdown artifact.
- HTML artifact.
- Sensitive information redaction.
- Safe artifact writing.

The shared backend must define report persistence,
retrieval and API integration.

## 13. Outcome Safety Rules

- Missing evidence must not be fabricated.
- Conflicting evidence must not be ignored.
- Successful testing alone does not prove application recovery.
- Approval alone does not prove application recovery.
- A repair candidate must be linked to the correct incident.
- A verification result must be linked to the correct candidate
  and workflow.
- Resolved outcomes must require the agreed resolution evidence.
- Uncertain outcomes must be handled conservatively.
- Manual review must remain available.

## 14. Integration Questions Pending Confirmation

- What is the canonical incident payload?
- Who owns incident_id?
- Who creates run_id?
- How is run_id propagated?
- How are agent results stored?
- How are repair candidates uniquely identified?
- Is candidate hash required across agents?
- How is testing evidence associated with candidates?
- How is approval associated with candidates?
- How is verification evidence stored?
- How are lifecycle events persisted?
- How does the Reporting Agent obtain workflow history?
- How are reports persisted and versioned?
- Which API routes are responsible for report retrieval?
- What happens when an agent fails?
- What happens when evidence is missing?
- How are retry and rollback handled?
- What are the canonical shared status transitions?

## 15. Integration Boundaries

Monitoring Agent:
- Detects.
- Classifies.
- Redacts.
- Deduplicates.
- Submits incident payloads.

Incident Tracking:
- Tracks incident state.
- Records lifecycle history.
- Supports retrieval and filtering.
- Requires shared persistent implementation for integration.

Manager Agent:
- Orchestrates the shared workflow.
- Coordinates agents and workflow state.

Diagnosis Agent:
- Investigates failure.

Repair Agent:
- Proposes repair candidates.

Testing Agent:
- Validates repair candidates.

Approval Workflow:
- Controls authorization according to the project policy.

Verification:
- Confirms recovery.

Reporting Agent:
- Collects and summarizes workflow evidence.
- Classifies outcomes conservatively.
- Generates report artifacts.

Shared Backend:
- Owns shared APIs and persistence according to the agreed architecture.

## 16. Current Status

Agent handoff and evidence mapping: PREPARED.

Shared workflow confirmation: PENDING.

Shared backend implementation review: PENDING.

Integration implementation: PENDING.

Integration tests: PENDING.
