# Cached analysis and reproduction

Run commands from `/Users/peter/code/task-world`. Python commands use the project's `uv` environment. `UV_CACHE_DIR=/private/tmp/task-world-uv-cache` avoids the desktop sandbox's blocked default cache. Nothing here requires a live database or model credentials.

Large indexes are stored as compact JSON compressed with gzip. Read with `json.loads(gzip.decompress(path.read_bytes()))`; no extraction is needed. The builders may regenerate uncompressed JSON; the final validation tool compacts them again. Indexers are bounded recovery tools, not general static analyzers.

| Artifact | Contents and limitations |
| --- | --- |
| `structural-index.json.gz` | Python module definitions/ranges, inheritance, imports, lexical calls, constructor candidates, attribute writes, comparisons, route/CLI decorators, SQL/patch candidates. Inherited bounded AST extractor; no complete type resolution. |
| `structure-summary.json.gz` | Module import graph, SCCs, bounded potential reachability, package counts, routes, test syntactic indicators and direct parameter uses. Import reachability is an upper bound. |
| `extra-ast-facts.json.gz` | Type-only/local import contexts, state literal sets, broad handlers, exact selected object-parameter uses, test assertion indicators. |
| `extended-facts.json.gz` | Annotated schema/ID fields, annotated parameters, direct field access and full-object forwarding, DI registrations and configuration conditionals. Nested lexical bodies are included; aliases and transitive field requirements are unresolved. |
| `symbol-edges.json.gz` | Lexically resolved call/constructor candidates and unresolved counts; imports are pooled by module. Instance dispatch, closures and reflection require manual inspection. |
| `test-symbol-links.json.gz` | Test-to-production lexical call candidates. These are not measured runtime coverage. |
| `ui-structural-index.json.gz` | TypeScript compiler syntax index: imports, symbols, calls, status literals and test declarations in `ui/src`. |
| `source-manifest.json` | SHA-256 and size for each indexed Python source. UI hashes are in the UI index. Final validation rechecks both. |
| `change-since-prior.json`, `lineage.json` | Source differences versus the September 29 manifest; raw loose-commit metadata for the current integration. Earlier file-level history is attributed to its existing saved artifact. |
| `entrypoints.json` | Actual FastAPI routes/dependencies, WebSocket/MCP mount, Click command/group registration and error handlers. App created without lifespan, with temporary artifact root and no live DB. |
| `identity-evidence.json`, `lifecycle-evidence.json`, `contracts-evidence.json` | Bounded subagent evidence, subsequently checked and corrected against current source. The parent report is the integrated interpretation. |
| `readback-independent-review.json`, `final-review.json` | Independent bounded reviews of the readback discrepancy and final source claims. |
| `readback-probe.json`, `agent-binding-probe.json` | Fresh executable diagnostics with proof limits. They demonstrate current discrepancies, not acceptance criteria for retaining them. |
| `findings.json`, `report-validation.json` | Structured finding records extracted from the report; required-field, source/link and evidence checks. |

Refresh the syntax indexes:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline python docs/reviews/architecture-recovery-2026-10-01/analysis/build_index.py . docs/reviews/architecture-recovery-2026-10-01/analysis/structural-index.json
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline python docs/reviews/architecture-recovery-2026-10-01/analysis/analyze_structure.py
node docs/reviews/architecture-recovery-2026-10-01/analysis/index-ui.cjs
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline python docs/reviews/architecture-recovery-2026-10-01/analysis/enrich_index.py
```

The TypeScript extractor uses this checkout's installed TypeScript package. Do not treat source-manifest refresh as independent validation of an old report; interpret any drift and update the findings first.

Run the fresh probes:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline python docs/reviews/architecture-recovery-2026-10-01/analysis/probe_entrypoints.py
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline python docs/reviews/architecture-recovery-2026-10-01/analysis/probe_agent_binding.py
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline python docs/reviews/architecture-recovery-2026-10-01/analysis/probe_readback.py
```

`probe_readback.py` reuses the real disposable-repository and scripted-runner fixture helpers in `test_graph_default_carrier.py`. Actual graph command, dispatch, completion, finalization and API code remains in the path. `probe_agent_binding.py` uses actual Agent POST/PUT, public compilation/prompt lookup and durable controller seeding. Neither invokes a model. Both use disposable data. Their assertions check that the diagnostic ran as described; they must not be copied into a remediation suite as assertions that the wrong behavior should persist.

Fresh test commands (run in the foreground):

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline pytest -n 0 -q tests/integration/test_architecture_recovery_identity.py tests/integration/test_graph_progress_retry_ownership.py tests/integration/test_route_cache_isolation.py tests/integration/test_graph_cross_protocol_invariants.py tests/integration/test_codex_owned_process.py tests/integration/test_graph_mcp_second_runner_smoke.py --run-slow --run-e2e --timeout=120
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline pytest -n 0 -q tests/unit/test_run_evidence_digest_presenter.py tests/integration/test_run_evidence_digest_api.py --run-slow --run-e2e --timeout=120
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline pytest -n 0 -q tests/integration/test_graph_decision_runtime.py::test_cli_subprocess_reaches_configured_mcp_scope_and_joins_owned_process --run-slow --run-e2e --timeout=120
```

The last case needs permission to bind an ephemeral localhost port. The retained first-attempt log contains 19 passes plus its sandbox `PermissionError`; `network-test.log` records the successful permitted rerun. That permission error is environmental evidence, not an application defect. Two analysis-tool mistakes (import-resolution recursion and an initially incorrect batcher method name) were corrected before successful probes; neither is reported as a product failure.

Validate links, schemas, source binding and compact indexes:

```sh
UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run --offline python docs/reviews/architecture-recovery-2026-10-01/analysis/validate_report.py
```

This task did not run `make test`, install dependencies, mutate the live server/database, or change production code. It did not establish model reliability, browser rendering, universal transport parity, or an exhaustive call graph.
