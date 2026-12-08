# Manual review worktree ownership plan

1. Reproduce the write conflict through the review API using disposable Git worktrees and SQLite state.
2. Use the shared worktree coordinator for fresh ownership admission and the complete Git effect of each write.
3. Verify each owner, concurrent admission, idle writes, and read-only preview over HTTP. Record the evidence and run the builder gate before submission.
