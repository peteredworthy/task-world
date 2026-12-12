# Run a named backend program

Read the [December 12 results](review-repair.md) before choosing a program. Feature delivery is opt-in. All recorded Codex runs here use a local app-server and scripted responses. Starting a run with a hosted model can spend money.

## Choose a program

| Committed YAML | Inputs and effect |
|---|---|
| [read-inventory](../../../routines/read-inventory/routine.yaml) | Two read-only roles exchange a typed inventory and produce a count. |
| [compare-inventories](../../../routines/compare-inventories/routine.yaml) | Two readers, an approved difference command and a reporting agent operate on committed text files. |
| [compare-inventories-local](../../../routines/compare-inventories-local/routine.yaml) | A command-only comparison reports the missing entries. The empty branch spends three command invocations, the other four. |
| [feature-delivery-fixed](../../../routines/feature-delivery-fixed/routine.yaml) | Two explicitly ordered changes with `base-check` and `acceptance` bindings. No planning call. |
| [feature-delivery](../../../routines/feature-delivery/routine.yaml) | Inventory, bounded planning, checks, independent reviews and whole-feature audit. Takes a committed specification. |

Use an ordinary single-server deployment. Install the chosen YAML as a clean Git commit in a configured routines directory. Set up a separate target in the server's repositories directory. Commit the input files and choose its source branch. Changes confined to the operator's working copy are invisible to the run. The tests install exact YAML bytes into disposable Git repositories. Nothing in the recovery commands publishes a routine or modifies a live run.

Approve commands in the server's global configuration, normally `~/.orchestrator/config.yaml`. An approved executable must be available at an absolute path on the server. The arguments are fixed. Use a project-specific public test command with its dependencies available to the disposable checkout. For example, this illustrative binding expects a Python project with a public unittest suite under `tests`. Replace the interpreter path with the approved absolute path.

```yaml
program_commands:
  acceptance:
    version: 1
    argv: ["/absolute/path/to/python", "-B", "-m", "unittest", "discover", "-s", "tests"]
    timeout_seconds: 180
```

Commands execute with the host account's privileges. Review the command and the code it invokes. Keep the protected grader, its results and secrets outside the target and the public command. The [inventory example](data-flow.md) includes a command to generate the four bindings used by the non-coding demonstration.

## Launch through the server

Set `ORCHESTRATOR_URL` to the server origin and supply its `ORCHESTRATOR_API_TOKEN` through the environment when authentication is enabled. The following example uses an operator-selected Codex Server model. Set `REPO` to the registered repository name and `AGENT_CONFIG` to a JSON object containing that model and any required runner settings. Inspect the configured runner profile defaults because they can override the runner model for individual roles.

```sh
uv run orchestrator --json runs create feature-delivery \
  --repo "$REPO" --branch main --agent codex_server \
  --agent-config-json "$AGENT_CONFIG" --qualify \
  --config-json '{"feature_spec_path":"SPEC.md","acceptance_command_timeout_seconds":180}'
```

Use the returned `id` as `RUN`. To start that draft and inspect its progress, run the following commands.

```sh
uv run orchestrator --json runs start "$RUN"
BASE="$ORCHESTRATOR_URL/api/runs/$RUN"
curl -fsS -H "Authorization: Bearer $ORCHESTRATOR_API_TOKEN" "$BASE"
curl -fsS -H "Authorization: Bearer $ORCHESTRATOR_API_TOKEN" "$BASE/evidence-digest"
curl -fsS -H "Authorization: Bearer $ORCHESTRATOR_API_TOKEN" "$BASE/pending-actions"
```

The CLI sends `POST /api/runs/reliable-plan-qualification` with `interaction_contract` equal to `coding-v1` and the exact proposed `launch` object. It sends that launch to `POST /api/runs` with the returned `reference` in `reliable_plan_qualification_reference`. Both return 201. The grant binds the committed source and routine, approved commands, model assignments, settings and merge strategy. It is consumed once when the run is created. Numeric config values must remain JSON numbers. A rejected request leaves a valid reference unspent. Reuse after creation returns 409. A draft with changed permissions requires investigation before start. The coding preflight checks the proposed launch. Older reliable-plan scenarios and sealed evaluations have independent authority.

`POST /api/runs/{id}/start` returns 202 when queued. Follow the run until the requested lifecycle change applies. A successful coding delivery has all of the following.

* The run is `completed`. The result has `content.verdict` equal to `passed` and `outstanding_count` equal to zero.
* The branch receipt identifies the run branch, final commit and accepted tree. Inspect those exact files. A separate merge decision remains with the operator.
* Scheduler queues, live leases, pending lifecycle actions and workspace cleanup obligations are empty. Treat missing or truncated evidence as unresolved.

```sh
for resource in graph/result branch-status graph/runtime-health graph/scheduler
do
  curl -fsS -H "Authorization: Bearer $ORCHESTRATOR_API_TOKEN" "$BASE/$resource"
done
```

A read-only run can return data without a new commit. An unavailable result returns 409. For a specific turn, take the execution ID from the start lease in the paginated graph events. Fetch `graph/executions/{execution_id}/trace` with optional `unit_id` and `revision`. The [trace guide](trace.md) explains the packet, delivered bytes, acknowledgements, citations and diagnostic omissions. A turn acknowledgement does not establish that a model understood the material.

## Diagnose an unfinished feature

Use the updated routine for new runs. Existing runs keep their frozen definitions. A command bound to `acceptance` runs on **every contribution**. Choose a command that can pass on a valid partial change. Use a separate integration command or the final audit for whole-feature behavior.

* **Task rejected.** Follow the candidate and its failed grade or command. A revision should stay in the same unit.
* **Feature rejected.** Read the failed audit trace. It includes the finding and coverage. A direct corrective decision appears as `replanning_opened` with the patch position. Check the next proposal for the same record ID and reason. If a concurrent integration failure caused the repair, follow that record instead.
* **No more planning decisions.** Inspect `last_error` and `graph/result`. Fixed work and exhausted planning stop without a commit. Resume does not authorize extra work. Preserve the evidence and choose a revised routine for a new run.

Use [blind delivery](../../plans/backend-recovery/acceptance.md#blind-delivery-trial) for an independent trial. Keep the scripted solution and its acceptance command outside that experiment.

## Recover an interruption

1. Start a single replacement server against the same project after the old server exits. Allow recovery to reconcile pending callbacks, checks, workspaces and commits. A witnessed answer can finalize without another model call. A deterministic observation without an accepted result may run again after settlement.
2. Check `status`, `last_error`, `pause_reason`, pending actions and runtime health. If a process or checkout owner is uncertain, preserve the checkout and its original marker. Do not fabricate proof, force a retry, clean up the worktree or launch a second server. Resolve the physical owner before resuming. The [restart tests](recovery.md) include wrong-branch and wrong-tree refusals.
3. For a clarification, answer the exact pending request and question through `POST /api/runs/{id}/tasks/{task_id}/clarifications/{request_id}/respond`. A duplicate answer cannot create a second repair. For an ordinary settled pause, use the public resume action. A cancelled run stays terminal.
4. For exhausted work, take the unit ID and `details.revision` from pending actions. Review the candidate and failures. If extending is appropriate, send the observed revision with the decision. A stale answer returns 409. Read the pending action again before any subsequent decision.

```sh
curl -fsS -X POST -H "Authorization: Bearer $ORCHESTRATOR_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"action\":\"extend\",\"budget_extension\":1,\"expected_revision\":$REVISION}" \
  "$BASE/graph/units/$UNIT/resolution"
```

The [lifecycle tests](lifecycle.md) cover racing answers, stopped owners and retained drafts. Operator intervention invalidates an unattended trial.

## Rollback and qualification

To stop new launches, withdraw the opt-in YAML from the configured discovery source in a new routine revision. Leave the server able to read frozen programs, its database, journal, worktrees, command configuration and private artifacts intact. Let existing work settle using its original receipts. Continue using the previous launch path for new work. Changing the default requires three consecutive authorized real deliveries with matching settings and no rescue.

To reproduce this evaluation without using a paid model, follow the [capture procedure](release/observations.md). The [grader](release/README.md) exports the exact commit into independent roots. The scripted trial command is `uv run python -m scripts.backend_recovery.trial --output "$D/trial.json"` in a fresh evidence directory. It provisions a temporary server and target, runs the public CLI, compares the actual loopback input with the acknowledged turns, then grades and restarts the result. Its scripted solution files are exclusive to the test harness.
