"""Tier A: task units through a real `codex app-server` with a scripted model.

Fixed routines use a served Orchestrator with auth enabled. The A17 scenario
uses the joined decision driver with Codex for the core builder and verifier.
Codex executes shell commands in the run worktree and calls the actual tools.
The local model replies are scripted.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from collections.abc import Iterator
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import shlex
import shutil
from typing import Any

from httpx import AsyncClient
import pytest

from orchestrator.artifacts import FilesystemArtifactStore, StoredArtifactRef
from orchestrator.db import GraphProjectionSnapshotModel
from orchestrator.runners import AgentRunner, CodexDynamicToolReceipt, CodexServerAgent
from tests.integration.codex_server_loopback import (
    Call,
    Conversation,
    Kill,
    ScriptedCodexModel,
    Shell,
    Step,
)
from tests.integration.embedded_orchestrator import running_graph_app
from tests.integration.git_helpers import _commit_file, _init_repo
from tests.integration.test_graph_decision_unit_product_path import (
    _DRAFT,
    _OUTPUT,
    _REASON,
    _REPAIRED,
    _SingleFindingFactory,
    _worker_revision,
)
from tests.integration.test_graph_sequential_product_path import _make_joined_harness

pytest_plugins = ("tests.integration.test_graph_sequential_product_path",)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(shutil.which("codex") is None, reason="requires the installed Codex CLI"),
]

SUBMIT = Call("submit")


def grade(letter: str, reason: str | None = None) -> Call:
    return Call("grade", {"req_id": "req-1", "grade": letter, "grade_reason": reason})


def _task(name: str, task_context: str, attempts: int) -> dict[str, Any]:
    return {
        "id": f"task-{name}",
        "title": f"Write {name}.txt",
        "task_context": task_context,
        "retry": {"max_attempts": attempts},
        "requirements": [{"id": "req-1", "desc": f"{name}.txt is right"}],
        "verifier": {"rubric": [{"id": "req-1", "text": f"Is {name}.txt right?"}]},
    }


def _routine(*tasks: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "tier-a",
        "name": "Tier A",
        "steps": [
            {"id": f"step-{index}", "title": f"Step {index}", "tasks": [task]}
            for index, task in enumerate(tasks, start=1)
        ],
    }


def _repo(tmp_path: Path) -> None:
    repo = tmp_path / "repos" / "fixture"
    repo.mkdir(parents=True)
    _init_repo(repo)
    # No .gitignore: the project artifact store the Orchestrator writes into
    # this checkout's .orchestrator/ must not count as a leak.
    _commit_file(repo, "README.md", "fixture\n", "Add readme")


@pytest.fixture(autouse=True)
def _no_worktree_leaks(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail when the driver reports run files leaking into the main checkout."""
    yield
    assert not [
        record.getMessage()
        for record in caplog.records
        if "worktree-isolation breach" in record.getMessage()
    ]


async def _start(
    client: AsyncClient,
    model: ScriptedCodexModel,
    routine: dict[str, Any],
    *,
    task_units: bool | None = None,
) -> str:
    response = await client.post(
        "/api/runs",
        json={
            "repo_name": "fixture",
            "branch": "main",
            "routine_embedded": routine,
            "config": {} if task_units is None else {"task_units": task_units},
            "agent_runner_type": "codex_server",
            "agent_runner_config": model.runner_config(),
        },
    )
    assert response.status_code == 201, response.text
    run_path = f"/api/runs/{response.json()['id']}"
    response = await client.post(f"{run_path}/start")
    assert response.status_code == 202, response.text
    return run_path


async def _settled(client: AsyncClient, run_path: str, seconds: float = 180) -> dict[str, Any]:
    async with asyncio.timeout(seconds):
        while True:
            response = await client.get(run_path)
            response.raise_for_status()
            run = response.json()
            if run["status"] in {"completed", "failed", "cancelled", "paused"}:
                return run
            await asyncio.sleep(0.2)


def _epoch(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


def _subject(conversation: Conversation, *names: str) -> str:
    return next(name for name in names if f"{name}.txt" in conversation.prompt)


def _outputs(conversation: Conversation) -> list[str]:
    return list(conversation.tool_outputs.values())


def _worktree_file(tmp_path: Path, name: str) -> str:
    (path,) = (tmp_path / "worktrees").glob(f"*/{name}")
    return path.read_text()


FINDING = "greeting.txt says 'helo'; the task asks for 'hello'."


def _verified_turns(
    caplog: pytest.LogCaptureFixture,
    run_id: str,
    conversations: list[Conversation],
    events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Bind the rendered graph input to the app-server turn and model-side user text."""
    receipts = [
        json.loads(message.removeprefix("codex_turn_acknowledged "))
        for message in caplog.messages
        if message.startswith("codex_turn_acknowledged ")
    ]
    assert len({receipt["execution_id"] for receipt in receipts}) == len(conversations)
    assert len({receipt["turn_id"] for receipt in receipts}) == len(conversations)
    summaries = {
        summary["lease"]["execution_id"]: summary
        for event in events
        if event["event_type"] == "node_state_changed"
        and event["payload"].get("trigger") == "runtime_start_acknowledged"
        and (summary := event["payload"]["prompt_summary"])
    }
    for receipt, conversation in zip(receipts, conversations, strict=True):
        assert receipt["run_id"] == run_id
        assert receipt["turn_prompt_sha256"] == sha256(conversation.prompt.encode()).hexdigest()
        summary = summaries[receipt["execution_id"]]
        assert receipt["runner_prompt_sha256"] == summary["runner_prompt_sha256"]
    return receipts


def _cold_repair_trace(
    workspace: Path,
    run_id: str,
    execution: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Start a new interpreter with only durable state and no loopback model."""

    async def read() -> dict[str, Any]:
        path = f"/api/runs/{run_id}/graph/executions/{execution}/trace"
        run_path = f"/api/runs/{run_id}"
        server: Any = None

        def install(app: Any, _base_url: str) -> None:
            nonlocal server
            server = app

        async with running_graph_app(workspace, install) as restarted:
            # Exercise the real truncated-summary condition on this disposable
            # view. Keep every canonical event and private artifact unchanged.
            async with server.state.session_factory() as session:
                snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
                assert snapshot is not None
                contract = snapshot.decisions["_graph_read_contract"]
                collections = contract["collections"]
                partial = {**collections["task_states"], "truncated": True}
                snapshot.decisions = {
                    **snapshot.decisions,
                    "_graph_read_contract": {
                        **contract,
                        "collections": {**collections, "task_states": partial},
                    },
                }
                await session.commit()
            detail = (await restarted.get(run_path)).raise_for_status().json()
            assert detail["graph_step_summary_available"] is False and detail["steps"] == []
            response = await restarted.get(path, params=params)
            assert response.status_code == 200, response.text
            trace = response.json()
            packet = trace["packet"]["content_hash"]
            private = await restarted.get(f"{run_path}/artifacts/{packet.split(':')[1]}")
            assert private.status_code == 404
            assert (await restarted.get(path, params={**params, "revision": 1})).status_code == 404
            assert (
                await restarted.get(path, params={**params, "unit_id": "other"})
            ).status_code == 404
            assert (await restarted.get(path, params=params)).json() == trace
            return trace

    return asyncio.run(read())


@pytest.mark.timeout(300)
async def test_a1_a_failed_verdict_is_fixed_in_place_and_the_next_step_waits(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    counts: Counter[tuple[str, str]] = Counter()

    def script(conversation: Conversation) -> list[Step]:
        # Step 2's prompts never mention greeting.txt, so check farewell first.
        subject = _subject(conversation, "farewell", "greeting")
        counts[conversation.role, subject] += 1
        attempt = counts[conversation.role, subject]
        if subject == "farewell":
            if conversation.role == "worker":
                return [Shell("printf 'bye\\n' > farewell.txt"), SUBMIT]
            return [grade("A"), SUBMIT]
        if conversation.role == "worker":
            if attempt == 1:
                return [Shell("printf 'helo\\n' > greeting.txt"), SUBMIT]
            assert FINDING in conversation.prompt
            return [Shell("cat greeting.txt"), Shell("printf 'hello\\n' > greeting.txt"), SUBMIT]
        verdict = grade("C", FINDING) if attempt == 1 else grade("A")
        return [Shell("cat greeting.txt"), verdict, SUBMIT]

    _repo(tmp_path)
    model = ScriptedCodexModel(script)
    routine = _routine(
        _task("greeting", "Write greeting.txt containing hello.", 3),
        _task("farewell", "Write farewell.txt containing bye.", 3),
    )
    caplog.set_level("INFO", logger="orchestrator.runners.agents.codex.agent")
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, routine)
        run = await _settled(client, run_path)
        events = await _events(client, run_path)

    roles = [(c.role, _subject(c, "farewell", "greeting")) for c in model.conversations]
    assert run["status"] == "completed", (run["pause_reason"], run["last_error"], roles)
    assert roles == [
        ("worker", "greeting"),
        ("verifier", "greeting"),
        ("worker", "greeting"),
        ("verifier", "greeting"),
        ("worker", "farewell"),
        ("verifier", "farewell"),
    ]
    first_worker, first_verifier, revision, second_verifier = model.conversations[:4]
    # Recover the exact repair after a server restart. Neither caplog nor a
    # step summary is an input to this lookup. The canonical events span pages.
    [opened] = [e["payload"] for e in events if e["event_type"] == "task_revision_opened"]
    assert len(events) > 100
    starts = [
        e["payload"]["prompt_summary"]
        for e in events
        if e["event_type"] == "node_state_changed"
        and e["payload"].get("trigger") == "runtime_start_acknowledged"
        and e["payload"].get("prompt_summary", {}).get("node_kind") in {"worker", "verifier"}
    ]
    execution = starts[2]["lease"]["execution_id"]
    params = {"unit_id": opened["unit_id"], "revision": opened["revision"]}
    with ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        trace = await asyncio.get_running_loop().run_in_executor(
            pool,
            _cold_repair_trace,
            tmp_path,
            run["id"],
            execution,
            params,
        )
    assert trace["execution_id"] == execution
    assert trace["revision"] == 2
    assert trace["source_record_ids"] == opened["source_record_ids"]
    assert trace["reason"] == opened["reason"]
    assert FINDING in json.dumps(trace["findings"])
    assert trace["input_ports"] == starts[2]["input_ports"]
    packet = trace["packet"]["content_hash"]
    assert packet == "sha256:" + starts[2]["runner_prompt_sha256"]
    assert trace["turn"]["content_hash"] == "sha256:" + sha256(revision.prompt.encode()).hexdigest()
    assert trace["turn_id"] and trace["delivery"] == "acknowledged"
    assert trace["callbacks"][-1]["tool"] == "submit"
    assert trace["callbacks"][-1]["success"] is True
    assert trace["callbacks"][-1]["turn_id"] == trace["turn_id"]
    assert trace["rules"][0]["text"] == "greeting.txt is right"
    assert trace["citations"][0]["source"] == "canonical_evaluation"
    assert trace["revision_feedback"]["record_ids"] == opened["source_record_ids"]
    store = FilesystemArtifactStore(tmp_path / "repos" / "fixture" / ".orchestrator" / "artifacts")
    assert (
        await store.read(StoredArtifactRef.model_validate(trace["turn"]))
        == revision.prompt.encode()
    )
    before = await store.read(StoredArtifactRef.model_validate(trace["packet"]))
    assert FINDING.encode() in before
    submit = trace["callbacks"][-1]
    request = await store.read(StoredArtifactRef.model_validate(submit["request"]))
    assert json.loads(request)["params"]["tool"] == "submit"
    assert json.loads(request)["id"] == submit["request_id"]
    reply = await store.read(StoredArtifactRef.model_validate(submit["response"]))
    assert json.loads(reply)["result"]["success"] is True
    assert all(c["exit_code"] == 0 and c["output"] for c in trace["commands"])
    assert trace["commands"]
    command = trace["commands"][0]
    assert b"greeting.txt" in await store.read(StoredArtifactRef.model_validate(command["command"]))
    assert b"helo" in await store.read(StoredArtifactRef.model_validate(command["output"]))
    assert "greeting.txt" in trace["changed_paths"]
    assert trace["next_action"] == "unit_closed"
    assert revision.prompt not in json.dumps(trace)
    _verified_turns(caplog, run["id"], model.conversations, events)
    # Revision 2 is told what failed, and starts from attempt 1's file.
    assert "revision:" not in first_worker.prompt
    assert "revision: attempt 2 of 3" in revision.prompt
    assert FINDING in revision.prompt
    assert FINDING in second_verifier.prompt
    assert "helo" in _outputs(revision)[0]
    # Each verifier reads the candidate it grades from the worktree.
    assert "helo" in _outputs(first_verifier)[0]
    assert "hello" in _outputs(second_verifier)[0]
    assert _worktree_file(tmp_path, "greeting.txt") == "hello\n"
    assert _worktree_file(tmp_path, "farewell.txt") == "bye\n"


@pytest.mark.timeout(300)
async def test_a17_typed_repair_reaches_both_codex_turns(
    tmp_path: Path, canonical_qualification: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Exercise the actual turn and submit boundaries for one two-candidate unit."""
    callbacks: list[CodexDynamicToolReceipt] = []

    async def capture(receipt: CodexDynamicToolReceipt) -> None:
        callbacks.append(receipt)

    def script(conversation: Conversation) -> list[Step]:
        prompt = conversation.prompt
        if "Verification decision packet:\n" in prompt:
            return [Call("submit", {"outputs": _SingleFindingFactory.review_core(prompt)})]
        content = _REPAIRED if _REASON in prompt else _DRAFT
        return [
            Shell(
                f"mkdir -p docs/graph-approach && printf %s {shlex.quote(content.decode())} > {_OUTPUT}"
            ),
            Call(
                "submit",
                {"outputs": {"decision": {"status": "ready", "summary": "Review the file."}}},
            ),
        ]

    model = ScriptedCodexModel(script)

    class CoreLoopback(_SingleFindingFactory):
        def _build_runner(self, *args: Any, **kwargs: Any) -> AgentRunner:
            context = self._building_context
            assert context is not None
            if context.node_payload.get("declared_batch_id") == "core" and context.node_kind in {
                "worker",
                "verifier",
            }:
                return CodexServerAgent(
                    **model.runner_config(),
                    dynamic_tool_receipt_observer=capture,
                    codex_home_source=tmp_path / "empty-home",
                )
            return super()._build_runner(*args, **kwargs)

    caplog.set_level("INFO", logger="orchestrator.runners.agents.codex.agent")
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    async with running_graph_app(bridge, model.install) as client:
        harness = await _make_joined_harness(
            tmp_path,
            canonical_qualification,
            scenario="decision-unit_revision",
            factory_override=CoreLoopback("unit_revision"),
            base_url=str(client.base_url),
        )
        try:
            run_id = await harness.create_and_start(
                acceptance_command=f"grep -qx 'decision-smoke: core' {_OUTPUT}",
                hidden_oracle_command=f"grep -q decision-smoke {_OUTPUT}",
            )
            await harness.drain_start(run_id)
            result = await harness.wait_driver(run_id)
            assert result is not None and result.completed, result
            events = [event.model_dump(mode="json") for event in await harness.events(run_id)]
            assert not harness.process_registry.has_run_owners(run_id)
            starts = [
                e["payload"]["prompt_summary"]
                for e in events
                if e["event_type"] == "node_state_changed"
                and e["payload"].get("trigger") == "runtime_start_acknowledged"
                and e["payload"].get("prompt_summary")
            ]
            typed = [s for s in starts if s.get("revision_feedback", {}).get("judgment_record_ids")]
            assert len(typed) == 2
            for index, summary in enumerate(typed, start=2):
                execution = summary["lease"]["execution_id"]
                response = await harness.client.get(
                    f"/api/runs/{run_id}/graph/executions/{execution}/trace"
                )
                assert response.status_code == 200, response.text
                trace = response.json()
                assert trace["revision"] == 2
                assert _REASON in json.dumps(trace["findings"])
                assert any(r.get("source_field") == "acceptance" for r in trace["rules"])
                assert any(c["source"] == "authored_finding" for c in trace["citations"])
                assert (
                    trace["callbacks"][-1]["request"]["content_hash"]
                    == callbacks[index].request_sha256
                )
                assert (
                    trace["callbacks"][-1]["response"]["content_hash"]
                    == callbacks[index].response_sha256
                )
                assert trace["turn_id"] == callbacks[index].turn_id
            # A scripted planner had a rendered packet but no transport observation.
            first = starts[0]["lease"]["execution_id"]
            response = await harness.client.get(
                f"/api/runs/{run_id}/graph/executions/{first}/trace"
            )
            assert response.status_code == 200, response.text
            assert response.json()["packet"] is not None
            assert response.json()["delivery"] == "unavailable"
            assert response.json()["turn_id"] is None
        finally:
            await harness.close()

    draft, first_review, repair, fresh_review = model.conversations
    assert _REASON not in draft.prompt and _REASON not in first_review.prompt
    (failure,) = _worker_revision(repair.prompt)["findings"]
    (grade,) = failure["failing_grades"]
    assert (grade["source_field"], grade["grade"], grade["reason"]) == ("acceptance", "F", _REASON)
    history, _ = json.JSONDecoder().raw_decode(
        fresh_review.prompt.split("Previous review packet:\n", 1)[1]
    )
    assert history["previous_findings"] == [failure]
    turns = _verified_turns(caplog, run_id, model.conversations, events)
    for turn, receipt in zip(turns, callbacks, strict=True):
        assert (turn["thread_id"], turn["turn_id"]) == (receipt.thread_id, receipt.turn_id)
        assert receipt.request and json.loads(receipt.request)["params"]["tool"] == "submit"
        assert receipt.response and json.loads(receipt.response)["result"]["success"]


async def _events(client: AsyncClient, run_path: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    position = 0
    while True:
        response = await client.get(
            f"{run_path}/graph/events",
            params={"from_position": position, "limit": 100, "payload_mode": "full"},
        )
        response.raise_for_status()
        events.extend(response.json())
        following = response.headers.get("X-Next-Position", "null")
        if following == "null":
            return events
        position = int(following)


def _node_events(
    events: list[dict[str, Any]], event_type: str, node_id: str
) -> list[dict[str, Any]]:
    return [
        event["payload"]
        for event in events
        if event["event_type"] == event_type
        and node_id in (event["payload"].get("node_id"), event["payload"].get("producer_node_id"))
    ]


@pytest.mark.timeout(300)
async def test_builder_submits_with_declared_host_validation_pending(tmp_path: Path) -> None:
    def script(conversation: Conversation) -> list[Step]:
        if conversation.role == "worker":
            return [
                Shell("printf 'draft\n' > notes.txt"),
                SUBMIT,
                Shell("printf 'ready\n' > notes.txt"),
                SUBMIT,
            ]
        return [grade("A"), SUBMIT]

    _repo(tmp_path)
    repo = tmp_path / "repos" / "fixture"
    (repo / ".task-world").mkdir()
    command = "grep -qx ready notes.txt"
    _commit_file(
        repo,
        ".task-world/config.yaml",
        f'test_command: null\nhost_validation_command: "{command}"\n',
        "Delegate host validation",
    )
    model = ScriptedCodexModel(script)
    routine = _routine(_task("notes", "Write notes.txt containing ready.", 2))
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, routine)
        run = await _settled(client, run_path)
        events = await _events(client, run_path)

    assert run["status"] == "completed", (run["pause_reason"], run["last_error"])
    worker, verifier = model.conversations
    assert (worker.role, verifier.role) == ("worker", "verifier")
    assert "Task World runs this host validation command at submission" in worker.prompt
    assert command in worker.prompt
    assert "with host validation pending" in worker.prompt
    assert "All CRITICAL requirements" not in worker.prompt
    assert any("candidate_check_failed" in output for output in _outputs(worker))
    assert not any(event["event_type"] == "clarification_requested" for event in events)
    (staged,) = _node_events(events, "runner_submission_staged", "worker-step-1-task-notes")
    (result,) = staged["validation_witness"]["commands"]
    assert (result["source"], result["command"], result["status"]) == (
        "project_host_validation_command",
        command,
        "passed",
    )
    assert '"host_validation"' in verifier.prompt
    assert command in verifier.prompt
    assert staged["staged_snapshot_id"] in verifier.prompt
    assert _worktree_file(tmp_path, "notes.txt") == "ready\n"


@pytest.mark.timeout(300)
async def test_a2_clean_exits_continue_from_saved_files_until_submission(
    tmp_path: Path,
) -> None:
    counts: Counter[str] = Counter()

    def script(conversation: Conversation) -> list[Step]:
        counts[conversation.role] += 1
        if conversation.role == "worker":
            if counts["worker"] == 1:
                # Writes a draft, then ends the turn without calling submit.
                return [Shell("printf 'draft\\n' > notes.txt")]
            if counts["worker"] == 2:
                # Inspects the checkpoint and stops before making further changes.
                return [Shell("cat notes.txt")]
            return [Shell("cat notes.txt"), Shell("printf 'final\\n' >> notes.txt"), SUBMIT]
        return [grade("A"), SUBMIT]

    _repo(tmp_path)
    model = ScriptedCodexModel(script)
    task = _task("notes", "Write notes.txt ending with final.", 3)
    task["auto_verify"] = {"items": [{"id": "has-final", "cmd": "grep -q final notes.txt"}]}
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, _routine(task))
        run = await _settled(client, run_path)
        events = await _events(client, run_path)

    assert run["status"] == "completed", (
        run["pause_reason"],
        run["last_error"],
        [_outputs(turn) for turn in model.conversations],
    )
    assert [c.role for c in model.conversations] == ["worker", "worker", "worker", "verifier"]
    for continuation in model.conversations[1:3]:
        assert "Builder continuation in review revision 1" in continuation.prompt
        assert "ended without submitting" in continuation.prompt
        assert "draft" in _outputs(continuation)[0]
    worker = "worker-step-1-task-notes"
    checkpoints = _node_events(events, "task_builder_checkpointed", worker)
    assert [(c["revision"], c["changed_path_count"], c["paused"]) for c in checkpoints] == [
        (1, 1, False),
        (1, 0, False),
    ]
    worker_leases = _node_events(events, "lease_granted", worker)
    assert len({lease["execution_id"] for lease in worker_leases}) == 3
    # The check only sees the submitted candidate for revision 1.
    check = "check-step-1-task-notes-auto_verify-has-final"
    assert len(_node_events(events, "lease_granted", check)) == 1
    (result,) = [payload for payload in _node_events(events, "output_record_accepted", check)]
    assert result["candidate_id"] == "candidate-step-1-task-notes-1"
    assert _worktree_file(tmp_path, "notes.txt") == "draft\nfinal\n"


@pytest.mark.timeout(300)
async def test_real_builder_stall_pauses_without_publishing_a_candidate(tmp_path: Path) -> None:
    _repo(tmp_path)
    model = ScriptedCodexModel(lambda _conversation: [])
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, _routine(_task("stalled", "Write stalled.txt.", 1)))
        run = await _settled(client, run_path)
        events = await _events(client, run_path)

    assert run["status"] == "paused", run["last_error"]
    assert run["pause_reason"] == "task_builder_paused"
    assert "Builder ended without submitting." in run["last_error"]
    assert "resume" in run["available_actions"]
    assert [conversation.role for conversation in model.conversations] == ["worker"]
    (checkpoint,) = [
        event["payload"] for event in events if event["event_type"] == "task_builder_checkpointed"
    ]
    assert (checkpoint["reason"], checkpoint["revision"], checkpoint["changed_path_count"]) == (
        "clean_exit",
        1,
        0,
    )
    assert not any(
        event["event_type"] == "output_record_accepted"
        and event["payload"].get("record_type") == "candidate"
        for event in events
    )


@pytest.mark.timeout(600)
async def test_a3_a_four_hundred_file_change_is_staged_and_verified(tmp_path: Path) -> None:
    write = "mkdir -p big && for i in $(seq 1 400); do printf 'file %s\\n' $i > big/f$i.txt; done"

    def script(conversation: Conversation) -> list[Step]:
        if conversation.role == "worker":
            return [Shell(write), SUBMIT]
        return [Shell("ls big | wc -l"), grade("A"), SUBMIT]

    _repo(tmp_path)
    model = ScriptedCodexModel(script)
    routine = _routine(_task("big", "Write 400 files under big/ (see big.txt).", 3))
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, routine)
        run = await _settled(client, run_path, 540)
        events = await _events(client, run_path)

    assert run["status"] == "completed", (run["pause_reason"], run["last_error"])
    worker, verifier = model.conversations
    assert (worker.role, verifier.role) == ("worker", "verifier")
    assert "400" in _outputs(verifier)[0]
    # The model issued submit when asked for step 1; staging ends at the event.
    staged = next(e for e in events if e["event_type"] == "runner_submission_staged")
    assert "worker-step-1-task-big" in str(staged["payload"])
    staging = _epoch(staged["timestamp"]) - worker.request_times[1]
    to_verifier = verifier.request_times[0] - worker.request_times[1]
    print(
        f"A3: 400-file submit staged in {staging:.1f}s; verifier started after {to_verifier:.1f}s"
    )


@pytest.mark.timeout(400)
async def test_a4_exhaustion_escalates_pauses_and_an_operator_extension_finishes_it(
    tmp_path: Path,
) -> None:
    counts: Counter[str] = Counter()
    guidance = "Write exactly one line: ready."

    def script(conversation: Conversation) -> list[Step]:
        counts[conversation.role] += 1
        attempt = counts[conversation.role]
        if conversation.role == "worker":
            if attempt < 3:
                return [Shell(f"printf 'attempt {attempt}\\n' > status.txt"), SUBMIT]
            return [Shell("printf 'ready\\n' > status.txt"), SUBMIT]
        if conversation.role == "verifier":
            if attempt < 3:
                return [grade("C", f"status.txt says 'attempt {attempt}', not 'ready'."), SUBMIT]
            return [grade("A"), SUBMIT]
        plan = {
            "action": "pause",
            "responsible_actor": "escalation_planner",
            "graph_changes": [],
            "reason": "The worker never wrote 'ready'; the operator should restate the task.",
        }
        return [Call("submit", {"outputs": {"recovery_plan": plan}})]

    _repo(tmp_path)
    model = ScriptedCodexModel(script)
    routine = _routine(_task("status", "Write status.txt saying ready.", 2))
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, routine)
        paused = await _settled(client, run_path)
        roles_at_pause = [c.role for c in model.conversations]
        events = await _events(client, run_path)
        # Once when the budget runs out, once when the escalation planner declines.
        exhausted = [e["payload"] for e in events if e["event_type"] == "task_revision_exhausted"]
        response = await client.post(
            f"{run_path}/graph/units/{exhausted[-1]['unit_id']}/resolution",
            json={"action": "extend", "budget_extension": 1, "guidance": guidance},
        )
        assert response.status_code == 200, response.text
        assert response.json()["resumed"] is True
        run = await _settled_after(client, run_path, paused)

    assert paused["status"] == "paused", (paused["pause_reason"], paused["last_error"])
    assert paused["pause_reason"] == "task_revision_exhausted"
    assert roles_at_pause == ["worker", "verifier", "worker", "verifier", "escalation_planner"]
    assert len({payload["unit_id"] for payload in exhausted}) == 1
    first, declined = exhausted
    assert len(declined["source_record_ids"]) == len(first["source_record_ids"]) + 1
    assert declined["source_record_ids"][-1].startswith("recovery-plan-")
    escalation = model.of_role("escalation_planner")[0]
    assert "status.txt says 'attempt 2', not 'ready'." in escalation.prompt
    assert run["status"] == "completed", (run["pause_reason"], run["last_error"])
    extended = model.of_role("worker")[2]
    assert guidance in extended.prompt
    assert _worktree_file(tmp_path, "status.txt") == "ready\n"


async def _settled_after(
    client: AsyncClient, run_path: str, previous: dict[str, Any], seconds: float = 180
) -> dict[str, Any]:
    """Wait for the run to leave `previous`'s pause and settle again."""
    async with asyncio.timeout(seconds):
        while True:
            response = await client.get(run_path)
            response.raise_for_status()
            run = response.json()
            if run["status"] != "paused" or run.get("pause_reason") != previous["pause_reason"]:
                break
            await asyncio.sleep(0.2)
    return await _settled(client, run_path, seconds)


@pytest.mark.timeout(400)
async def test_a5_a_killed_revision_retries_from_the_previous_candidate(tmp_path: Path) -> None:
    counts: Counter[str] = Counter()

    def script(conversation: Conversation) -> list[Step]:
        counts[conversation.role] += 1
        attempt = counts[conversation.role]
        if conversation.role == "worker":
            if attempt == 1:
                return [Shell("printf 'one\\n' > one.txt"), SUBMIT]
            if attempt == 2:
                # Revision 2 starts, leaves a partial file, and its process dies.
                return [Shell("ls"), Shell("printf 'partial\\n' > partial.txt"), Kill()]
            return [Shell("ls"), Shell("printf 'two\\n' > two.txt"), SUBMIT]
        if attempt == 1:
            return [grade("C", "two.txt is missing."), SUBMIT]
        return [grade("A"), SUBMIT]

    _repo(tmp_path)
    model = ScriptedCodexModel(script)
    routine = _routine(_task("pair", "Write one.txt and two.txt (pair.txt task).", 3))
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, routine)
        run = await _settled(client, run_path)
        events = await _events(client, run_path)

    assert model.killed_pids, "the scripted kill found no codex app-server"
    assert run["status"] == "completed", (run["pause_reason"], run["last_error"])
    assert [c.role for c in model.conversations] == [
        "worker",
        "verifier",
        "worker",
        "worker",
        "verifier",
    ]
    _, _, killed, retry, _ = model.conversations
    assert "one.txt" in _outputs(killed)[0]
    # The crash retry is the same revision, restored to candidate 1's files.
    assert "revision: attempt 2 of 3" in retry.prompt
    listing = _outputs(retry)[0]
    assert "one.txt" in listing
    assert "partial.txt" not in listing
    worker = "worker-step-1-task-pair"
    assert len(_node_events(events, "lease_granted", worker)) == 3
    opened = [e["payload"] for e in events if e["event_type"] == "task_revision_opened"]
    assert [payload["revision"] for payload in opened] == [2]


@pytest.mark.timeout(400)
async def test_a6_without_units_a_failed_verdict_reaches_the_gap_planner(tmp_path: Path) -> None:
    def script(conversation: Conversation) -> list[Step]:
        if conversation.role == "worker":
            return [Shell("printf 'helo\\n' > greeting.txt"), SUBMIT]
        if conversation.role == "verifier":
            return [grade("C", FINDING), SUBMIT]
        patch = {
            "patch_id": f"noop-{conversation.key}",
            "base_graph_position": 0,
            "ops": [],
        }
        return [Call("submit_graph_patch", patch), SUBMIT]

    _repo(tmp_path)
    model = ScriptedCodexModel(script)
    routine = _routine(_task("greeting", "Write greeting.txt containing hello.", 3))
    async with running_graph_app(tmp_path, model.install) as client:
        run_path = await _start(client, model, routine, task_units=False)
        run = await _settled(client, run_path)
        events = await _events(client, run_path)

    roles = [c.role for c in model.conversations]
    assert roles[:3] == ["worker", "verifier", "planner"], (
        roles,
        run["pause_reason"],
        run["last_error"],
    )
    planner = model.of_role("planner")[0]
    assert "accepted" in _outputs(planner)[0], _outputs(planner)
    (recovery,) = [
        str(e["payload"]["node_id"])
        for e in events
        if e["event_type"] == "node_created"
        and e["payload"].get("recovery_reason") == "failed_verification"
    ]
    assert not [
        e["payload"]
        for e in events
        if e["event_type"] in {"lease_revoked", "node_state_changed"}
        and e["payload"].get("node_id") == recovery
        and e["payload"].get("trigger") == "dispatch_failed"
    ]
    # The scripted planner proposes no work, so the run fails with a typed
    # reason rather than stalling as "graph quiescent" (run f6a543f9).
    assert (run["status"], run["last_error"]) == ("failed", "recovery_planner_no_successor")
