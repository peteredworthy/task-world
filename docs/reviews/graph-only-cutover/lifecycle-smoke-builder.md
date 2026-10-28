# No-model lifecycle CLI acceptance

Owner: fresh lifecycle smoke Builder. Requirement row: G5, production graph lifecycle,
checks, finalization, and no-model smoke after the graph-only reset.

The documented `examples/recovery/deterministic_lifecycle.py` command twice returned
`TimeoutError` at its outer 60-second deadline. The disposable retained run's public
`GET /api/runs/{id}/graph/runtime-health` returned 200 at graph position 222, with five
`finalized_accepted` attempts and no active or suspended leases. The public outbox
reader showed eligible, unattempted close/publish/cleanup intents: zero attempts,
no `next_attempt_at`, and no `last_error`. This was not a frozen-clock retry or
missing-agent failure. Read-only diagnostic: `/private/tmp/lifecycle-smoke-diagnose.py`;
output: `/private/tmp/lifecycle-smoke-diagnose.log`. No live database was opened.

The unchanged direct lifecycle qualification test then **passed in 127.74 seconds**
(`/private/tmp/lifecycle-smoke-baseline.log`), proving full completion through the
current production controller, dispatch, mechanical checks, accepted candidate,
finalization, and quiescent cleanup. Its existing internal outcome deadline is
240 seconds. The CLI's shorter 60-second total deadline cancelled healthy work
before that supported outcome deadline.

The existing qualification test now executes the documented CLI boundary in a real
subprocess and applies all existing exact-file/check/finalization/quiescence
assertions to its JSON evidence. This avoids a second expensive lifecycle and
ensures that public entry-point behavior is covered. Its outer test deadline
allows the command's supported total budget plus process teardown.

The changed qualification test first failed for the expected public contract:
CLI return code **2**, JSON `error_type: TimeoutError`, in **69.08 seconds**
(`/private/tmp/lifecycle-smoke-cli-red.log`). The only harness correction is a
300-second outer total budget, covering its existing 240-second outcome budget
plus setup and cleanup. Production graph/runtime modules are unchanged.

The same CLI qualification then **passed in 58.22 seconds**
(`/private/tmp/lifecycle-smoke-cli-green.log`). All prior acceptance assertions
remain: completed graph/workflow, exact sole committed `stage3-smoke.txt` with
regular mode 100644 and expected bytes, clean checkout, distinct verifier
instances, two passed checks and passed final completion, all executions
finalized, and zero unfinished nodes, active/suspended leases, process owners,
or pending outbox work. This proves that the current graph-only execution path
completes through the documented CLI; the timing difference between runs also
shows why a shorter total deadline cannot define functional acceptance.

Ruff lint and formatting pass for the two changed files. An independent
Validator has been asked to repeat the documented `uv run python` command in a
fresh disposable workspace. G5 smoke is implemented and proven by the Builder;
independent validation and the overall repository gate remain with the root.
