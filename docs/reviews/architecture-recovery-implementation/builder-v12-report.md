# Builder v12 — R04 G25/G26 and R07/R08 G27

Acknowledged criteria SHA ee842c94014fc4e30e153a7acc1843d76da42841746829425b47d5a78e8f21ac. Prior v11 full target and progress correction remain unchanged. No whole-task completion claim.

The additional combined-suite check exposed a real app dependency ownership defect: cached APIRoute handlers captured the first application's dependency_overrides_provider. Two real in-memory apps with distinct FileCrashBarrier collaborators returned the first app nonce through the second application's actual GET, in both request orderings. These red tests preceded the fix.

Cache hits now clone each cached route, preserve expensive compiled dependency topology/response fields, and bind a fresh FastAPI route handler to the receiving app's override provider. The receiving app's overrides now select its own collaborators. Clearing the second application's overrides leaves first-app readback intact. Cache stays enabled; route registration, database and state isolation controls pass. No mocks or test suppression.

The first wrapper implementation imported Starlette request_response, which lacks FastAPI's required request exit stacks. The combined check exposed that error; the wrapper import now uses fastapi.routing, matching APIRoute's own binding. Failed receipts are retained rather than suppressed. Six cache tests pass, including original public route-surface and database/state isolation cases. Full combined cache/read-model/lifecycle/API regression passes142 tests; final Pyright reports0 errors and Ruff passes. All earlier failure receipts remain retained.

Source digests and receipts are in builder-v12-binding.json. Independent validator owns product-real API/RunBoard, paired typed producer and current-work interaction proofs plus separate cache probes. Root owns criteria/ledger/final gates and fresh Astra review. Production data, paid transport and Git commits remain untouched.
