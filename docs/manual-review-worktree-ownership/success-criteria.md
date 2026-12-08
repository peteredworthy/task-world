# Manual review worktree ownership success criteria

These criteria follow the [run intent](intent.md) and the
[shared ownership follow-on](../reviews/2026-12-06-run-consistency.md#shared-ownership-for-manual-review-writes).

1. **Refuse conflicting writes.** Through the review API, send otherwise valid
   requests to `POST /api/runs/{run_id}/review/revert-file` and
   `POST /api/runs/{run_id}/review/prune/apply` with a live runner, an
   unsettled gate, and an unsettled Git checkout owner, each exercised
   separately. Check that each response is a client error identifying the
   ownership conflict. Compare the target file bytes, `git rev-parse HEAD`,
   `git diff`, and `git diff --cached` before and after each refusal to verify
   that the request left the file, commit, and index unchanged.
2. **Keep admission and mutation under shared ownership.** Inspect both write
   routes to confirm they use the existing process-external run-worktree
   ownership boundary for the admission decision and the entire Git write,
   including all commits in a prune request. In a controlled concurrent test,
   hold checkout ownership while issuing a review request. Verify that its Git
   write cannot overlap the existing owner and that any request admitted after
   waiting uses the current ownership state to decide whether it can write.
3. **Preserve idle writes and read-only preview.** With an idle checkout, send
   valid requests to both write routes and check that they succeed and return
   the resulting commit SHA. Read the resulting files and compare the SHA to
   `git rev-parse HEAD`. The revert restores the file to its base state, and
   prune apply removes the selected changes while retaining unselected changes.
   Send the corresponding selection to
   `POST /api/runs/{run_id}/review/prune/preview` while a write would be refused.
   Check that it still returns the resulting diff and leaves file bytes, HEAD,
   and the index unchanged.
4. **Record reproducible API evidence.** Run a focused HTTP integration
   counterexample against the original code before implementing the fix and
   record its failing test and observed result. Use disposable Git worktrees and
   real SQLite state, with real or scripted collaborators. After the fix, record
   the focused test commands, observed HTTP results and file comparisons so an
   independent verifier can repeat the refusal and idle cases. Record which
   manual review operations were proven and identify any remaining review
   operation that still needs coverage. Keep changes in this run worktree and
   keep runtime retry authorization outside this change.
5. **Run the assigned checks.** Run the focused HTTP integration tests during
   development and record the result of the builder-owned `make test-builder`
   gate. Task World owns `make test-host` on the exact submitted snapshot.
   Record it as pending at submission and use the Task World receipt to report
   its outcome.
