# Final gate correction pass: G4 and G5

The read-only diagnostic previously treated any `is_graph_backed: false` response as complete, including a completed historical execution. Its actual subprocess counterexample returned exit0 with no unavailable evidence. A response omitting that field also produced a successful draft diagnostic. Red proof: `/private/tmp/graph-only-diagnostic-red.log` (2 failed, 2 passed).

The diagnostic now requires the explicit graph-backed field. Only an uninitialized graph draft (`status: draft`, `is_graph_backed: false`) can finish from the run response alone. Every other run fetches graph evidence and reports unavailable evidence with exit1 when the graph cannot be read. An initialized draft also requires graph evidence. These cases use a real localhost HTTP server and the actual diagnostic subprocess.

Two gate fixtures now follow current contracts. The executable SQLAlchemy unauthorized-write case uses the retained `last_error` column; static rejection cases for the removed `current_step_index` column remain. The maintenance discard fixture keeps valid draft creation metadata and uses canonical graph events as its active-state evidence, allowing supported-format startup to exercise unavailable-graph discard.

Focused validation: **482 passed**, including diagnostic unit/subprocess tests, the complete transition-ownership boundary suite, and maintenance discard (`/private/tmp/graph-only-diagnostic-correction-green.log`). Ruff check and format passed for all five affected files; whole-source Pyright reported **0 errors, 0 warnings**. The existing SQLAlchemy `Query.get` deprecation warning comes from a deliberate executable boundary probe. Independent product validation is owned by the final Validator; the whole required gate remains the root agent's acceptance responsibility.

No main-checkout state, live persistence, Git state, or paid model transport was changed in this pass.
