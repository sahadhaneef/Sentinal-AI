# SENTINEL AI Repair Agent

Repair proposes a small unified diff and checks it against an authorized,
immutable source snapshot. It returns one outcome per attempt to the Manager.
The workflow is Monitoring → Manager → Diagnosis → Manager → Repair → Manager
→ Testing → Manager → human approval → controlled Apply. Reporting receives
workflow outcomes through orchestration. Diagnosis owns root-cause analysis
and evidence. Repair receives that evidence through the Manager.

## Manager invocation

```python
from backend.app.agents.repair import RepairAgentService, RepairProposal, RepairRequest
from backend.app.agents.repair.mock_provider import MockProvider

request = RepairRequest.model_validate(manager_payload)
agent = RepairAgentService(
    MockProvider(offline_response_json),
    snapshot_resolver=manager_snapshot_resolver,
)
result = await agent.propose(request)
if isinstance(result, RepairProposal) and result.verification_status == "verified":
    # Manager may persist this exact candidate and schedule isolated Testing.
    ...
```

The Manager supplies application, incident and run IDs, the Diagnosis result
and revision-bound evidence, and source context containing the base revision,
canonical paths, exact UTF-8 text, per-file SHA-256 hashes and authorized
changed paths. On a subsequent attempt it can include the attempt number and
sanitized testing feedback bound to the previous candidate, patch hash and
base revision. The Manager validates that feedback association.

A `RepairProposal` contains the base revision, exact diff, prefixed SHA-256,
ordered changed paths, rationale and verification status. A `RepairError`
contains a stable code and a sanitized message. Both are immutable models.
The default proposal status is `unverified` and that status is ineligible for
Testing. `Verified` means that the diff passed Repair's checks against the
trusted snapshot. Functional correctness and human approval are separate gates.

## Trusted snapshot verification

Call `await RepairAgentService(provider, snapshot_resolver=resolver).propose(request)`.
The Manager must inject a trusted, server-side resolver keyed by the authoritative
application, incident and run. It supplies the expected base revision, the
immutable source bytes, the configured allowlist, and regular-file and ancestry
provenance. A request revision or a matching request hash cannot establish trust
on its own. The resolver must raise `SnapshotError` when it cannot establish the
current authorized snapshot. Filesystem-backed capture must establish root
confinement, check every ancestor and final entry for symlinks and Windows
junctions or other reparse points, and capture bytes without a check/read race.
The package does not provide a live filesystem resolver.

The request's UTF-8 text and prefixed SHA-256 must match the captured bytes
exactly, including line endings. Verification accepts paired unified headers
with matching plain paths or conventional `a/` and `b/` prefixes, followed by
hunks modifying existing files. Diff control records use LF. A CR in a body
record represents the CR in a CRLF source line. Missing final newlines use the
standard marker. Portable paths use ASCII letters, digits, dots, hyphens and
underscores within slash-delimited components. Alias spellings, binary
patches, create/delete/rename operations and Git or timestamp metadata are
rejected. The validator compares bytes in memory and never writes source files.

## Candidate handoff

A direct service result with `verification_status="verified"` is eligible for
the Manager to hand off to isolated Testing. The status is scoped to the exact
immutable snapshot and diff. Manager owns candidate ID, version allocation
and append-only persistence of the exact base revision, diff, digest and
changed paths. Testing and controlled Apply must independently recheck candidate
identity, exact diff and hash, base revision and filesystem safety in their own
workspaces before operating. Apply also requires the separate human approval
and passing test checks.


## Errors and provider configuration

`GroqProvider` reads `GROQ_API_KEY` and `GROQ_MODEL` from the process environment.
Choose a model available to your account that supports JSON-object responses.
Keep the API key in the deployment's secret configuration. `MockProvider`
uses supplied response text or a configured failure for offline work.

Manual-review diagnoses bypass the provider. Malformed requests and failed
snapshot checks produce `INVALID_INPUT`. Rejected model proposals produce
`INVALID_PROPOSAL`. Expected provider failures produce `PROVIDER_ERROR` with
a sanitized category such as configuration, authentication, timeout, rate
limit or unavailable. Unexpected errors produce `INTERNAL_ERROR`. Cancellation
propagates to the caller.

Groq uses a 20-second SDK timeout and disables SDK retries. Repair makes at
most one provider call per attempt. Manager owns retry decisions, deadlines
and candidate revision limits. A transient transport failure and a new
candidate requested after Testing are separate workflow events.

## Offline verification

From the repository root in PowerShell, using the existing virtual environment:

```powershell
& .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider backend/tests/unit/repair
& .venv/Scripts/ruff.exe check --no-cache backend/app/agents/repair backend/tests/unit/repair
& .venv/Scripts/ruff.exe format --check --no-cache backend/app/agents/repair backend/tests/unit/repair
```

The resolver tests exercise the provenance contract with synthetic records.
Before team integration, Manager must supply and review a production resolver,
enforce application and run authorization, and preserve candidate identity
through persistence and orchestration. Testing owns isolated execution and
functional checks, and controlled Apply owns original-application writes after
human approval. Reporting owns the incident report.


## Shared Manager backend

The existing FastAPI lifespan registers Repair when
`REPAIR_SNAPSHOT_POLICY_ENTRYPOINT=module.path:callable` is configured.
Groq is declared in the optional `repair` dependency group. For the backend setup
that installs packages individually, install `groq>=1.7,<2` and export
`GROQ_API_KEY` and `GROQ_MODEL` into the process environment. Offline tests
inject an adapter with a mock provider.

The async policy receives `(RegisteredRevisionDTO, incident_id, run_id)`.
It returns a tuple of exact manifest paths only after authorizing those edits
and verifying capture-time regular-file and safe-ancestry evidence for this
application, repository, revision, snapshot and manifest digest. An absent,
denied or inconclusive decision must return an empty tuple or raise.
The ordinary Diagnosis manifest records byte identity and does not establish
path provenance or authorization. The deployment must supply the evidence
and policy. Integration reads bytes through the existing manifest and blob
store and finishes the database transaction before model inference.

Verified candidates store the exact diff and digest. An immutable diff
artifact distinguishes the verified handoff from legacy demo artifacts.
Testing must be real and must return candidate ID, hash and base revision.
Repair retries use bound failed-check statuses and exit codes, with raw test
evidence excluded from the provider prompt. The Manager blocks Controlled
Apply for these candidates pending owner review of exact-byte handling.

Run the combined offline tests from the integration worktree root with
`PYTHONPATH` including both that root and its `backend` directory. Use
`python -B -m pytest -p no:cacheprovider backend/tests/test_repair_integration.py backend/tests/unit/repair`
in the environment with the common backend test dependencies installed.
