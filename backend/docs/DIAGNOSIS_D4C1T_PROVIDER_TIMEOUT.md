# D4C.1-T Diagnosis provider timeout

Diagnosis previously took an absolute monotonic stage deadline and used only the
configured `DiagnosisSettings.timeout_seconds` for Ollama. The worker now
accepts an optional per-invocation socket timeout through its internal interface.
The public Diagnosis and Manager wire schemas are unchanged.

## Invocation contract

```python
await worker.diagnose(request, deadline=original_stage_deadline, request_timeout_seconds=30.0)
await diagnose_from_manager(
    value, worker, deadline=original_stage_deadline, request_timeout_seconds=30.0
)
bound_context, outcome = await supervisor.run(
    worker, deadline=original_stage_deadline, request_timeout_seconds=30.0
)
```

All three entry points take an optional keyword-only
`request_timeout_seconds: float | None = None`. The first two return
`WorkerOutcome`. The trusted `SupervisedInvocation.run` returns
`tuple[InvocationContext, WorkerOutcome]` after checking admission and binding
the actual worker result. The existing wire adapter remains an unregistered
translator. Manager must supply any override from trusted server configuration,
outside the public request envelope.

The override accepts finite numbers from 0.1 through 120 seconds, matching the
existing configured range. It can exceed the configured default of 30 seconds
within that range. Booleans, strings, non-finite values and out-of-range values
are rejected as `invalid_request` before dispatch. The same internal
`WorkItem` validates the JSON again after spawn. Omission or null uses the
child's configured timeout. Invocation state is kept in immutable child
`ExecutionControl`, leaving the shared factory and settings untouched.

## Socket and stage deadlines

`OllamaProvider(settings: DiagnosisSettings, control: ExecutionControl | None = None)`
continues to expose `reason(context: ReasoningContext) -> str`. Before opening
the Ollama request, `ExecutionControl.timeout(configured: float) -> float`
selects the override or configured value and caps it by the remaining stage
budget. An already expired or cancelled stage prevents the HTTP call. The
resulting timeout reaches `opener.open(request, timeout=...)` and the underlying
connection/read socket. It is a blocking socket-operation limit. The separate
monotonic deadline bounds the whole stage, including queueing, spawn, retrieval,
reasoning and result validation, and is never extended by an override.

A direct or wrapped socket timeout checks cancellation and stage expiry before
being classified as `provider_timeout`. The existing retry policy applies only
to provider timeouts and explicitly transient provider/network failures.
Stage expiry, cancellation, configuration and invalid invocation failures,
worker failure, and evidence failures remain ineligible. Diagnosis performs
one attempt. Manager owns at most one eligible retry with fresh invocation and
attempt identities and the original deadline.

## Manager handoff

Pass the configured socket cap separately from the original monotonic stage
deadline. The socket cap should stay within the validated configuration range
and Manager may enforce a stricter configured cap than Diagnosis's 120-second
maximum. Pass the configured cap without reducing it to the remaining budget,
even if the remaining stage budget falls below 0.1 seconds. Diagnosis performs
the final remaining-budget clamp at the HTTP boundary. Manager's outer wait
must follow the stage deadline. Configure the Manager worker bridge to preserve
this separation before registration.

Trusted admission, manifest/source integrity, citation validation, stale-result
rejection, process termination and reaping still apply. Reaping the client
process does not establish that the Ollama server stopped generating. Verify
server-side cancellation separately in integration. Live inference, detached
reader/spool transport, and Manager atomic result acceptance are outside this
candidate. Controlled Apply remains disabled.

## Verification

- Disposable Linux Docker, Python 3.12.16 and Node 24.15.0, with
  `uv sync --locked --offline`: 494 passed, zero failed or skipped.
- Native Windows, Python 3.12.16: 159 focused tests passed, zero failed or
  skipped. Covered local HTTP, worker isolation and reaping, trusted invocation,
  and verified source. The spawn fixture recorded actual socket timeouts of
  0.75, 30, 1.5, and 30 seconds on successive calls.
- Ruff lint, Ruff format check and Git diff check passed. The isolated tests
  used the published base plus only this candidate. An initial baseline-only
  test run was excluded from candidate counts.
- Native Windows browser acceptance and live Ollama server-side cancellation
  were not evaluated. The existing Windows browser limitations remain open.
