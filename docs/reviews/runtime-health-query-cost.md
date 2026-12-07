# Runtime health readback cost

The dashboard's validation cleanup notice polls `/api/runs/{run_id}/graph/gate-cleanup`.
This endpoint reads at most 257 recent canonical run events before filtering them
and reports `partial` when that tail cannot establish the state of every active
execution. The graph API qualification test checks the complete request with
10,000 audit events from another run and 10,000 older events from the same run.

The separate, more detailed `/api/runs/{run_id}/graph/runtime-health` endpoint
still has unbounded historical fallback queries for runtime reconciliation and
runner observations. SQLite may choose the aggregate index and inspect many
unrelated events within the run. During development, a request with 10,000
same-run audit events executed approximately 103,000 SQLite VM instructions,
including two such fallback scans. Index selection varied with database setup.
That endpoint remains available for detailed historical readback, but the new
dashboard notice does not poll it. Bounded retrieval of all of those facts
requires a completeness-aware read model or an explicitly partial response;
that work is not established by the cleanup endpoint's test.
