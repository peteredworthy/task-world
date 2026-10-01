# R02 retained UI field-source matrix — pass 1

Criteria v7 SHA256 `a12ebf5299bbdd6140fc53823c43e308d00ea370775502b87cb0fe7e921108b1`. Implementation remains partial until independent product proof and required regression gates pass.

| Retained surface/data | Supported source | Availability behavior |
| --- | --- | --- |
| Task/step identity and title | GET run embedded routine + compound `task_region_id` | Missing/ambiguous step owner is explicit; graph topology selection never shares a bare task key |
| Requirements | GET run `routine_embedded.steps[].tasks[].requirements` | Missing retained routine requirements explicitly unavailable; no manufactured requirements |
| Execution/node role and state | GET graph topology + GET graph nodes/{node_id} | Loading/errors visible; bounded topology partial/truncated visible |
| Accepted outputs and verification evidence | Node detail `output_records` | Accepted record JSON visible; no legacy attempts manufactured |
| File/snapshot evidence | Node detail `file_state_records` | Explicit unavailable message when absent; graph task detail also used by task-files surface |
| Historical prompt | Node detail `prompt_summary` | Exact historical prompt text is not retained by this source; UI says this explicitly and displays recorded context when present |
| Inspector | Same supported graph task detail | Removed legacy renderer/hook calls |
| Task commit ranges | No legacy task start/end commit pairs in graph contract | Explicit unavailable; aggregate code review retained; no request to retired task endpoint |
| Graph summary/nodes/leases | Supported run/topology/scheduler/health | Partial when topology capped or sibling positions differ; archived view anchors supported topology position |
| Clarification | GET scoped pending/history and POST unique request response with `step_id` query | Query keys, modal owner, pending-action readback and navigation carry step + task; canonical writer rejects contradictory owners |

The supported graph node detail currently carries bounded record data rather than the complete legacy attempt model. Exact prompt text and task commit pairs remain unavailable, not inferred from IDs or tree hashes. Required tests still include exact serialized request against real route, duplicate step-local tasks with navigation/badges, and independent task/inspector/files/prompt flows.


Criteria v7 follow-up: task-region owner is explicitly serialized by GraphTopologyNodeResponse. Compound inspector traverses next_cursor pages under the first event_count, requests node details with expected_position, and validates a final anchored page. It retries typed409 expected_position_mismatch rather than merging mixed positions. Exact positive file evidence requires payload_mode=full; the summary response cannot establish absence of paths. Both inspector and direct task card request full bounded node detail and disclose truncated records. A released lease is historical evidence; current physical ownership text requires state active. Independent browser positive FileStateRecord src/app.py + tmp/output.log proof lives with verifier; later-page and mixed-position results must remain source-bound.

Activity/header follow-up: task status/grades/attemptcount are supplied by current RunResponse TaskSummary; graph execution inputs/accepted records/files come from supported full node detail. Modern graph execution runner model/token metrics are explicitly unavailable in retained graph views. Historical attempt metadata displays only when an actual supplied attempt record exists. ActivityEvent lines use canonical node→compoundowner lookup; ambiguous historical task-only and unknown-node events remain run-level activity rather than being attached to an arbitrary task.

Completed-history owner follow-up: lifecycle CompletionDecision has reserved producer run_lifecycle; canonical audit retains it, while bounded node-detail indexing does not manufacture a graphnode. Current attempt grades use accepted verifier record producer_attempt_number matching current displayed attempt and canonical requirement_id mapped to declared routine priority. Earlier attempt grades remain report history when a newer attempt has no report; current summary grade is null. Dynamicgenerated requirement priorities are unavailable rather than fabricated; fullaccepted reports retain their actual grades. Original missing node caches are repaired by normal startup owner maintenance across allgraphruns before execution classification, not byGETrequests.


## Final supported completed-path verification

G21 is closed at its owning writer boundary. Fresh genuinely leased normal-app completion passes16 independent API/browser assertions; original broken completed history reopened through normal startup passes12 with canonical position134 unchanged. Strict invalid lifecycle carrier combinations still fail closed. Current-attempt grades preserve report provenance. See verifier-g21-normal-green-summary.json, verifier-g21-original-recovery-summary.json and the finalgate5 receipts. Dynamic requirements without declared priority retain canonical report visibility without fabricated priority mapping. Whole-target acceptance remains subject to the ledger's owner/review/environment limits.
