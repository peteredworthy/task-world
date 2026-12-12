# Capture a recovery report

Run these commands from the project checkout on a host with the normal test dependencies and installed Codex CLI. The loopback model uses scripted responses. The target and grading repositories are disposable. Choose a fresh directory for each attempt and keep the entire directory private. The logs may contain local paths and test output.

```sh
D=$(mktemp -d /tmp/backend-recovery.XXXXXXXX)
uv run python -m scripts.backend_recovery baseline --output "$D"
uv run python -m scripts.backend_recovery.observe capture "$D" test
uv run python -m scripts.backend_recovery.observe capture "$D" test-codex-e2e
uv run python -m scripts.backend_recovery.trial --output "$D/trial.json"
uv run python -m scripts.backend_recovery.observe file "$D"
make check-backend-recovery-release REPORT="$D/report.json"
```

Preserve failed attempts. Each capture runs the indicated make target in the foreground, streams output and returns its exit code. Its directory contains `make.log`, JUnit XML and `receipt.json` with the exact command, file digests and identities before and after execution. The command uses GNU make’s automatic target name to separate the default, graph and Codex XML. Graph collection and serial timing run in the same target as parallel graph qualification. The log preserves those earlier invocations and the XML contains the final parallel invocation. A source change invalidates the capture.

## Read the evidence

The [collector](../../../../scripts/backend_recovery/observe.py) maps each [acceptance case](../../../plans/backend-recovery/acceptance.md) to exact JUnit names. Filing verifies log and XML digests. Each behavioral receipt records the expected outcome, actual outcome, elapsed seconds and first 6,000 characters of captured test output. Its `run_id` identifies the JUnit execution by the SHA-256 of its XML. Product run IDs, where printed by a probe, are separate. If both the default and graph suites exercise the same test, both outcomes must pass. Missing tests, skips and unproved conditions prevent a pass. Read the named test and its product assertions when evaluating the strength of a receipt.

Only the known `@sequential-canonical-qualification` suffix added by xdist in the graph run is removed from the test name. All parameter IDs and unrelated suffixes are retained. Matching default and grouped outcomes remain distinct in the receipt, each with its own XML digest.

E1 and E2 embed the scripted trial including its actual run ID and independent grade. E4 records both make results and the log and XML identities. The general-runner proof requires D1 and D2. Correctness refers to the exact scripted E2 commit. The aggregate receipts identify supporting case artifacts by SHA-256. A successful `file` invocation only records observations. It does not qualify the release.

The collector leaves E3 for separately authorized real trials. Feature delivery and reliability remain unverified without independent model evidence. Architecture also requires a complete one-rule change and fixed-versus-planned comparison. Keep the existing launch default in place until the release criteria are met. See the [grading and release procedure](README.md) for direct inspection and additional evidence.
