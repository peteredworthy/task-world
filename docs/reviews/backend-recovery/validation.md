# Independent backend review, December 11, 2026

This review covers the [acceptance cases](../../plans/backend-recovery/acceptance.md) during implementation. It records point-in-time observations. The release report must still verify the final source revision. I used temporary repositories and SQLite, local HTTP, scripted runners and supervised commands. I used no live operator state, paid calls or UI.

## Direct observations

**L1, L2 and D2.** I used `uv run python -` with [running_graph_app](../../../tests/integration/embedded_orchestrator.py), committed copies of the shipped YAML and the [inventory bindings](../../../scripts/backend_recovery/inventories.py). The authenticated client posted to `/api/runs` with `routine_id=compare-inventories-local`, `repo_name=project`, `branch=main` and `agent_runner_type=codex_server`. The input files contained `Málaga`, a blank line, `000`, two copies of `pear` and `old` before, then `old`, `Málaga` and `new` after.

Run `beca7517-ca40-4934-af97-f74f12cc01ee` returned 201 with the installed routine SHA `3f43ac0ace5075effd5180d9459d30a533272b13`. Start returned 202. The run applied three lifecycle events and completed with no runner starts or change to HEAD. The result was `{"missing":["000","pear"],"summary":"Missing 000, pear."}`. The report cited the bound difference record from execution `exec-5f5d363a981140abb43747ef0f6c051b`. The API returned zero outstanding duties and a second app startup returned the identical result with status 200. This was a new app in the same interpreter.

**T0 and L2 counterexamples.** Before correction a fresh release report accepted the older fourth trial as E1, as E2 labeled real, and a list containing only `NOT RUN` as L1 and reliability. The API also issued a grant for an unknown model, accepted a changed merge strategy and saved a read-only draft with a misspelled field or a nonexistent branch. I repeated the same probes after the corrections on source digest `a780de6052ad6585c85b0484529353f7020036249c561fb06a1a909c8fa70409`.

| Probe | Result on repeat |
|---|---|
| Temporary report via `begin_report`, `record_result` and `verify_result` | E1 refused stale trial. E2 required a real attempt. Both placeholder checks failed. |
| `POST /api/runs/reliable-plan-qualification` for `feature-delivery` | Unknown model returned 422. An available model returned 201. No model was started. |
| String timeout on both programs, unknown config, mismatched model, missing specification, unsupported CLI configuration | Six 422 responses and zero drafts. The string timeout identified `body.config.acceptance_command_timeout_seconds`. |
| Reuse the grant with changed merge strategy, then twice with matching defaults | 422, 201, 409. Only the matching first use saved a draft. |
| `read-inventory` with an unknown request key, nonexistent branch, then numeric 180 and string label `000` | 422, 422, 201. Both saved drafts together accounted for the entire run list. |

The supporting command `uv run pytest -q -n 0 tests/unit/test_backend_recovery_report.py --tb=short` passed all nine tests. The wider repository and transport suites are separate release checks.

**C2.** For a separate scripted run through the [joined driver](../../../tests/integration/test_graph_sequential_product_path.py), I committed [feature-delivery-fixed](../../../routines/feature-delivery-fixed/routine.yaml) with the global YAML check list changed to `[base-check, acceptance]`. Both commands asserted the file's prefix, permitting draft content. Independent review graded the full value. A passed immediately. B wrote `dependent-draft-1`, `dependent-draft-2`, then `dependent-ok`, requiring the prior `B-FAIL` finding at each retry. Grant, create and start returned 201, 201 and 202. The only scripted collaborators were the agents.

Run `13b1f3a6-6c99-4028-b209-2cf7e442cdf1` used routine SHA `95114c403156b94ed0470da5946a4ee3f03f18cb`. The actual audit input contained the following chain. Snapshot prefixes are shortened for display.

| Candidate | Base | Output | Revision opening |
|---|---|---|---|
| A1 | routine snapshot | `ff4ce755e` | Initial |
| B1 | `ff4ce755e` | `bde5ab1d8` | Initial |
| B2 | `bde5ab1d8` | `6e78e9024` | 210 |
| B3 | `6e78e9024` | `a268ac206` | 295 |

The audit cited the goal, both reviews and `check1_1`, `check2_1`, `check2_2`. All 16 granted leases were released, both units closed, and no patch or planning call occurred. The result returned 200 with zero outstanding duties. A replay from the events returned the same verdict and coverage. Git showed `base-ok` and `dependent-ok` in commit `30c106cda955c3df87ccf5fee37a2c8c3da9a2c4`, tree `2b3cbff02fd271529be95a9a602e6cf80da66145`.

**E1 and E2.** I inspected `tmp/backend-recovery/attempt-4.json`, scripted run `d4b62942-df2d-48d4-89e7-ba4f7e34689f`. Its three work decisions add history, quota and organization. Each later decision cites new check and review IDs. Its finalization, accepted candidate and independent grade agree on tree `e8b8fa7110d47f7aa081180e5fa4fb1138266690`. The trial predates the new inventory reader. Its original temporary branch was unavailable.

I separately seeded the [frozen baseline](../../../scripts/backend_recovery/workspace.py) and copied the two [scripted stage-three files](../../../tests/fixtures/backend_recovery/solution/3) using the trial's newline handling. Baseline tree `05907d9c9a1a7f7094a08e228bb4d55ffc5277bb` reproduced the trial inputs. The new commit `55720d1afc252d7a0f79e5d10ba8c2e72b971b5e` reproduced the exact trial output tree. Independent `grade_commit` passed 56 protected tests, seven app tests and the restart checks in processes 48923 and 48924. A third server returned 105 newest-first UTC events. A case-insensitive name and content query constrained by path prefix, file type, exact size and two tags returned just `nested/list`. After two collisions, trash restore returned `nested/list (restored 2)` with tags Q and R and latest version 104. The replacement had empty history.

## Coverage limits and next proof

| Cases | Evidence and outstanding work at review time |
|---|---|
| T0, E4 | [Release controls](release/README.md) and reproduced report refusals support the harness. An arbitrary equal expected/observed pair cannot establish an entire case. Require the exact checks for each case and a complete current report, including the release commands and operator instructions. |
| L1–L3 | The [Codex loopback test](../../../tests/e2e/test_codex_server_program.py) compares CLI and HTTP on a changed receiver. Repeat on the final coding preset. Prove the exact model assignments, actual qualification scenarios, interruptions before acknowledgement and refusal of late callbacks on changed bindings. |
| L4, L5 | [Prompt controls](audit/README.md) and [transport observations](trace.md) cover feedback. Prove the no-start refusal on both oversized paths and exercise escalation with extra history, unchanged reply, denied edits and changed wording. |
| D1–D4 | [Data-flow observations](data-flow.md) cover both orders, both branches, failure and process cases. D3 transfers a result between runs. A single graph using the observation to fail a mandatory check and reopen its owning revision still needs proof. |
| C1–C5 | The [fixed preset](../../../tests/integration/test_coding_program.py), direct B3 run and [audit controls](audit/README.md) cover several paths. The earlier receipts exercise decision-v1. Repeat the damaged-evidence, reversed findings, exhausted judgment and large-file cases on the named preset, including exact read evidence and refusal before a start. |
| C6 | The B3 run exercised distinct arguments. Still compare a one-argument change through compilation, execution, review and replay, reject the old receipt and verify generated versus separately authored grades. |
| G1, G2 | [Inventory and CSV coverage](../../../tests/integration/test_delivery_growth.py) was being added. Compare fixed and proposed instances including dependencies, effect rights, contracts and final duties. |
| G3–G6 | Scope, predecessor and repeated-work validation exist. The observed expansion selected either another planner or an audit. Prove atomic rejection and restart, both orders of late growth versus closure, bounded initial and amendment repair, and focused integration repair followed by fresh whole-product proof. |
| R1–R5 | Separate process validation is required. A second app in one interpreter and event replay alone do not prove process death, ownership settlement, racing resolutions or automatic recovery. |
| R6, R7 | The [driver test](../../../tests/integration/test_graph_run_driver.py) checks a ready command at the agent ceiling. [Trace evidence](trace.md) includes cold readback without step summaries. Preserve sealed evaluation and deadline controls in the final checks. |
| E1–E3 | The independently graded scripted tree supports the fixture. Rerun the named launch on the final revision. Three consecutive separately authorized real trials with matching settings are still required before switching the default. |

No whole-release pass or model reliability claim follows from these observations.
