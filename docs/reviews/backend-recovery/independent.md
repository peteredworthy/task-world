# Independent backend checks, December 11, 2026

These are development observations for [L1, L2, D2 and the release gate](../../plans/backend-recovery/acceptance.md). The checks used a temporary workspace, disposable commits and a local authenticated server. They did not open operator state or use a paid model. The release report must cover the final source digest separately.

## Named launch and cold read

I used `uv run python -` with the existing [server harness](../../../tests/integration/embedded_orchestrator.py), [CLI client](../../../tests/e2e/test_codex_server_program.py) and [inventory bindings](../../../scripts/backend_recovery/inventories.py). I installed committed copies of `compare-inventories-local` and `feature-delivery` in the same routine repository. The fixture's starting commit was `cccc12cb18171b4d69399e6b8c7dde822991d4df`.

The coding qualification endpoint returned HTTP 201 for the starting commit. Posting a different model with that grant to `/api/runs` returned 422. Restoring the original model with the same grant returned 201. A second use returned 409. Draft `904262f4-4d3a-4bfb-9d1b-5e65231d8f56` recorded a coder profile for builder and reviewer and an architect profile for planner. I left the draft unstarted. This proves launch binding. The coding endpoint checks the compiled program and settings. It does not run the legacy reliable-plan scenario suite.

For the command-only run I committed six lines in `before.txt` in order, `01`, `02`, `✓`, `00`, `01`, `carrot`. The two lines in `after.txt` were `carrot` and `01`. I replaced the working copy of `before.txt` with one unrelated line after creating the run. The CLI calls were equivalent to the following in the temporary environment.

```sh
uv run orchestrator --json runs create compare-inventories-local --repo fixture --branch main --agent codex_server --url "$URL"
uv run orchestrator --json runs start "$ID" --url "$URL"
```

Run `bff35b5e-ab7d-4170-b631-036cbe90d452` used the inventory definition from commit `5cb9cec76c3f4b2ad101157489a5a45452c657a7`. The operator checkout retained its uncommitted edit and original HEAD. Four event pages contained 72 events, four zero-exit command observations and zero runner baselines. The inventory observation read all six original lines. The terminal report consumed the difference record from execution `exec-05ef47629b3a4c93b9461466e811a2e0`, bound at position 58. The public result was identical after shutting the server down and starting a new app in the same interpreter.

```json
{"missing":["00","02","✓"],"summary":"Missing 00, 02, ✓."}
```

The result had zero outstanding duties. [Separate restart evidence](recovery.md) covers process death.

## Release evidence counterexamples

I independently inspected scripted run `6eae5c69-46c6-4e5e-8ae4-2f9f3b31bda8`, private attempt 7, SHA-256 `37d605adfde5a27a83817af47b1b586f3559553cea5fd5d4c932e48157616482`. Its 11 acknowledged turns were one inventory, three plans, three worker runs, three reviews and one audit. All 14 leases were released. The accepted candidate, branch receipt and independent grader recorded tree `e8b8fa7110d47f7aa081180e5fa4fb1138266690`. The stored grade showed 56 protected and seven app tests passing. The restart probes used PIDs 20852 and 20891. I inspected this receipt without re-executing its agents.

With `begin_report`, `record_result` and `verify_result` in fresh temporary directories I tested deliberately inconsistent copies. For structure checks only, I supplied the current test identity on temporary copies so the stale-source guard would not hide a second failure. These copies were discarded. The actual earlier receipt remained unchanged and the operator `record` command refused it with exit 1 and `stale feature trial`.

| Receipt defect | Earlier behavior | After the correction |
|---|---|---|
| E1 reported a failed audit, an outstanding duty and no accepted work | Accepted | Refused |
| E1 cited a later check in the initial decision | Accepted | Refused |
| E1 retained the restart PIDs but replaced the observations with an omission marker | Accepted | Refused |
| E3 copied the same loopback trial three times and changed run IDs, mode labels and settings digest | Accepted | Refused |
| L5 supplied one matching pair of placeholder strings | Accepted | Refused |
| E4 supplied two passing status strings without run captures | Accepted | Refused |
| General runner cited nonexistent D1 and D2 artifacts | Accepted | Refused |

At the end of these checks the [report reader](../../../scripts/backend_recovery/report.py) had digest `0a4b04e70cd27f278f0164fda3945840276b83ead6f9c4427f51743f3b6ef851`. The uncorrupted temporary structure passed the E1 and E2 consistency checks. These are negative controls and shape checks. They do not certify a new run, authenticate model provenance or show unattended real delivery.

```sh
uv run pytest -q -n 0 tests/unit/test_backend_recovery_report.py tests/unit/test_backend_recovery_observe.py --tb=short
uv run ruff check scripts/backend_recovery/report.py tests/unit/test_backend_recovery_report.py
uv run pyright scripts/backend_recovery/report.py tests/unit/test_backend_recovery_report.py
```

One concurrent edit changed the source digest during an intermediate test and triggered the stale-report guard. The unchanged rerun passed all 15 tests in 5.08 seconds. Ruff and Pyright passed. Inspect original provider receipts and the complete ordered attempt history before drawing any real-model conclusion.
