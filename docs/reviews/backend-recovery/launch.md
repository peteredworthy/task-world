# Launch and receiver evidence

These focused observations use committed copies of the shipped routines in disposable repositories. Only the read-only receiver test changes a declaration. The release report binds the repeat runs to the final revision.

## L1 · CLI and HTTP

Two independently qualified `feature-delivery` launches used a committed specification requesting `answer.txt` with one line equal to 42. The CLI used `runs create --qualify --config-json` followed by `runs start`. The other caller used `POST /api/runs/reliable-plan-qualification`, `POST /api/runs` and `POST /api/runs/{id}/start`. The responses were 201, 201 and 202. Both histories traversed active and completed. Ten actual local Codex Server turns used a scripted loopback model.

| Input or observation | Value |
|---|---|
| CLI run | `e73df5d8-314e-42a0-8031-936430128fe6` |
| HTTP run | `29577be4-550c-4bab-904a-879f2e9886cc` |
| Routine Git commit | `725ed705a3d94b530b79d93b1ccec06f3e77dd3c` |
| Compiled definition SHA-256 | `df8a0b3c41668c919bc4f301ace9e6469c479a059616d00889772505018af4a6` |
| Generated operations | Nine nodes and 15 edges, including inventory, decision, worker, acceptance check, independent verifier and final audit |

The comparison covers the embedded declaration, selected runner and settings, typed configuration, node and edge payloads, and result definition. Each launch owns a different grant, run ID and patch receipt. The comparison removes the grant and run ID and resolves each patch receipt to the proposing node. It retains all instructions, ports and rights.

The read-only launches `ffada2bd-634d-4dab-9a44-d2e12aecbdad` and `ac6f82cb-4718-466c-9d6c-a70aad2036e9` likewise emitted identical operations and returned a count of two. The CLI flag parser preserved label `001` as text and sent the timeout as integer 180.

## L2 · Launch rejection and permissions

The public service refused missing mandatory checks, an unsupported contract version, a legacy grant issued through the qualification endpoint, an incapable runner configuration, an altered approved check and a moved repository branch. The string timeout produced HTTP 422 at `body.config.acceptance_command_timeout_seconds`. Two successive attempts with each wrong or stale reference returned 422. The rejected launches created no runs. The valid request created `80d02411-8070-4828-b49a-0cafb1b40e65` and consumed its grant once. Reuse returned 409.

Removing execute permission after creation exposed an incorrect 202 start acknowledgement. The API now calls the same executable check at qualification, creation and start. Repeating the probe returned 422 and kept the run in draft. The probe removed permission only on its own disposable executable.

## L3 · Receiver amendment and process death

A required `quality` enum added only to the inventory contract reached both the actual prompt and native submit schema. Three separate producer turns supplied an old answer, an unknown enum and an extra field. All were rejected. Only corrected values reached the consumer. The count and source receipts survived application replacement.

The process test interrupted the same revised receiver after it had read the bound inventory. Its delayed, well-formed answer reported 99. Before the fix the new execution accepted it and `GET /api/runs/{id}/graph/result` reported 99. General submission now checks the transport execution identity before reading or charging the current attempt. The repeat run `2d94688a-9316-4503-a316-1d3d491e2c9a` used three distinct serving processes.

| Server PID | Observation |
|---|---|
| 11044 | Execution `exec-ceecbfa613a14ad0bf3f8b79fa166378` had the input and prepared its answer. The server was killed before staging. |
| 11915 | Replacement `exec-e3a8aa3e89ab4ba299b6c43436d7645f` rejected the delayed answer for an execution mismatch. Its answer of two was staged and witnessed. The server was killed before finalization. |
| 12679 | The API returned two, with the original inventory record bound at position 32, zero outstanding duties, no active leases, scheduler work or pending actions. No third consumer turn started. |

After each stop an independent full event fold matched checkpoint plus tail, including owner and pending clarification state. The final fold reproduced the exact public result. The local Codex test proves transport. The kill test uses a scripted runner to control the exact interruption.

## Reproduction

```sh
uv run pytest --run-e2e -n 0 --timeout=300 -q -rP --tb=short tests/e2e/test_codex_server_program.py
uv run pytest -n 0 -q -rP --tb=short tests/integration/test_program_launch.py tests/integration/test_graph_commit_process_restart.py::test_changed_receiver_rejects_delayed_delivery_and_recovers_staged_answer
```

These commands need no external model calls. The installed local Codex CLI is required for the first command.

## Release capture

The installed Codex CLI 0.172.0 passed all 16 local transport tests on source `efb1db56`. The CLI launch `ce04db1e-a883-4f76-8726-2bc8bfeda6ee` and direct HTTP launch `86131dbf-6a18-478a-a1a9-3e9fac32feea` used routine commit `0291f445e60207410b31a768f45182de4eb334db`. Their nine nodes and 15 edges matched. The definition digest was `3ef86c83da6967f89fb37ebdb47d6166d12c71fb7162134dc563c2ec78c2cc3d`. The three read-only runs returned a count of two and zero outstanding duties, including after the receiver change.
