# Historical retirement policy proposal

The completed copied-journal restore produces 38 graph runs and exactly 58 legacy runs. None of the 188 original graph runs in the later cleanup manifest reappears, and the successful smoke run remains. The 58 legacy runs were removed by the earlier database-only cleanup; their journals have no equivalent durable deletion record.

Proposed policy: approve a versioned manifest naming these 58 known legacy run IDs, preserve their canonical event and journal audit, suppress them from operational run readback, and reject start/resume. Retained graph histories continue to restore unless a canonical deletion tombstone excludes them. Git branches and worktrees remain retained. The exact candidate IDs and source-corpus hash are in retirement-policy-proposal.json. This proposal is not loaded by production code and changes no retirement semantics.

R03 in the implementation prompt requires: “Resolve missing historical deletion semantics explicitly with the owner before changing that policy.” The proposal therefore remains pending the owner’s answer. Approval would authorize implementing and independently proving this durable policy; it is not an assertion that policy is already implemented.


Owner update (2026-09-30): approved with “retire the legacy runs.” The exact proposal is preserved in retirement-policy-proposal.json. Approval is recorded in retirement-policy-approved.json; current implementation and independent verification are linked from ledger.json R03. The earlier pending statements above describe the original proposal, not current status.
