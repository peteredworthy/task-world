# Orchestrator project Makefile
# Provides named test targets for explicit CI/CD invocation.
# All targets use: uv run pytest

.PHONY: test \
        test-backend-recovery \
        check-backend-recovery-release \
        test-builder \
        test-host \
        test-graph-qualification \
        test-slow \
        test-codex-e2e \
        test-ui \
        check-ui-deps \
        test-changed \
        test-changed-reset \
        test-codex \
        test-codex-unit \
        test-codex-integration \
        test-codex-detector \
        test-codex-local \
        test-codex-remote \
        test-codex-errors \
        test-codex-executor \
        test-codex-api \
        test-codex-callbacks \
        test-codex-allowlist \
        test-codex-parity \
        check-enum-drift


# ---------------------------------------------------------------------------
# Full suite
# ---------------------------------------------------------------------------

HOST_VALIDATION_TESTS = \
	tests/unit/test_server_supervisor.py::test_reclaim_stale_child_terminates_verified_real_process_group \
	tests/unit/test_server_supervisor.py::test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member \
	tests/integration/test_graph_submission_quality_gate.py::test_reused_gate_dependencies_run_isolated_python_against_exact_snapshot

test: check-ui-deps
	uv run pytest $(TASK_WORLD_BUILDER_DESELECTIONS)
	$(MAKE) test-graph-qualification TASK_WORLD_BUILDER_DESELECTIONS="$(TASK_WORLD_BUILDER_DESELECTIONS)"
	$(MAKE) test-ui

# Builder and submission gate use one list to keep the handoff exact.
test-builder: TASK_WORLD_BUILDER_DESELECTIONS = $(addprefix --deselect=,$(HOST_VALIDATION_TESTS))
test-builder: test

test-host:
	uv run pytest -n 0 -q $(HOST_VALIDATION_TESTS)

# Disposable controls only. Whole-release validation also requires separate real trials.
test-backend-recovery:
	uv run python -m scripts.backend_recovery baseline

check-backend-recovery-release:
	@test -n "$(REPORT)" || { echo "Pass REPORT=path/to/report.json"; exit 1; }
	uv run python -m scripts.backend_recovery check "$(REPORT)"

# UI checks are required even in a fresh checkout. CI installs from the lockfile;
# local developers get a clear failure if they have not done so yet.
check-ui-deps:
	@test -x ui/node_modules/.bin/vitest || { echo "UI dependencies missing; run npm ci --prefix ui" >&2; exit 1; }

test-ui: check-ui-deps
	npm --prefix ui run lint
	npm --prefix ui run typecheck
	npm --prefix ui test

# Required deterministic graph qualification. Marked tests across unit and
# integration suites enter the gate automatically; the collection audit keeps
# critical cases and rejects external-model tests and excluded split suites.
# Projection timing assertions run alone so concurrent workers cannot
# invalidate their limits; every other case runs in parallel. Tests sharing the
# module-scoped joined decision-v1 run carry one xdist_group so it runs once.
GRAPH_QUALIFICATION_TIMING = tests/unit/test_graph_projection_performance.py
test-graph-qualification:
	uv run pytest --run-slow --run-e2e --audit-graph-qualification --collect-only -q \
		-m graph_qualification tests/unit tests/integration > /dev/null
	uv run pytest --run-slow --run-e2e -n 0 --timeout=180 -q \
		-m graph_qualification $(GRAPH_QUALIFICATION_TIMING)
	uv run pytest --run-slow --run-e2e --timeout=180 -q --dist loadgroup \
		-m graph_qualification --deselect=$(GRAPH_QUALIFICATION_TIMING) \
		$(TASK_WORLD_BUILDER_DESELECTIONS) tests/unit tests/integration

# The installed Codex CLI driven by scripted models: task units through a
# real `codex app-server` (tier A), connected apps kept from the model, and the
# Codex CLI graph test. No paid model.
# `codex --version` first, so a missing CLI fails here instead of skipping.
test-codex-e2e:
	codex --version
	uv run pytest --run-e2e -n 0 --timeout=300 -q \
		tests/e2e/test_codex_server_task_units.py \
		tests/e2e/test_codex_server_program.py \
		tests/e2e/test_codex_server_connected_apps.py \
		tests/e2e/test_codex_cli_graph.py

# Every other opt-in (slow/e2e) test under tests/unit and tests/integration, run
# in parallel. Serial timing cases stay in test-graph-qualification; paid model
# transports and the tests/slow and tests/e2e external-tool suites are excluded.
test-slow:
	uv run pytest --run-slow --run-e2e --timeout=300 -q \
		-m "(slow or e2e) and not graph_qualification and not external_model" \
		tests/unit tests/integration


# ---------------------------------------------------------------------------
# Impact-selected suite (local dev loop)
# ---------------------------------------------------------------------------
#
# Runs only tests whose covered code changed since the last `make test-changed`,
# using pytest-testmon's per-test coverage map (`.testmondata`, gitignored).
#
# Constraints, all deliberate:
#   * `-o addopts=` — testmon cannot run under xdist, and it silently disables
#     selection if `-m` is passed. The default addopts carry both, so they are
#     cleared here. slow/e2e tests stay excluded via the marker skips in
#     tests/conftest.py, which do not depend on `-m`.
#   * `--timeout=180` — coverage tracing makes tests ~4x slower than the
#     parallel run; the default 30s timeout would produce false failures.
#
# First run builds the map (full single-process pass, ~90s for tests/unit).
# Subsequent no-change runs finish in <1s. This is a dev-loop accelerator, not
# a merge gate — `make test` remains the gate.
test-changed:
	uv run pytest --testmon -o addopts="--timeout=180" $(ARGS)

# Discard the impact map and rebuild it from scratch. Needed after dependency
# upgrades or if selection ever looks wrong.
test-changed-reset:
	rm -f .testmondata .testmondata-journal
	uv run pytest --testmon -o addopts="--timeout=180" $(ARGS)


# ---------------------------------------------------------------------------
# All Codex-specific targets (unit + integration)
# ---------------------------------------------------------------------------

test-codex: test-codex-unit test-codex-integration


# ---------------------------------------------------------------------------
# Codex unit targets — explicit file list
# ---------------------------------------------------------------------------

# Runs every Codex-specific unit test file.
test-codex-unit:
	uv run pytest \
		tests/unit/test_tool_detector.py \
		tests/unit/test_codex_server_agent.py \
		tests/unit/test_codex_server_remote.py \
		tests/unit/test_codex_server_common.py \
		tests/unit/test_codex_server_callbacks.py \
		tests/unit/test_codex_server_parity.py \
		tests/unit/test_executor_codex.py \
		tests/unit/test_executor_codex_lifecycle.py \
		-v


# ---------------------------------------------------------------------------
# Codex integration targets — explicit file list
# ---------------------------------------------------------------------------

# Runs every Codex-specific integration test file.
test-codex-integration:
	uv run pytest \
		tests/integration/test_codex_lifecycle.py \
		tests/integration/test_codex_server_remote_parity.py \
		tests/integration/test_api_runs_codex_agent_types.py \
		-v


# ---------------------------------------------------------------------------
# Focused targets by coverage area
# ---------------------------------------------------------------------------

# Detector metadata: agent presence, config schema fields, titles, descriptions,
# availability flags, install hints, and model field presence for both variants.
test-codex-detector:
	uv run pytest tests/unit/test_tool_detector.py -k "codex" -v

# Local agent: protocol surface (info/execute/cancel), phase-aware prompt
# assembly, allow-list enforcement, cancel idempotency, error type mapping.
test-codex-local:
	uv run pytest \
		tests/unit/test_codex_server_agent.py \
		tests/unit/test_codex_server_common.py \
		-v

# Remote agent: config validation, token resolution, bearer auth security,
# agent protocol, allow-list enforcement, cancel/error mapping.
test-codex-remote:
	uv run pytest tests/unit/test_codex_server_remote.py -v

# Error mapping: transport exceptions → typed AgentExecutionError /
# AgentNotAvailableError / AgentTimeoutError / AgentCancelledError.
# Covers both local and remote failure paths.
test-codex-errors:
	uv run pytest \
		tests/unit/test_codex_server_agent.py \
		tests/unit/test_codex_server_remote.py \
		-k "error or fail or timeout or connect or http or cancel or secret or leak" \
		-v

# Executor dispatch: _create_agent instantiates correct class for CODEX_SERVER
# and CODEX_SERVER_REMOTE; config values are forwarded; lifecycle (spawn,
# pause, resume, cancel, health monitoring) is correct.
test-codex-executor:
	uv run pytest \
		tests/unit/test_executor_codex.py \
		tests/unit/test_executor_codex_lifecycle.py \
		-v

# API exposure: codex_server and codex_server_remote agent types are accepted
# by the runs REST API (POST /api/runs, GET /api/runs/{id}, POST /api/runs/{id}/resume).
test-codex-api:
	uv run pytest tests/integration/test_api_runs_codex_agent_types.py -v

# Callback parity: all four cells of the builder/verifier × REST/MCP matrix
# are covered for both the local and remote agent variants.
test-codex-callbacks:
	uv run pytest \
		tests/unit/test_codex_server_callbacks.py \
		tests/unit/test_codex_server_parity.py \
		tests/integration/test_codex_server_remote_parity.py \
		-v

# Allow-listed tool enforcement: only the four v1 tools are accepted;
# any other tool call raises ValueError before any callback is invoked.
test-codex-allowlist:
	uv run pytest \
		tests/unit/test_codex_server_common.py \
		tests/unit/test_codex_server_agent.py \
		tests/unit/test_codex_server_remote.py \
		tests/unit/test_codex_server_parity.py \
		-k "allow or disallow or allowlist or disallowed or reject" \
		-v

# Prompt and callback parity between local and remote variants across all
# four matrix cells (builder/verifier × REST/MCP).
test-codex-parity:
	uv run pytest \
		tests/unit/test_codex_server_parity.py \
		tests/integration/test_codex_server_remote_parity.py \
		-v


# ---------------------------------------------------------------------------
# Enum codegen drift check
# ---------------------------------------------------------------------------

check-enum-drift:
	uv run python scripts/export_enums.py --check
