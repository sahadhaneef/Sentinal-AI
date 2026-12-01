# D4C.1 final manifest integrity

## Inspected revisions

Diagnosis baseline: 251a73105c4a48b2970f4603a3c1fbed34c75d0d.
Manager contract and tests: 5f2709da9d7386ec01c77ee369914a42f027c9e3.
Manager handoff: 0332003cef8f7c8b9b20f5e65fe0165cf287d1e6. The pinned
contract and tests are identical between the two inspected Manager revisions.
The full contract implementation, contract tests and handoff were read from
Git objects. No Manager checkout, ORM, migration or runtime module was copied.

## Compatibility mapping

| Concern | Diagnosis v1 boundary |
| --- | --- |
| InvocationContext and InvocationAdmissionDTO | All twelve fields transfer through strict validation. The published local worker still enforces portable identifiers and its existing length restrictions. Manager admissions outside this intersection fail closed. |
| RegisteredRevisionRequest | Application, repository and revision IDs only. Validate the returned DTO against the request before reading bytes. |
| RegisteredRevisionDTO | Compare all five coordinates against admission. Manager repository_revision and manifest_sha256 correspond to the older Diagnosis revision and manifest_hash. |
| ManifestReadRequest | Contains all five immutable registered coordinates, including revision string and snapshot. |
| ManifestReadResult and ManifestReadResponse | New response preserves all echoed scope, artifact_id, declared_sha256 and declared_size_bytes. These are the equivalents of the old manifest_artifact_id, manifest_hash and content_size. |
| ScopedArtifactReadRequest | Full Manager request extends the older scope with repository_id and snapshot_id. Check every coordinate before lookup. |
| ScopedArtifactReadResult and ScopedArtifactReadResponse | Full response adds all scope fields and content_type. Compare with separately read metadata before using bytes. |
| AuthoritativeArtifactMetadataReader | Call get_authoritative_artifact_metadata(ArtifactMetadataRequest) before read_scoped_incident_artifact(ScopedArtifactReadRequest). No expected digest is taken from the content response. |
| ScopedSourceFileReadRequest and response | read_scoped_source_file takes full admitted scope and the exact manifest path, artifact ID, digest, size and bound. Validate echoed scope and all metadata against that request. |
| Citation and source evidence | Manager EvidenceCitationDTO carries path, artifact, revision, inclusive lines and excerpt. Supply snapshot identity separately since the DTO omits it. The legacy RAG snapshot and file references have standalone meanings and cannot be automatically treated as Manager artifact IDs. |

The synchronous reader signatures match the pinned wire implementation.
Reader values are copied through strict DTO validation at the boundary.
Manager must bridge its async persistence to detached values without holding
transactions during inference or passing sessions into workers. The prior
trusted invocation module and public Diagnosis, retrieval and Manager-facing
wire shapes were kept as published.

## Verification sequence

- Revalidate detached registration, check all immutable scope coordinates,
  and obtain scoped manifest bytes. Bound the declared size and check the
  actual length and exact SHA-256 before parsing.
- Parse strict UTF-8 JSON with duplicate keys, unknown fields and invalid
  types rejected. The supported schema is sentinel.source-manifest.v1.
  Reject moving aliases, noncanonical NFC POSIX paths, traversal, reserved
  Windows components, case-folded path collisions and repeated artifact IDs.
  The limits are 1 MiB manifest, 10,000 entries, 4 MiB per source file, 64 MiB
  declared aggregate, and 16 MiB per incident artifact. Digests are 64 lowercase
  hexadecimal characters. No text or newline normalization precedes hashing.
- Resolve a source path only through the verified manifest. Scope and
  metadata must match the admitted request. Hash and size verification
  precede strict UTF-8 decoding. No reader fallback or filesystem lookup
  occurs in Diagnosis.
- Verify citations against the current snapshot, exact file entry and
  verified bytes. Match the Manager implementation's splitlines() and
  LF-joined excerpts, with one-based inclusive bounds. CRLF is hashed
  as stored. Citation integrity does not establish causal correctness.
- Compare incident artifact scope, content type, size and hash with
  authoritative metadata from the separate reader before returning bytes.

The pure Manager wire module and its tests are pinned locally with formatting
and import changes. Diagnosis also rejects path control characters and
surrogates, and translates excessive JSON nesting to a normal rejection.
These deliberate stricter cases are separate from the preserved Manager
fixtures. Reader implementations are synthetic in tests. There is no live
Manager registration or retrieval wiring.

## Readiness and publication inventory

- app/agents/diagnosis/quality/manager_contract_v1.py
- app/agents/diagnosis/quality/verified_source.py
- tests/diagnosis/quality/test_manager_contract_v1.py
- tests/diagnosis/quality/test_verified_source.py
- docs/DIAGNOSIS_D4C1_FINAL_MANIFEST_INTEGRITY.md

The older unpublished binder and its tests are outside this candidate.
D4C.1 independent verification is the scope of this candidate. D4C.2 still
requires canonical Manager repository, artifact and source readers,
authoritative durable admission, cancellation and atomic acceptance. D4C.3
still requires runtime registration and a proven human review gate before
Repair. D5B is pending end-to-end acceptance. The migration implementation
and its rollout remain Manager-owned. Existing Windows browser startup,
native process exit and stderr decoding limitations remain open.

## Actual regression results

- Windows Ruff lint and formatting passed. The focused contract and D4B
  worker suite passed 109 tests in 45.96 seconds, including all 21 worker
  tests. The 21 original Manager contract tests separately passed against
  the pinned upstream implementation. The same 21 fixtures passed against
  the Diagnosis copy alongside the additional reader composition tests.
- Linux Docker Ruff lint and formatting passed. The full backend suite
  passed 441 tests in 119.13 seconds, with zero failures and skips. This
  included live browser/API adapter and schema checks and the existing
  retrieval, reasoning and worker regression suites. The D5A image was
  overlaid with the published trusted contract, its test, and the four
  candidate Python paths. The legacy binder and tests were absent.
- Git diff check passed. Branch and remote Diagnosis HEAD remained at
  251a73105c4a48b2970f4603a3c1fbed34c75d0d. Manager's remote-tracking
  ref was refreshed for inspection. No files were staged, committed,
  pushed or merged, and no branch was created.

## Targeted publication corrections

The earlier review showed that a copied nonportable Diagnosis application ID
could reach the revision reader because the boundary reapplied only Manager's
broader schema. Both read entry points now strictly revalidate the entire
Python-mode serialized admission against InvocationContext before conversion
to the Manager DTO. Tests cover valid original and copied admissions,
malformed identifiers, attempt, deadline, and missing fields from unchecked
construction or copies. Reader mocks confirm rejection before any read.

The pinned path validator reserved ASCII COM1–COM9 and LPT1–LPT9 but accepted
the superscript-digit variants of both device families. Diagnosis now reserves
COM and LPT followed by ¹, ² or ³ in every component, with existing
case, extension, trailing-space, trailing-dot and NFC rules preserved.
The original Manager fixtures are preserved. This is an intentional
portability difference and Manager should adopt the same rule.
[Microsoft file-naming rules](https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file)

The trusted reader objects remain in-process dependencies. Validation
does not confer authority on a reader constructed by an untrusted caller.
The publication scope remains independent primitives, with live Manager
authorization, authoritative persistence, atomic acceptance, live retrieval
wiring, and human review before Repair still pending. Prior verification
counts above are historical.

Fresh corrected-candidate verification: Linux Docker passed all 480 backend
tests in 107.22 seconds, including live browser/API and schema checks. Native
Windows passed all 148 focused tests in 37.96 seconds, including 21 D4B
spawn-worker tests. The three original review probes passed separately.
Ruff lint and formatting passed on both platforms. The 21 unchanged Manager
fixtures passed against both implementations. Six differential checks
confirmed the pinned Manager accepts the superscript device variants that
Diagnosis now rejects. The isolated candidate excluded the unpublished
legacy binder, unrelated changes, and local project databases.
