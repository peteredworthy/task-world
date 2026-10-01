# F03 task ownership implementation

The declared `StepConfig.id` and `TaskConfig.id` remain persistent keys. Their
editable titles are labels. Step IDs must be unique within a routine, and task
IDs within a step. Identifier validation rejects blank values, traversal
segments, backslashes, control characters and input-template markers while permitting lossless keys
such as `a/b`.

`orchestrator.graph.task_region_id(step_id, task_id)` now derives a UUIDv5 from
the JSON owner tuple. The containing run provides routine scope; the tuple does
not include a run ID, so reruns and label edits retain the same task identity.
No saved IDs are randomized on parsing, and no migration was added.

Compiler-created workers, verifiers, checks and fan-out nodes retain explicit
`step_id` and `task_id`. Dynamic admission assigns explicit ownership before
emitting canonical events. Existing regions preserve their owners; conflicting
owners or reuse of one owner for multiple regions are rejected. A same-patch
worker/verifier pair inherits its explicit owner independently of operation
order. Revision nodes retain that owner. Dispatch, clarification, progress,
bounded presentation and the UI use these fields instead of splitting a region
string.

Malformed explicitly supplied dynamic owner values are rejected through the
canonical typed owner validation. They cannot be silently replaced by defaults;
unhashable JSON values also produce controlled patch rejection.

Light event payloads and maintained task progress now retain ownership. Read
contract revision 11 refuses stale rows without that contract. Missing dynamic
ownership produces unavailable summary semantics rather than invented owners.
No running database or historical canonical events were changed.

The compiler also rejects actual duplicate generated node IDs. This catches
planner IDs normalized from `a/b` and `a-b`, plus the three-owner counterexample
`(a/b, c)`, `(a, b/c)`, `(01-a, b-c-01)`, whose positional worker suffix collided
with the third natural stem. API validation runs the same compiler structure
check and returns 422 with the colliding node and owners. This is a narrow
admission restriction, not a broad migration of graph node IDs.

## Behavior and proof

- Baseline: 73 compiler/projection cases passed before edits.
- Red before source changes: slash-bearing owner pairs collapsed to `a/b/c`;
  duplicate task definitions and seven unsafe-key cases were accepted. All nine
  intended-behavior counterexamples failed.
- Additional red probes showed duplicate planner node IDs and the three-owner
  generated worker collision before the generic compiler guard.
- The final boundary audit added four malformed dynamic owner cases (three red
  before the repair) and a templated key case (red before the repair). All now
  reject at admission. Parameterized task content and the repository's real
  dynamic/reliable-plan template still validate without run inputs, and create
  through the API when their required inputs are provided.
- Real temporary SQLite/Git run creation and production seeding preserve the
  two owners in the run response and topology. A canonical clarification for
  `(a/b, c)` counts only on that task; the exact escaped path for `(a, b/c)`
  returns HTTP 200 independently.
- The actual `useTask` hook fetched both owners from a temporary HTTP server:
  two successful queries, different region IDs, one distinct node each, and
  the correct titles. No HTTP response stub or runner mock was used.
- The independent validator exercised the production API client for both exact
  clarification URLs, generated-node collision rejection, history, pause/resume,
  and same-patch ownership. Its receipts are recorded separately by that role.

Regression evidence collected during implementation: 488 focused Python cases
passed before the additional generated-node guard; 144 API/compiler/identity
cases passed after that guard; 114 identity/patch admission cases passed after
the order-independent owner prepass; the two permanent UI selector cases passed.
Counts overlap and must not be added together. The integrated gate is owned by
the parent task; later gate corrections and results belong in its ledger.
The final identity, patch and real API suite passed 123 cases; targeted Pyright
reported no errors and Ruff check/format passed.
The eight-file slow regression pass then completed with 63 passed and 29
deselected in 216.74 seconds. It covered progress failure/retry ownership,
FR-01/13/18, final gate, startup recovery, run driver and default carrier paths;
the runner E2E cases require their separate opt-in. Its initial failures were
corrected by updating the remaining canonical `t-02` fixture IDs and constructing
the real `GraphRunDriver` instead of bypassing initialization with `__new__`.

## Reproduce the real HTTP UI proof

The retained source and observed response are
`task-identity-api-proof.py`, `task-identity-proof.config.ts.txt`,
`task-identity.proof.tsx.txt`, and `task-identity-product-receipt.json` in this
directory. The `.txt` UI sources are intentionally outside the product test
tree. They are copied into temporary UI paths only for this proof.

From this worktree, start the disposable API (no live database, no model):

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH="$PWD/src:$PWD" uv run --no-sync --offline python docs/reviews/architecture-followthrough-2026-10-01/task-identity-api-proof.py
```

While that foreground server runs, use a second terminal in the same worktree:

```sh
cp docs/reviews/architecture-followthrough-2026-10-01/task-identity-proof.config.ts.txt ui/task-identity-proof.config.ts
cp docs/reviews/architecture-followthrough-2026-10-01/task-identity.proof.tsx.txt ui/tests/task-identity.proof.tsx
npm --prefix ui test -- --config task-identity-proof.config.ts
rm ui/task-identity-proof.config.ts ui/tests/task-identity.proof.tsx
```

The API script writes its dynamically allocated loopback URL and run ID to
`/private/tmp/task-identity-api-proof.json`, which the proof reads. Stop the
foreground server with Ctrl-C; its database and Git repository are disposable.
The observed invocation passed one real HTTP hook test. The server used for
this implementation was stopped after independent validation completed.
