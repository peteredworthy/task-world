# Where did the failed criterion go?

[Architecture](architecture.md) · [Report](index.html#plan) · [Historical evidence](evidence.md) · Source revision `faa10c1b3`

**The revised builder and fresh reviewer now receive the same failed criterion.** The [recovery ledger](requirements-ledger.md) links the independent runs, recorded receipts and verification results. Sections 1–3 preserve the original diagnosis at `faa10c1b3`. The live trial stopped before the second builder started and remains a separate budget case.

| December 11 verification | Result |
|---|---|
| [One failed criterion](receipts/final-criterion.json) | Both roles received the A17 reason for the second acceptance item. A rubric with identical wording passed. The repaired candidate and dependent work passed review and final audit. |
| [Only the command failed](receipts/final-check.json) | All grades were A. Both roles got the failed check receipt. The same command passed on the repair. Both isolated runs committed the same accepted tree. |
| [Actual Codex transport](receipts/codex-loopback.json) | Four app-server turns matched the input digests and submit callbacks with a scripted local model. |
| [Original paused trial](receipts/retained-review.json) | Reading the retained review in isolation recovered four failed grades and zero failed checks. The API truncated some events, so a full replay of that run remains unverified. |

## Verify the repair on the current checkout

The [A17 regression](../../../tests/integration/test_graph_decision_unit_product_path.py) withholds the repair until the builder receives the exact failed acceptance item and reason. The verifier reads the bytes of each candidate independently. The test rebuilds the graph at each handoff from the stored projection events, discards the prepared prompts and compares the regenerated hashes with the actual runner inputs. It follows the accepted revision through the dependent batch and final audit.

The [Codex process test](../../../tests/e2e/test_codex_server_task_units.py#L249) also checks the four core turns at the transport boundary. Both commands use disposable repositories and scripted responses. The second needs the installed Codex CLI.

```sh
uv run pytest --run-slow -n 0 -q -m graph_qualification tests/integration/test_graph_decision_unit_product_path.py
uv run pytest --run-e2e -n 0 -q tests/e2e/test_codex_server_task_units.py::test_a17_typed_repair_reaches_both_codex_turns
```

### Read a new handoff

1. Follow the revision's report ID to its accepted judgment. The [graph assessment](../../../src/orchestrator/graph/verification_assessment.py) validates the original decision, candidate, source declarations, thresholds and mandatory receipts. A short report still lists only requirement grades. A missing typed link blocks the next start. Report-only history retains its original limits.
2. Read `GET /api/runs/{run_id}/graph/nodes/{node_id}?payload_mode=full` or the corresponding `runtime_start_acknowledged` event for the exact execution. Compare `prompt_summary.revision_feedback` across the two recipients. The judgment IDs should match. The worker and verifier have different instructions, so compare each `runner_prompt_sha256` with its own input. `decision_evidence` describes the current review separately. A fact reference points to a value elsewhere in the packet.
3. For Codex Server, match the execution ID and input digest to the `codex_turn_acknowledged` receipt in the runner result or INFO log. Its `turn_prompt_sha256` covers the UTF-8 text after the adapter adds instructions. A returned turn ID confirms acknowledgement. Check the submitted findings and resolved evidence aliases separately to see what the reviewer cited.

New decision batches grade an acceptance declaration once when the author omits review points. A separately authored review point with identical wording keeps its own identity. The test exercises both cases. Earlier records retain the declarations they offered.

## 1. A controlled failure

I changed one answer in the existing [two-batch scenario](../../../tests/integration/test_graph_sequential_product_path.py#L579). The first verifier returned a distinctive reason for one failed acceptance criterion. I then inspected the stored records and the actual execution contexts passed to both scripted recipients.

| Boundary | Observation |
|---|---|
| Offered obligations | `o1` requirement, `o2` acceptance, `o3` rubric. Minimum A for each. |
| Accepted judgment | A, **F**, A. The F says “Probe A17 found the missing core contribution.” |
| Summary report | Outcome `failed`. Its single grade is A for `dynamic_feature_acceptance`. |
| Next builder | `failing_grades: []`. A17 is absent from the entire prompt. |
| Next verifier | Acceptance item 0, minimum A, grade F and the A17 reason are present. |
| Run | Completed. The [scripted worker](../../../tests/integration/test_graph_sequential_product_path.py#L599) appends text unconditionally. It can succeed without understanding the repair. |

The two last obligations even have identical text, “The core candidate is present.” The contradictory grades deliberately isolate their identities. [Batch construction](../../../src/orchestrator/graph/batch_decision.py#L517) copies acceptance into the rubric if no review points exist. [Obligation resolution](../../../src/orchestrator/graph/verification_decision.py#L1448) offers both. For new definitions, a default rubric should point at its original declaration. Distinct requirements can legitimately share wording. Never merge historical records by matching strings.

**First loss of information.** The [decision compiler](../../../src/orchestrator/graph/verification_decision.py#L1687) correctly uses every finding and mandatory check for the verdict. It deliberately projects only requirement grades onto the report. The [task unit](../../../src/orchestrator/graph/commands/task_units.py#L174) reopens from the failed records. The [revision query](../../../src/orchestrator/graph/projection_queries.py#L1976) supplies those records.

The error is using that projection as a complete repair instruction. The [worker packet](../../../src/orchestrator/graph_runtime/prompts.py#L1824) reads the [short report](../../../src/orchestrator/graph_runtime/prompts.py#L1911). The [reviewer packet](../../../src/orchestrator/graph_runtime/prompts.py#L624) follows the [judgment link](../../../src/orchestrator/graph_runtime/prompts.py#L1930). The [existing test](../../../tests/integration/test_graph_decision_unit_product_path.py#L193) checks reviewer history. A case where every grade fails cannot isolate this loss.

**Another risk found by inspection.** The [domain rule](../../../src/orchestrator/graph/verification_decision.py#L505) accepts B on an expected requirement. The [worker filter](../../../src/orchestrator/graph_runtime/prompts.py#L92) can flag B when a different obligation reopens the task. A17 used a critical requirement. It did not exercise this second case.

### What each recipient actually got

The following are the two findings arrays decoded from the scripted execution contexts. Indentation is added for readability. They point to the same report. These are excerpts, and the live run below is a different case.

**Builder** · `exec-1ec018b52b4d4b3d8879d8f7ee070b1e` · `work_contract.revision.findings`

```json
[{
  "failing_grades": [],
  "reason": "typed verifier judgment",
  "record_id": "verification-45c6977a3ca461bb5d4f4cd4",
  "source": "verifier"
}]
```

**Reviewer** · `exec-cb7dcc17b7e14917b988a7722a2883ec` · `previous_findings`

```json
[{
  "failing_grades": [{
    "grade": "F",
    "index": 0,
    "minimum_grade": "A",
    "reason": "Probe A17 found the missing core contribution.",
    "source_field": "acceptance",
    "source_record_or_node_identity": "verifier-batch-decision-a3ae2717ea26a90-077ebde99320134d",
    "text": "The core candidate is present."
  }],
  "judgment_record_id": "verification-judgment-45c6977a3ca461bb5d4f4cd4",
  "record_id": "verification-45c6977a3ca461bb5d4f4cd4",
  "source": "verifier"
}]
```

### The regression test to keep

Make the scripted builder require the exact failed criterion and reason before attempting the repair. Assert the same failure identity in the fresh verifier’s historical section. Grade the new candidate independently. Repeat after reconstructing the projection from events. Add one expected B beside the failed criterion and ensure it never appears as a defect. Retain the report’s public shape. See [the design](architecture.md).

## 2. What the retained live evidence actually proves

Run `8826fe82` used a deliberate bad first draft. **The second builder never started.** A17 explains a defect in today’s path. It cannot explain this pause.

| Event | Independent fact |
|---|---|
| [656 · Check receipt](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=656&limit=1&payload_mode=full) | `check-exec-634386356bf84348922fb960b1d1e758` on `candidate-base-1`. Exit 0, empty stdout and stderr. The command accepts either draft or final content. |
| [666 · Prompt summary](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=666&limit=1&payload_mode=full) | Type `decision_packet`. The sections say `rubric` and `verifier_context_packet`. All four bound records are marked truncated in this summary. Exact delivered bytes remain unknown. |
| [675–678 · Answer, judgment, report and outcome](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=675&limit=4&payload_mode=full) | Judgment `verification-judgment-0542de003e78411dc3636acd` has seven findings, F A F A F F A. Finding 3 cites the candidate and file state. The reviewer reports mode 100644, UTF-8 `base-draft` with a newline where `base-ok` with a newline was required. Finding 4 accepts the command evidence. The report contains one grade. |
| [684–694 · Revision and pause](http://127.0.0.1:8000/api/runs/8826fe82-0c75-45cc-8f68-5f1deeb1f3ea/graph/events?from_position=684&limit=11&payload_mode=full) | The task reopens. At 689, all 16 starts have been consumed. No delivery to revision 2 can be inferred. |

File `docs/dynamic-graph-live-proof/base.txt` · file state `file-state-exec-1e7b290e6550432586e138a92e679598` · execution snapshot `c4038e00c65e91c965369dc7479f9323f271a444987b6cf652ce709a834fcf3a`.

The exact recorded command follows. The product criterion failed in review. There was **no failing shell test** at this point.

```sh
test -f 'docs/dynamic-graph-live-proof/base.txt' && test ! -L 'docs/dynamic-graph-live-proof/base.txt' && test ! -x 'docs/dynamic-graph-live-proof/base.txt' && { /usr/bin/printf 'base-draft\n' | /usr/bin/cmp -s - 'docs/dynamic-graph-live-proof/base.txt' || /usr/bin/printf 'base-ok\n' | /usr/bin/cmp -s - 'docs/dynamic-graph-live-proof/base.txt'; }
```

### What counts as a handoff receipt?

- **Selected.** The [verification resolver](../../../src/orchestrator/graph/verification_decision.py#L1278) proves the predecessor relationship. The [packet builder](../../../src/orchestrator/graph_runtime/prompts.py#L957) prepares the decision. [Additional sections](../../../src/orchestrator/graph_runtime/prompts.py#L1162) carry the previous review and predecessor handoffs.
- **Rendered.** [Today's summary](../../../src/orchestrator/graph_runtime/prompts.py#L1356) rebuilds the generic verifier packet even on the decision path. [Section names](../../../src/orchestrator/graph_runtime/prompts.py#L1448) and [record coverage](../../../src/orchestrator/graph_runtime/prompts.py#L1511) use rendered text. The summary is weak evidence about the actual packet.
- **Sent.** [Dispatch](../../../src/orchestrator/graph_runtime/dispatch.py#L5671) constructs an execution context. For example, the [Codex adapter](../../../src/orchestrator/runners/agents/codex/common.py#L658) can add instructions before [turn start](../../../src/orchestrator/runners/agents/codex/agent.py#L1005). Instrument the actual transport for a sent claim. A turn ID supports acknowledgement. Neither proves that a model understood a fact.
- **Cited.** The [protected question artifact](../../../src/orchestrator/graph_runtime/decision_submission.py#L887) preserves decision inputs at submission. It cannot substitute for delivery evidence. The submitted findings, stated reasons and resolved citations show what the reviewer claimed to use. Keep those alongside the exact packet, file and command receipts.

## 3. Reproduce A17

Run at the repository root on the reviewed revision. The probe uses the real creation and start routes in-process, driver, graph dispatch, temporary SQLite and Git. Only agent behavior is scripted. The harness cleans up its temporary directory. No live service or paid model is needed. The fixture's automatic dependency sync warned that its temporary repository lacked `pyproject.toml`. These checks used shell commands and the run completed.

The observation below uses private integration helpers and prompt headings from that revision. It prints evidence and makes no assertion that the defect should persist. The observed temporary run was `f433bb6a-09fe-4069-a798-3feeaa0cb26d`. The matching judgment and report suffix was `45c6977a3ca461bb5d4f4cd4`. IDs differ per run.

```sh
uv run --no-sync python - <<'PY'
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from orchestrator.graph import build_projection, output_record_payloads_view
from tests.integration.test_graph_sequential_product_path import (
    QUALIFICATION_FIXTURE, ReliablePlanEvaluationConfig, _DecisionRecordingFactory,
    _make_joined_harness, _scripted_decision_evidence, run_reliable_plan_product_path_scenarios,
)


class SingleFinding(_DecisionRecordingFactory):
    async def _answer(self, context, *, stage, batch):
        result = await super()._answer(context, stage=stage, batch=batch)
        if batch == "core" and context.node_kind == "verifier" and self.batch_verifications.get(context.node_id) == 1:
            obligations = _scripted_decision_evidence(context.prompt, verifier=True)["obligations"]
            print("OFFERED", json.dumps(obligations)[:940])
            target = next(o["alias"] for o in obligations if o.get("source_field") == "acceptance"
                          or "The core candidate is present." in str(o))
            for finding in result["decision"]["findings"]:
                if finding["obligation"] == target:
                    finding.update(grade="F", reason="Probe A17 found the missing core contribution.")
                else:
                    finding.update(grade="A", reason="This obligation passed.")
        return result


async def observe(root):
    config = ReliablePlanEvaluationConfig.model_validate(json.loads(QUALIFICATION_FIXTURE.read_text()))
    evidence = await run_reliable_plan_product_path_scenarios(config.scenario_manifest, root=root/"qualification")
    assert evidence.qualification.qualified
    factory = SingleFinding("unit_revision")
    harness = await _make_joined_harness(root, evidence, scenario="decision-unit_revision", factory_override=factory)
    try:
        rid = await harness.create_and_start(
            acceptance_command="test -f docs/graph-approach/decision-smoke-output.txt",
            hidden_oracle_command="grep -q decision-smoke docs/graph-approach/decision-smoke-output.txt",
        )
        await harness.drain_start(rid)
        result = await harness.wait_driver(rid)
        print("RUN", rid, result.completed, result.blocked_reason)
        events = await harness.events(rid)
        records = output_record_payloads_view(build_projection(events))
        for record in records.values():
            if record.record_type == "verification_report" and record.candidate_id == "candidate-core-1":
                judgment = records[record.value.judgment_artifact_record_id]
                print("JUDGMENT", judgment.record_id, str(judgment.value.content["findings"])[:650])
                print("REPORT", record.record_id, record.outcome, record.value.grades)
        for c in factory.execution_contexts:
            if c.node_kind == "worker" and "work_contract: " in c.prompt:
                revision = json.JSONDecoder().raw_decode(c.prompt.split("work_contract: ", 1)[1])[0].get("revision")
                if revision:
                    print("WORKER", c.execution_id, "A17" in c.prompt, json.dumps(revision["findings"])[:680])
            if "Previous review packet:\n" in c.prompt:
                prior = json.JSONDecoder().raw_decode(c.prompt.split("Previous review packet:\n", 1)[1])[0]
                print("REVIEWER", c.execution_id, "A17" in c.prompt, json.dumps(prior["previous_findings"])[:680])
    finally:
        await harness.close()


with TemporaryDirectory(prefix="handoff-observation-") as directory:
    asyncio.run(observe(Path(directory).resolve()))
PY
```
