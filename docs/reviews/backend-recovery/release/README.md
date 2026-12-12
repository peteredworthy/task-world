# Independent backend recovery checks

Run `make test-backend-recovery` from the checkout root. It creates a fresh report under `tmp/backend-recovery`. To keep the report at a specific new path use the following equivalent command.

```sh
uv run python -m scripts.backend_recovery baseline --output tmp/backend-recovery/attempt-01
```

The first case, T0, includes the fixed carrier and typed two-unit regression, their public readbacks, and an independent comparison of the typed run's final command, audit, snapshot, Git tree and file bytes. The checker also removes the mandatory check from the event copy and verifies that a completed lifecycle cannot pass on its own. These are scripted controls. They do not establish a named feature launch.

The fixture uses the five [frozen source files](../../../../tests/fixtures/backend_recovery/desktop) and matching [manifest](../../../plans/backend-recovery/workspace-inputs.json). The baseline tree including `SPEC.md` is `05907d9c9a1a7f7094a08e228bb4d55ffc5277bb`. The original project, its files and its state are never read. On December 11, the initial fixture served home and file listing with HTTP 200. The 56 protected tests yielded 7 passes, 49 product failures, no skips and no fixture errors. Overwriting an existing file and reading its versions returned 404 where 200 was required. This is the negative control for a later independent delivery grade.

## Grade an isolated candidate

Use an empty path outside the runner's checkout and the protected grading roots. Seed the target once, then launch the named routine through the public API. Keep all grading files and outputs outside the target. The branch, commit and tree below must come from the run's finalization receipt.

```sh
uv run python -m scripts.backend_recovery seed "$TARGET"
uv run python -m scripts.backend_recovery grade "$TARGET" \
  --branch "$RUN_BRANCH" --commit "$COMMIT" --tree "$TREE" > "$GRADE_JSON"
```

The grader compares the branch to the supplied commit and tree before and after grading. It reads raw Git blobs and rejects symlinks and submodules. It uses separate temporary exports for the app suite, archived tests, and process restart. Both filesystem resets are restricted to the expected disposable `desktop_fs`. Setup failures, absent tests, skips and changed identities fail the grade. The restart probe writes and tags content, restarts uvicorn, reads prior content, quota and activity, then checks quota rejection, move, copy, trash, retention and tag search. This exercises additional interactions without claiming exhaustive coverage. Grade only isolated, reviewed trial outputs on a suitable host. Python test execution itself is not an OS sandbox.

## Check the release

Use `uv run python -m scripts.backend_recovery record --help` to attach an observation and exact command to its report. Never include credentials or private prompts. Pass `--failure` for a failed attempt. Reports preserve content-addressed artifacts for earlier attempts. A report belongs to one source snapshot, including uncommitted backend and test files, the routine definitions, the release harness and the input manifest. Start a new report after changing those inputs.

```sh
make check-backend-recovery-release REPORT=tmp/backend-recovery/attempt-01/report.json
```

The full check requires every [case](../../../plans/backend-recovery/acceptance.md) and all five proofs. The quick command alone must leave it red. E1 requires a scripted feature delivery, E2 the finalization and independent grade for the same commit, E3 three consecutive distinct real deliveries with matching settings and model transport receipts, and E4 the repository and local Codex checks. Preserve every attempt in order. The report checks consistency and completeness of supplied observations. Independent reviewers must also inspect the original transport and run data. A local artifact hash cannot authenticate the origin of a model response.
