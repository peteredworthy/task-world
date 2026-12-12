# Backend recovery data flow

## Running the examples

Use a repository with committed UTF-8 files `before.txt` and `after.txt` in its root. Each nonempty line is an inventory entry. These examples report the sorted unique names that disappeared.

Generate the four approved commands on the server host. Merge the resulting `program_commands` mapping into the server’s global configuration and restart the server with that configuration. The paths bind to the current interpreter and this checkout. The script belongs outside the target repository. The server operator approves the script, its fixed arguments and the files it reads. The disposable checkout isolates snapshot changes. The commands run with the host user's privileges, so this setup requires trusted commands.

```sh
uv run python scripts/backend_recovery/inventories.py bindings
```

After committing the [mixed](../../../routines/compare-inventories/routine.yaml) and [local](../../../routines/compare-inventories-local/routine.yaml) definitions in the configured routines directory, send a create request. Use the registered repository name and an operator-selected runner. The mixed version uses the configured builder and verifier agents. The local version below needs no model.

```sh
curl -fsS "$SERVER/api/runs" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"routine_id":"compare-inventories-local","repo_name":"project","branch":"main","agent_runner_type":"codex_server"}'
```

Set `RUN` to the returned `id`. Creation returns 201 and start acceptance returns 202. Wait for the run’s applied status before reading the result.

```sh
curl -fsS -X POST "$SERVER/api/runs/$RUN/start" -H "Authorization: Bearer $TOKEN"
curl -fsS "$SERVER/api/runs/$RUN" -H "Authorization: Bearer $TOKEN"
curl -fsS "$SERVER/api/runs/$RUN/graph/result" -H "Authorization: Bearer $TOKEN"
```

The graph binds the source records, the declared schema, the ordered command arguments and the snapshot before execution. The command receives one JSON object keyed by port name on stdin. Unconnected readers receive `{}`. Only one complete object on stdout may be accepted. Stderr is separate. A conditional pass-through carries an explicit receipt without an exit code or stdout artifact.

## Deterministic evidence

The following run completed 15 tests in 60.87 s. Each run used a temporary repository, committed routine and SQLite database. The IDs below came from cold event reads of those temporary databases. They identify test observations only. The tests recreate all inputs on demand.

```sh
uv run pytest --run-slow -n 3 -m graph_qualification tests/integration/test_program_commands.py tests/integration/test_backend_program.py tests/integration/test_inventory_programs.py -q --tb=short
```

### D1 and D2

[Loopback tests](../../../tests/integration/test_inventory_programs.py) used the production routes, consumer, graph driver, process supervision and finalization. For D1, scripted agent responses ran inside the joined harness behind an HTTP listener. The worktree owner serializes dispatch. Reversing declaration order and tie-breaking reader IDs exercised the opposite completion order with the same named input ports. For D2 a disposable authenticated server ran unmodified dispatch without a model and returned the same two results after a second app startup.

| Run | Applied work | Result |
| --- | --- | --- |
| `340e5c68-b852-4f3e-b594-8529a2606747` | D1 before, after, difference, report | `{"missing":["paper"],"summary":"Missing paper."}` |
| `841445c6-bbcd-4343-af1c-eeece2167d93` | D1 after, before, difference, report | Same result, both exact reader IDs cited |
| `831334cf-bde7-49b7-9605-825b42d0df96` | D2 empty difference, 3 commands, 0 agent starts | `{"missing":[],"summary":"No entries missing."}` |
| `456b42c2-a4c4-49a9-939a-bc605c9ed10a` | D2 nonempty difference, 4 commands, 0 agent starts | `{"missing":["paper"],"summary":"Missing paper."}` |

The join waited for both accepted reader records. The two D1 executions each used three scripted starts, each produced four typed facts, and each retained the starting commit. In the first D1 run the difference execution `exec-dd4276df829e43e785aaf26f1c92f061` cited the records from `exec-8f084d5053a84164acb89e4f0366d7c0` on `after` and `exec-3e375dceb2834ec588679e2c614398ef` on `before`. The report cited only that comparison. Neither D2 run produced a coding check, review, worktree change or new commit. Both returned definition digest `0b6a161520d8eb95a5e9c8cae093ec51138ca62cf4a438770c4c6561180adcaa`.

### D3 and D4

[Command controls](../../../tests/integration/test_program_commands.py) create and start named committed programs through the API. Run `f0ada936-7580-475e-ab57-cf6562a1a14e` returned `{"status":413,"trash":[]}` with a separate stderr reference. The downstream command asserted the exact input object. Its source and result both carried exit 0.

A separate fixed task control consumed the complete public result of `7af9819e-5e9d-4daf-8a0a-582538e8b29f`, including record `semantic-artifact-exec-965cf5d35efc4744bb301b638e0a74ad-semantic_artifact`. In run `repair-restore`, the mandatory submission gate exited 1. The driver checkpointed the responsible worker for local repair, gave the same task a fresh execution from that exact checkpoint and delivered the HTTP 413 reason. The gate then exited 0, the downstream check passed, and the task closed with `["document"]` in trash. The observation stayed unchanged. This control tests a handoff between two runs. It exercises pre-submission repair within the same task revision.

| Refusal | Run |
| --- | --- |
| Exit 7 with valid-looking stdout | `96f83231-a7dd-446e-a024-00cd3ca6d8df` |
| Approved executable unavailable after start | `e79c74f2-7dca-4f87-8987-dafccf496be3` |
| One-second timeout | `2291883a-d2e5-4d1c-abf3-ef1fb7aa069d` |
| Invalid JSON | `7474357b-8a6d-46a2-baaa-bd73c5269430` |
| Duplicate JSON property | `37a3aa84-4bbc-459f-bc83-97bddef9faf7` |
| 1 MB written against a 256-byte limit | `85813c91-6144-460f-9fcd-bdc71a6a91d3` |
| Missing mandatory field | `8ba80526-01f3-4f4b-8314-e8eb9451091f` |
| Edited snapshot bytes | `0a825512-6ed8-4c5c-b753-bd55bc201f30` |

All eight cases produced a diagnostic, zero accepted observations and HTTP 409 on result readback. Unsupported path and command override requests returned HTTP 422 before run creation. Changed source identity prevented invocation. Cancellation settled a real child process and removed its checkout. Duplicate delivery on `70d8682e-43cc-421f-8f4d-3737304bb127` returned the prior acknowledgement. A different answer conflicted. The invocation counter, accepted callback and typed record counts all stayed at one. Removing the stdout reference from replayed evidence caused the result query to refuse the record.

The [same-run 413 control](growth.md#d3-and-g6--one-graph-through-a-failed-observation-and-local-repair) now follows an accepted failure through planning, a failed required check, an in-place revision and new whole-product proof in one graph.
