
# SENTINEL AI — Reporting Agent Documentation

## 1. Architecture

- **`ReportingAgent` (`backend/reporting/reporting_agent.py`)**: Validates workflow results (`incident_id`, `run_id`, `candidate_id`, `patch_hash`), determines conservative `ReportOutcome`, and builds versioned `IncidentReport` objects.
- **`MarkdownReportRenderer` / `HtmlReportRenderer` (`backend/reporting/renderer.py`)**: Render validated `IncidentReport` objects using Jinja2 templates in `backend/reporting/templates/`.
- **`ReportArtifactWriter` (`backend/reporting/renderer.py`)**: Writes UTF-8 Markdown and HTML artifacts into a configured output directory with path traversal protection and overwrite prevention.

## 2. Outcome Determination

The Reporting Agent supports five outcomes:

- **`RESOLVED`**: Only when all required repair, testing, approval and verification evidence is available and consistent.
- **`REJECTED`**: When human approval explicitly rejects the proposed repair.
- **`VERIFICATION_FAILED`**: When verification status is `failed`, `error` or `timeout`.
- **`UNRESOLVED`**: When testing status is `failed`, `error` or `timeout`.
- **`MANUAL_REVIEW`**: When required workflow evidence is missing or incomplete.

### Resolution requirements

An incident can be marked `RESOLVED` only when:

1. A repair result exists.
2. Testing has passed.
3. Testing references the same candidate ID and patch hash as the repair.
4. Human approval is `approve`.
5. Approval references the same candidate ID and patch hash as the repair.
6. Verification has passed.
7. A non-empty verification evidence reference is available.

Conflicting candidate IDs or patch hashes are rejected during validation.

Missing evidence cannot be treated as successful resolution.

## 3. Security and Redaction

Before rendering, report content is copied and sanitized.

Sensitive-data redaction covers relevant fields including:

- Report summary.
- Diagnosis hypothesis and uncertainty.
- Diagnosis affected-file entries and references.
- Repair changed-file entries and references.
- Testing references.
- Approval comments.
- Verification evidence references.
- Workflow stage history.
- Error information and limitations.

Redaction uses `MonitoringAgent.redact_sensitive_data`.

### HTML safety

- `HtmlReportRenderer` uses Jinja2 automatic escaping.
- This helps prevent unsafe HTML injection and cross-site scripting through rendered report content.

### Artifact safety

`ReportArtifactWriter`:

- Validates incident IDs against `^[A-Za-z0-9_-]+$`.
- Validates positive integer report versions.
- Checks that resolved paths remain inside the configured output directory.
- Refuses to overwrite existing artifacts.
- Uses exclusive file creation.
- Attempts to clean up files created by the current operation if a subsequent write fails.

### Security limitations

- Redaction is pattern-based and cannot guarantee detection of every possible secret.
- Markdown output is intended as a readable report, not executable content.
- Artifact storage currently uses the local filesystem.

## 4. Report Templates

The Reporting Agent uses two Jinja2 templates:

- `backend/reporting/templates/incident_report.md.j2`
- `backend/reporting/templates/incident_report.html.j2`

Both templates present the incident summary, diagnosis, repair information, testing, approval, verification and limitations.

## 5. Pending Shared Backend Integration (Delvin)

The following items require coordination with the shared backend owner:

- Persistent report version history and artifact storage ownership.
- `GET /incidents/{id}/report` FastAPI route returning the agreed API response structure.
- Confirmation of the mapping between `ReportOutcome` and frontend `IncidentStatus`.
- Integration with the shared incident repository and workflow lifecycle.
- Confirmation of the final report projection and frontend data contract.

The Reporting Agent does not independently execute repairs, approve patches, or deploy changes.

## 6. Testing

Reporting-specific tests:

```powershell
..\..\.venv\Scripts\python.exe -m pytest backend\tests\test_reporting_agent.py backend\tests\test_reporting_artifacts.py -v
```

Complete backend tests:

```powershell
..\..\.venv\Scripts\python.exe -m pytest backend\tests -v
```

Latest verified full backend test result after Reporting Agent hardening:

**47 passed.**
