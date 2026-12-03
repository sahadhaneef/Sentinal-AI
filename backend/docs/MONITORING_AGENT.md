# SENTINEL AI — Monitoring Agent Documentation

## 1. Supported Error Categories
The Monitoring Agent (`backend/monitoring/monitoring_agent.py`) processes `ERROR` and `CRITICAL` logs (`INFO` and `WARNING` are ignored) and classifies them using explicit, rule-based matching:
- `database_connection_error` (`severity: high`, `status: detected`) — matches `"database"` with `"connection"`, `"could not be established"`, `"host unreachable"`, or `"connectionerror"`.
- `runtime_worker_error` (`severity: critical`, `status: detected`) — matches `"runtimeerror"`, or `"worker"` with `"crash"`, `"failure"`, or `"unhandled exception"`.
- `unsupported_error` (`severity: high`, `status: manual_review`) — fallback for any other `ERROR`/`CRITICAL` log.

## 2. Sensitive Data Redaction
`MonitoringAgent.redact_sensitive_data` and `MonitoringAgent.redact_metadata` redact:
- Passwords, API keys, secrets, client secrets, private keys, access tokens (`key=value` / `key: value`)
- `Bearer <token>` and `Authorization: <scheme> <credentials>` headers
- Database connection strings with embedded credentials (`scheme://user:pass@host`)
- Sensitive URL query parameters (`api_key`, `apikey`, `token`, `access_token`, `secret`, `password`, `passwd`, `auth`, `key`)
- Email addresses (`[REDACTED_EMAIL]`)
- Nested `dict`/`list`/`tuple` metadata values recursively

**Limitations:** Regex-based redaction catches common structured patterns and known key names; it cannot guarantee detection of arbitrary, unstructured, or custom secret formats.

## 3. Fingerprint Generation
`MonitoringAgent.create_fingerprint` generates a deterministic `sha256:<hex>` digest from `app_id | error_type | normalized_message | normalized_stack_trace` after redaction. Event IDs and timestamps are excluded so equivalent errors deduplicate consistently while different `app_id`s remain isolated.

## 4. Deduplication & Persistent Storage Dependency
Currently uses `InMemoryDeduplicationStore` implementing `DeduplicationStore` (`is_duplicate`, `mark_seen`, `clear`). Fingerprints are **not** persisted across process restarts yet. Persistent deduplication/cursor storage depends on Delvin's shared backend persistence interface.

## 5. Manager Agent Handoff Interface
`ManagerHandoffProtocol` defines `submit_incident(incident: DetectedIncident) -> Any`, and `MonitoringAgent.handoff_incident(incident, manager)` submits validated `DetectedIncident` payloads without coupling to FastAPI or Manager internals.

## 6. Pending Team Confirmations
- **`incident_id` and `run_id` ownership:** Currently `DetectedIncident` generates a default `inc_<hex>` `incident_id` and leaves `run_id=None`. Confirm with Delvin whether the Manager Agent assigns or overwrites these at ingestion.
