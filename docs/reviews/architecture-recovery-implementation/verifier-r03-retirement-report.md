# Independent owner-approved retirement verification

Criteria v8 SHA256 `32008d2cd415663f0aedf7932afcc23fd50fc1f2b4e667183a3642b58a9cddb4` verified unchanged. Full v7 criteria remain. The owner approved exact58 legacy operational retirement. This independently reused verifier role was explicitly assigned after fresh-verifier creation failed with agent thread limit; it is not a fresh final review.

The approved compiled58 IDs exactly match retirement-policy-proposal.json. Current production policy excludes these IDs only in legacy mode (including historical null mode compatibility), before repository limits and liveness selection. This proof uses only disposable copied SQLite, real ASGI routes with lifespan disabled, real bootstrap/repository owners, real Git repositories/worktree and injected normal application dependencies. No live DB/journal/branch/worktree mutation, full-corpus normal startup, paid model or mocked response occurred.

| Boundary | Expected | Observed |
| --- | --- | --- |
| Full copied restored corpus | Retire58, retain38 graphs, preserve audit | All58 real detail/start/resume404 (174 requests); all38 graph detail200; operational list contains only retained graph IDs. Physical96RunRows and117956canonical events remain. |
| Populated/repeated bootstrap | Idempotent and policy survives | Full copied journal bootstrap called twice on populated copy; audit signatures unchanged, operational exclusion remains. |
| Fresh/repeated policy applicability | Manifest remains exact on reconstruction | Fresh empty DB bootstrapped from96 original RunCreated carriers (58legacy/38graph), then repeated; same174retired route404 and38graph200, unchanged fresh signature. This is a bounded original-carrier subset, not a second entire62GB fresh restore. |
| Mode collision and unrelated runs | Graph same-ID and unknown legacy IDs retained | Real fresh carrier bootstrap produces manifest-ID graph run plus new/unrelated legacy; actual API detail200/list retained for all3. Exact known legacy fourth run remains404 for detail/start/resume. |
| Before pagination/liveness | Retired records cannot consume slots | Actual repository list limit1 and graph-liveness limit1 return operational records; status/liveness surfaces exclude retired IDs. API list limit1 returns retained record. |
| Operational aggregate readback | Retired runs do not inflate counts | Real Git-backed repository stats return audit3, retired-only0; repo-name operational selection excludes retired-only. |
| Durable audit and Git retention | No events erased or lifecycle work enqueued; worktrees/branches retained | Full copied count/max/payload-byte/per-aggregate-count and complete RunRow metadata signatures unchanged. Controls compare full canonical-event content SHA before/after API requests. Representative actual branch/worktree/marker signatures unchanged; original58 stored worktree/source-branch metadata unchanged. No claim of hashing every live filesystem path. |
| Source/recovery binding | Immutable policy and unchanged restoration owners | Before/after current source digests equal. Bootstrap and registry match prior populated restoration hashes; canonical projector matches prior source fingerprint. Prior full fresh176files/62,438,079,954bytes/117956events restoration/resource proof remains root-attributed, not duplicated here. |

The full copied DB probe completed43.17seconds. Eight control assertions pass. A failed preliminary control invocation lacked the disposable repos parent; corrected setup passed. This is retained as a fixture diagnostic, not a product defect.

Receipts: verifier-r03-retirement-summary.json, verifier-r03-retirement-full-result.json, verifier-r03-retirement-controls-result.json, matching probe/controls .py.txt and logs. Full origin clone command: `cp -c /private/tmp/architecture-recovery-r03-full-1790798722/restored.db /private/tmp/verifier-r03-retirement/restored.db`. Foreground commands from the implementation worktree:

- `PYTHONPATH=.:src UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync python /private/tmp/verifier-r03-retirement/probe.py`
- `mkdir -p /private/tmp/verifier-r03-retirement/repos`, then the same prefix with `controls.py`.

Reproduction must use a fresh verifier-owned directory and copied DB; scripts retain exact paths used by this run. No owned server remains. R03 approved retirement component is independently green; final whole-target gate/review claims remain root-owned.


Final update: fresh96 carrier DB remains signature-identical after all API requests; full operational API list exactly equals retained38graph IDs. Root gate6 green, fresh Astra Medium final review now running; no owner-policy blocker remains.
