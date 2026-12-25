"""How a delivery program plans, repairs, audits and proves a feature.

Every rule here belongs to the pure graph kernel or the prompt built from it.
`tests/integration/test_coding_program.py` proves the same steps through the
API, Git and real commands.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
import functools
import json
from typing import Any

import pytest

from orchestrator.config import RoutineConfig
from orchestrator.graph import (
    EventEnvelope,
    FakeClock,
    MAX_EVENT_ENVELOPE_BYTES,
    SequentialIdGenerator,
    build_projection,
    compile_routine,
    input_bindings_for_node_view,
    iter_final_invariant_blockers,
    node_payload_view,
    node_states_view,
    program_packet,
    program_result,
    program_task_packet,
    task_unit_escalation_brief_view,
    task_units_view,
    validate_graph_routine,
)
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from tests.unit.graph_program_harness import (
    ROUTINES,
    Files,
    ProgramRun,
    Turn,
    routine_source,
)

BASE = "delivery-base"
DEPENDENT = "delivery-dependent"
FULL_SPEC = (ROUTINES.parent / "docs/graph-approach/complete/big-comparison/spec.md").read_text()


def delivery(name: str = "feature-delivery", **graph: Any) -> RoutineConfig:
    source = routine_source(name)
    source["graph"].update(graph)
    return RoutineConfig.model_validate(source)


def audited(packet: dict[str, Any], verdict: str = "passed", reason: str = "Whole tree checked."):
    return {
        "verdict": verdict,
        "reason": reason,
        "coverage": packet["coverage"],
        "evidence": list(packet["sources"]),
    }


def proposal(packet: dict[str, Any], key: str, *, finish: bool = False, **work: Any):
    return {
        "because": f"The accepted tree lacks {key}.",
        "evidence": list(packet["sources"]),
        "finish": finish,
        "work": {
            "key": key,
            "objective": f"Add {key}.",
            "scope": [f"{key}.txt"],
            "covers": ["specification"],
            "needs": packet["required_needs"],
            **work,
        },
    }


def grades(turn: Turn, grade: str = "A", reason: str = "Confirmed.") -> dict[str, tuple[str, str]]:
    return {item.partition(":")[0]: (grade, reason) for item in turn.context.requirements}


def standard(plan: Callable[[dict[str, Any]], Any], **overrides: Callable[[Turn], Any]):
    """An agent that does each job plainly, except where a test overrides a node."""

    def agent(turn: Turn) -> Any:
        if special := overrides.get(turn.node.removeprefix("program-").replace("-", "_")):
            return special(turn)
        if turn.kind == "verifier":
            return grades(turn)
        if not turn.node.startswith("program-"):
            key = turn.node.removeprefix("worker-delivery-")
            turn.files[f"{key}.txt"] = f"{key}-ok\n".encode()
            return None
        packet = turn.packet()
        if "verdict" in packet["receiver"]["schema"]["properties"]:
            return audited(packet)
        if "observations" in packet["receiver"]["schema"]["properties"]:
            return {"observations": [f"Read for: {packet['objective']}"]}
        return plan(packet)

    return agent


def two_steps(packet: dict[str, Any]) -> dict[str, Any]:
    return (
        proposal(packet, "dependent", finish=True)
        if packet["accepted"]
        else proposal(packet, "base")
    )


def growing(plan: Any = two_steps, *, check: Any = None, spec: str = "Goal.", **graph: Any):
    commands = {name: ["/bin/check", name] for name in ("acceptance", "cross", "smoke")}
    run = ProgramRun(delivery(**graph), commands, specification=spec)
    if check:
        run.check = check
    return run.start()


def changed(record: str, **payload: Any) -> Callable[[EventEnvelope], dict[str, Any]]:
    """Alter one accepted record, wherever its payload is nested."""

    def change(event: EventEnvelope) -> dict[str, Any]:
        if event.payload.get("record_id") != record:
            return event.payload
        return {**event.payload, **payload}

    return change


# -- repair keeps the exact evidence ---------------------------------------------


@pytest.fixture(scope="module")
def repaired() -> ProgramRun:
    """The dependent task needs three attempts: a review, then a check, reject it."""
    source = routine_source("feature-delivery-fixed")
    graph = source["graph"]
    graph["requirements"].update(other="Keep the base.", style="The dependent file is legible.")
    graph.update(expected=["style"], checks=["smoke", "acceptance"])
    graph["work"][1]["covers"].extend(["other", "style"])
    drafts = [b"wrong\n", b"almost\n", b"dependent-ok\n"]

    def check(name: str, argv: list[str], files: Files) -> tuple[int, str]:
        return int(name == "acceptance" and files["dependent.txt"] != drafts[2]), argv[-1]

    def write(turn: Turn) -> None:
        assert turn.files["base.txt"] == b"base-ok\n"
        turn.files["dependent.txt"] = drafts[len(run.seen(turn.node)) - 1]

    def review(turn: Turn) -> dict[str, tuple[str, str]]:
        first = turn.files["dependent.txt"] == drafts[0]
        return {
            **grades(turn),
            "style": ("B", "STYLE-PASSED the expected threshold"),
            **({"dependent": ("F", "REV-1 fails the dependent requirement")} if first else {}),
        }

    names = ("base-check", "smoke", "acceptance")
    run = ProgramRun(
        RoutineConfig.model_validate(source),
        {name: ["/bin/check", name] for name in names},
        check=check,
    ).start()
    return run.drive(
        standard(
            lambda _packet: None,
            **{f"worker_{DEPENDENT.replace('-', '_')}": write},
            **{f"verifier_{DEPENDENT.replace('-', '_')}": review},
        )
    )


def test_each_retry_sees_only_the_failures_that_opened_it(repaired: ProgramRun) -> None:
    run = repaired
    failed = [r["record_id"] for r in run.records("check_result") if r["value"]["exit_code"]]
    assert len(failed) == 2
    for role in ("worker", "verifier"):
        first, repair, checked = [turn.prompt for turn in run.seen(f"{role}-{DEPENDENT}")]
        assert "REV-1" not in first
        assert "REV-1" in repair and failed[0] in repair
        assert "STYLE-PASSED" not in repair
        assert failed[1] in checked
        assert "REV-1" not in checked and failed[0] not in checked


def test_audit_receives_every_link_from_the_first_tree_to_the_last(repaired: ProgramRun) -> None:
    run = repaired
    # Fixed work needs no inventory and no planner, and one audit is enough.
    assert [t.node for t in run.turns if t.node.startswith("program-")] == ["program-audit"]
    base, dependent = run.seen("program-audit")[0].packet()["accepted"]
    assert set(dependent["checks"]) == {"smoke", "acceptance"}
    assert (len(base["chain"]), len(dependent["chain"])) == (1, 3)
    openings = [e for e in run.events if e.event_type == "task_revision_opened"]
    previous = base["chain"][0]
    for link, opening in zip(dependent["chain"], [None, *openings], strict=True):
        assert link["base_snapshot_id"] == previous["snapshot_id"]
        if opening:
            assert link["revision_opened_position"] == opening.position
            assert link["revision_source_record_ids"] == opening.payload["source_record_ids"]
        previous = link
    assert program_result(run.state)["outstanding_count"] == 0


def test_result_refuses_a_chain_with_a_foreign_base_or_a_missing_link(repaired: ProgramRun) -> None:
    run = repaired
    chain = run.seen("program-audit")[0].packet()["accepted"][1]["chain"]
    openings = [e.position for e in run.events if e.event_type == "task_revision_opened"]
    leases = [
        e.position
        for e in run.events
        if e.event_type == "lease_granted" and e.payload["node_id"] == f"worker-{DEPENDENT}"
    ]
    assert len(openings) == 2 and len(leases) == 3
    for position in [*openings, *leases]:
        foreign = run.replay(
            lambda e: (
                {**e.payload, "base_snapshot_id": "foreign"}
                if e.position == position
                else e.payload
            )
        )
        with pytest.raises(ValueError, match="handoff"):
            program_result(foreign)
    missing = chain[1]["file_state_record_id"]
    with pytest.raises(ValueError, match="handoff"):
        program_result(
            run.replay(lambda e: None if e.payload.get("record_id") == missing else e.payload)
        )


def test_verifier_and_result_refuse_a_receipt_from_another_check(repaired: ProgramRun) -> None:
    run = repaired
    verifier = f"verifier-{DEPENDENT}"
    smoke = run.seen("program-audit")[0].packet()["accepted"][1]["checks"]["smoke"]["record_id"]
    bound = [
        e.position
        for e in run.events
        if e.event_type == "input_bound"
        and (e.payload["to_node_id"], e.payload["to_port"]) == (verifier, "check_result_1")
    ][-1]
    swapped = run.replay(
        lambda e: (
            {**e.payload, "record_ids": [smoke], "record_bound_positions": {smoke: bound}}
            if e.position == bound
            else e.payload
        )
    )
    with pytest.raises(ValueError, match="check_result_1"):
        program_task_packet(swapped, verifier)
    with pytest.raises(ValueError, match="check_result_1"):
        program_result(swapped)


# -- planning -------------------------------------------------------------------


def _topology(events: list[EventEnvelope]) -> list[dict[str, Any]]:
    planning = {"root", "routine-snapshot", "program-inventory", "program-plan-1"}
    return [
        {k: v for k, v in e.payload.items() if k not in {"run_id", "patch_id"} and v is not None}
        for e in events
        if e.event_type in ("node_created", "edge_created", "task_unit_declared")
        and not {e.payload.get("node_id"), e.payload.get("to_node_id")} & planning
    ]


@pytest.mark.parametrize(
    "questions",
    [["Inspect export.py"], ["Inspect one.py", "Inspect two.py"]],
    ids=["shared", "separate"],
)
def test_planned_work_gets_the_same_graph_as_fixed_work(questions: list[str]) -> None:
    """Readers, rights, commands and duties do not depend on who chose the work."""

    def plan(packet: dict[str, Any]) -> dict[str, Any]:
        return proposal(packet, "export", finish=True, inspections=questions)

    run = growing().drive(standard(plan))
    (inventory,) = run.records("semantic_artifact", "program-inventory")
    planner = run.seen("program-plan-1")[0].packet()
    assert planner["inputs"] == {"inventory": inventory["value"]["content"]}
    for node in ("worker-delivery-export", "verifier-delivery-export"):
        readings = run.seen(node)[0].packet()["inspections"]
        assert [(r["question"], r["value"]) for r in readings] == [
            (question, {"observations": [f"Read for: {question}"]}) for question in questions
        ]
    readers = [
        node_payload_view(run.state, f"program-inspect-export-{index}")
        for index in range(len(questions))
    ]
    assert all(reader and reader["access_mode"] == "read_only" for reader in readers)
    bindings = input_bindings_for_node_view(run.state, "worker-delivery-export")
    assert sum(port.startswith("inspection_") for port in bindings) == len(questions)

    work = run.seen("program-audit")[0].packet()["accepted"][0]["work"]
    fixed = ProgramRun(delivery(work=[work]), run.commands).start()
    assert _topology(run.events) == _topology(fixed.events)


def test_planner_sees_accepted_work_and_an_open_feature_until_audit() -> None:
    def write(turn: Turn) -> None:
        told = "Missing test of base." in turn.prompt
        turn.files["base.txt"] = b"base-ok\n" if told else b"untested\n"

    def review(turn: Turn) -> dict[str, tuple[str, str]]:
        tested = turn.files["base.txt"] == b"base-ok\n"
        return grades(turn) if tested else grades(turn, "F", "Missing test of base.")

    goal = "Set both values and test them."
    run = growing(spec=goal).drive(
        standard(two_steps, worker_delivery_base=write, verifier_delivery_base=review)
    )
    # The command passed on the first draft of base. Only its reviewer sent it back.
    assert not any(r["value"]["exit_code"] for r in run.records("check_result"))
    reviews = run.records("verification_report", BASE)
    assert [report["outcome"] for report in reviews] == ["failed", "passed"]
    assert sorted(f.unit.revision for f in task_units_view(run.state).values()) == [1, 2]
    first, second = (run.seen(f"program-plan-{n}")[0].packet() for n in (1, 2))
    audit = run.seen("program-audit")[0].packet()
    assert first["specification"] == second["specification"] == audit["specification"] == goal
    # Contributing to a feature requirement assigns it but does not finish it.
    assert first["remaining"] == second["remaining"] == ["specification"]
    assert (first["unassigned"], second["unassigned"]) == (["specification"], [])
    assert [item["work"]["key"] for item in second["accepted"]] == ["base"]
    assert second["accepted"][0]["checks"]["acceptance"]["exit_code"] == 0
    # The next planner reads the accepted tree.
    accepted = {"base.txt": b"base-ok\n"}
    assert run.seen("program-plan-2")[0].files == accepted
    # So does the task it plans, and the audit reads both changes.
    assert run.seen(f"worker-{DEPENDENT}")[0].base == accepted
    assert run.seen("program-audit")[0].files == {**accepted, "dependent.txt": b"dependent-ok\n"}
    # A reviewer is asked for this task's contribution, never the whole feature.
    feature = first["requirements"]["specification"]
    for key in ("base", "dependent"):
        for turn in run.seen(f"verifier-delivery-{key}"):
            (duty,) = turn.context.requirements
            (rubric,) = json.JSONDecoder().raw_decode(turn.prompt.split("Rubric: ")[1])[0]
            for text in (duty, rubric["text"]):
                assert f"Add {key}." in text and feature not in text
            assert turn.packet()["feature_context"] == {"specification": feature}
    assert program_result(run.state)["content"]["coverage"] == audit["coverage"]


INVALID_WORK: list[tuple[dict[str, Any], str]] = [
    ({"covers": []}, "non-empty"),
    ({"key": "base"}, "repeated proposal"),
    ({"objective": "Add base.", "scope": ["base.txt"]}, "repeated proposal"),
    ({"scope": ["../outside"]}, "invalid scope"),
    ({"scope": ["."]}, "outside permitted scope"),
    ({"needs": []}, "accepted predecessor"),
    ({"needs": ["dependent"]}, "accepted predecessor"),
    ({"needs": ["base", "dependent"]}, "too long"),
    ({"checks": ["smoke"]}, "exceeds authority"),
    ({"covers": ["invented"]}, "unknown or repeated requirement"),
]


def test_an_invalid_proposal_changes_nothing_and_a_corrected_one_is_accepted() -> None:
    def refuse(answer: dict[str, Any], reason: str) -> None:
        before = node_states_view(run.state)
        try:
            (refused,) = run.submit(planner, answer)
        except ValueError as malformed:  # refused before it reaches the kernel
            assert reason in str(malformed)
        else:
            assert refused.event_type == "callback_rejected_conflict"
            assert reason in refused.payload["reason"]
        assert node_states_view(run.state) == before

    run = growing()
    agent = standard(two_steps)
    (inventory,) = run.start_ready().values()
    run.play(agent, inventory)
    (planner,) = run.start_ready().values()
    good = two_steps(planner.packet())
    refuse({**good, "evidence": []}, "non-empty")
    for evidence in (["unobserved"], [*good["evidence"], "goal"]):
        refuse({**good, "evidence": evidence}, "cite each exact source once")
    run.play(agent, planner)
    run.drive(agent, until="program-plan-2")
    planner = run.seen("program-plan-2")[0]
    good = two_steps(planner.packet())
    for work, reason in INVALID_WORK:
        refuse({**good, "work": {**good["work"], **work}}, reason)
    run.play(agent, planner)
    run.drive(agent)
    assert sorted(f.unit.revision for f in task_units_view(run.state).values()) == [1, 1]
    assert program_result(run.state)["outstanding_count"] == 0


# -- grades and approved commands ------------------------------------------------


@pytest.fixture(scope="module")
def quota() -> ProgramRun:
    """The second task carries four duties. Its first attempt fails one of them."""
    duties = {"quota": "Set a quota.", "file": "Use quota.txt.", "stable": "Keep the base."}
    duties["separate"] = duties["quota"]

    def plan(packet: dict[str, Any]) -> dict[str, Any]:
        if packet["accepted"]:
            assert packet["remaining"] == sorted(duties)
            return proposal(packet, "quota", finish=True, covers=packet["remaining"])
        return proposal(packet, "base", covers=["base"])

    def write(turn: Turn) -> None:
        retry = len(run.seen(turn.node)) == 2
        assert ("offset 5001" in turn.prompt) == retry
        turn.files["quota.txt"] = b"1024" if retry else b"-1"

    def review(turn: Turn) -> dict[str, tuple[str, str]]:
        bad = turn.files["quota.txt"] == b"-1"
        return {**grades(turn), **({"quota": ("F", "Negative at offset 5001")} if bad else {})}

    run = ProgramRun(
        delivery(requirements={"base": "Write the base.", **duties}, checks=["new"]),
        {name: ["/bin/check", name] for name in ("old", "new")},
        specification=FULL_SPEC,
    ).start()
    return run.drive(standard(plan, worker_delivery_quota=write, verifier_delivery_quota=review))


def test_every_assigned_duty_gets_its_own_grade(quota: ProgramRun) -> None:
    """Two duties with the same text are still two grades."""
    reviews = quota.records("verification_report", "quota")
    assert [review["outcome"] for review in reviews] == ["failed", "passed"]
    for turn, review in zip(quota.seen("verifier-delivery-quota"), reviews, strict=True):
        assert len(turn.context.requirements) == 4
        graded = sorted(grade["requirement_id"] for grade in review["value"]["grades"])
        assert graded == ["file", "quota", "separate", "stable"]


def test_the_approved_command_reaches_each_receipt_reviewer_and_audit(quota: ProgramRun) -> None:
    argv = ["/bin/check", "new"]
    receipts = quota.records("check_result")
    assert len(receipts) == 3
    for receipt in receipts:
        node = node_payload_view(quota.state, receipt["producer_node_id"])
        assert node and node["command_definition"]["argv"] == argv
    for node in ("program-inventory", "worker-delivery-quota", "program-audit"):
        assert quota.seen(node)[0].packet()["specification"] == FULL_SPEC
    for turn in quota.seen("verifier-delivery-quota"):
        packet = turn.packet()
        assert packet["specification"] == FULL_SPEC
        assert packet["checks"] == {"new": argv}
        assert packet["current_checks"]["new"]["stdout"].strip() == "new"
    proof = quota.seen("program-audit")[0].packet()["accepted"][-1]["checks"]["new"]
    assert (proof["argv"], proof["stdout"].strip()) == (argv, "new")
    assert program_result(quota.state)["outstanding_count"] == 0

    stale = deepcopy(next(r for r in receipts if r["record_id"] == proof["record_id"]))
    stale["value"]["command"]["argv"][-1] = "stale"
    with pytest.raises(ValueError, match="check|invocation"):
        program_result(quota.replay(changed(proof["record_id"], value=stale["value"])))


def test_a_required_input_too_large_to_render_is_refused_before_the_runner_starts() -> None:
    # 6,500 UTF-8 bytes, but 39,000 characters as a required JSON section.
    run = growing(spec="\x7f" * 6500)
    (dispatch,) = run.lease().values()
    with pytest.raises(InvalidExecutionContractError, match="required program input"):
        _ = Turn(dispatch, {}, {}).prompt


def test_a_full_specification_fits_one_event_and_an_oversized_one_is_refused() -> None:
    config: dict[str, Any] = {
        "_program_commands": {"acceptance": {"argv": ["/bin/check"]}},
        "acceptance_command_timeout_seconds": 180,
        "feature_spec_content": FULL_SPEC,
    }
    events = compile_routine(
        delivery(), FakeClock(), SequentialIdGenerator(), run_id="r", task_units=True,
        run_config=config,
    )  # fmt: skip
    assert max(len(e.model_dump_json().encode()) for e in events) < MAX_EVENT_ENVELOPE_BYTES
    config["feature_spec_content"] = "code\x01" * 3200
    with pytest.raises(ValueError, match="event"):
        validate_graph_routine(delivery(), task_units=True, run_config=config)


# -- a failed feature audit --------------------------------------------------------


def _audited_twice(**graph: Any) -> ProgramRun:
    def plan(packet: dict[str, Any]) -> dict[str, Any]:
        key = "uppercase" if packet.get("failed_audit") else "greeting"
        return proposal(packet, key, finish=True)

    def audit(turn: Turn) -> dict[str, Any]:
        if "uppercase.txt" in turn.files:
            return audited(turn.packet())
        return audited(turn.packet(), "failed", "Missing uppercase.txt.")

    return growing(**graph).drive(standard(plan, audit=audit, audit_2=audit))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"coverage": "0" * 64}, "stale or missing required work"),
        ({"evidence": ["goal"]}, "cite each exact source once"),
    ],
)
def test_an_audit_must_answer_for_the_work_it_was_shown(
    repaired: ProgramRun, change: dict[str, Any], reason: str
) -> None:
    audit = repaired.seen("program-audit")[0]
    node = audit.context.node_id
    before = next(
        index
        for index, event in enumerate(repaired.events)
        if event.event_type == "runner_submission_staged" and event.payload["node_id"] == node
    )
    run = replace(repaired.fork(), events=repaired.events[:before])
    run.state = build_projection(run.events)
    (refused,) = run.submit(audit, {**audited(audit.packet()), **change})
    assert refused.event_type == "callback_rejected_conflict"
    assert reason in refused.payload["reason"]


def test_a_failed_audit_opens_one_repair_and_a_fresh_audit() -> None:
    run = _audited_twice()
    assert [t.node for t in run.turns if t.node.startswith("program-")] == [
        "program-inventory",
        "program-plan-1",
        "program-audit",
        "program-plan-2",
        "program-audit-2",
    ]
    (failed,) = run.records("semantic_artifact", "program-audit")[:1]
    first, repair, final = (
        run.seen(node)[0].packet()
        for node in ("program-audit", "program-plan-2", "program-audit-2")
    )
    finding = {
        "record_id": failed["record_id"],
        "reason": "Missing uppercase.txt.",
        "coverage": first["coverage"],
    }
    assert repair["failed_audit"] == finding
    assert repair["sources"]["failed_audit"]["record_id"] == failed["record_id"]
    assert run.seen("worker-delivery-uppercase")[0].packet()["failed_audit"] == finding
    assert first["accepted"] == repair["accepted"] == final["accepted"][:1]
    result = program_result(run.state)
    assert result["from"] == "audit-2.data"
    assert result["content"]["coverage"] == final["coverage"] != first["coverage"]

    # The same verdict citing the obsolete audit's sources proves nothing.
    passed = run.records("semantic_artifact", "program-audit-2")[0]
    damaged = run.replay(
        changed(
            passed["record_id"],
            value={
                **passed["value"],
                "source_record_ids": failed["value"]["source_record_ids"],
            },
        )
    )
    blockers = [b["kind"] for b in iter_final_invariant_blockers([], damaged)]
    assert "program_obligation" in blockers
    with pytest.raises(ValueError, match="source"):
        program_result(damaged)


def test_a_failed_audit_without_planning_left_reports_its_finding() -> None:
    run = _audited_twice(max_decisions=1)
    assert not run.seen("program-plan-2") and len(run.seen("worker-delivery-greeting")) == 1
    with pytest.raises(ValueError, match="Missing uppercase.txt.*Planning limit reached"):
        program_result(run.state)


# -- the cross-feature check ---------------------------------------------------------

GAP = {"status": 413, "trash_entry_preserved": False}


def _cross(files: Files) -> dict[str, Any]:
    passed = "quota.txt" in files
    return {
        "passed": passed,
        "reason": "ok" if passed else "trash bypasses quota",
        "observation": {**GAP, "trash_entry_preserved": passed},
    }


def _observe(name: str, _argv: list[str], files: Files) -> tuple[int, str]:
    if name == "cross":
        return 0, json.dumps(_cross(files))
    return int(files.get("quota.txt") == b"lost entry"), ""


def _restore(packet: dict[str, Any]) -> dict[str, Any]:
    key = ("version", "trash", "quota")[len(packet["accepted"])]
    return proposal(packet, key, finish=bool(packet["accepted"]))


def _integrating(**graph: Any) -> ProgramRun:
    return growing(check=_observe, integration_command="cross", **graph)


def test_a_failed_integration_opens_a_scoped_repair_then_a_fresh_audit() -> None:
    def repair(turn: Turn) -> None:
        packet = turn.packet()
        assert packet["integration"] == _cross({})
        assert packet["failed_record"] == failed["record_id"]
        retry = len(run.seen(turn.node)) == 2
        turn.files["quota.txt"] = b"quota-ok\n" if retry else b"lost entry"

    def plan(packet: dict[str, Any]) -> dict[str, Any]:
        if len(packet["accepted"]) == 2:
            assert packet["integration"] == _cross({})
            assert packet["sources"]["integration"]["record_id"] == failed["record_id"]
        return _restore(packet)

    run = _integrating()
    agent = standard(plan, worker_delivery_quota=repair)
    run.drive(agent, until="program-plan-3")
    failed = run.records("semantic_artifact", "program-integration-2")[0]
    run.play(agent, run.seen("program-plan-3")[0])
    run.drive(agent)

    assert sorted(f.unit.revision for f in task_units_view(run.state).values()) == [1, 1, 2]
    # The repair's own mandatory check failed first and is what reopened it.
    (opened,) = [e for e in run.events if e.event_type == "task_revision_opened"]
    (bad,) = [r for r in run.records("check_result") if r["value"]["exit_code"]]
    assert "quota" in bad["producer_node_id"]
    assert bad["record_id"] in opened.payload["source_record_ids"]
    audit = run.seen("program-audit")[0].packet()
    assert audit["integration"]["observation"] == {**GAP, "trash_entry_preserved": True}
    result = program_result(run.state)
    assert result["sources"]["integration"]["record_id"] != failed["record_id"]
    assert result["outstanding_count"] == 0

    # A check of another tree is no evidence for this one.
    fresh = run.records("semantic_artifact", "program-integration-3")[0]
    foreign = {**fresh["value"]["provenance"], "snapshot_id": "0" * 64}
    damaged = {**fresh["value"], "provenance": foreign}
    with pytest.raises(ValueError, match="stale integration evidence"):
        program_result(run.replay(changed(fresh["record_id"], value=damaged)))


@functools.cache
def _both_running(count: int) -> ProgramRun:
    """Stop with the audit and the integration check of `count` tasks both running."""
    run = _integrating(parallel_audit=True)
    return run.drive(standard(_restore), until=f"program-audit-{count}")


def _reading(count: int) -> tuple[ProgramRun, Turn, Turn]:
    run = _both_running(count).fork()
    audit, check = (run.seen(f"program-{kind}-{count}")[0] for kind in ("audit", "integration"))
    return run, audit, check


def test_a_late_audit_cannot_close_over_work_added_while_it_ran() -> None:
    run, audit, check = _reading(2)
    before = audit.packet()
    late = audited(before)
    run.submit(check, (0, json.dumps(_cross(check.files))))
    assert program_packet(run.state, audit.node) == before
    agent = standard(_restore)
    (planner,) = run.start_ready().values()
    assert planner.node == "program-plan-3"
    assert planner.packet()["integration"]["observation"] == GAP
    run.play(agent, planner)
    run.submit(audit, late)
    assert node_states_view(run.state)[audit.node] == "completed"
    with pytest.raises(ValueError):
        program_result(run.state)
    assert build_projection(run.events) == run.state

    run.drive(agent)
    result = program_result(run.state)
    assert result["from"] == "audit-3.data"
    assert result["content"]["coverage"] != before["coverage"]
    # An execution that has answered cannot answer again, and an unknown one never can.
    repeated, amended = _restore(planner.packet()), proposal(planner.packet(), "more")
    old = replace(planner, context=replace(planner.context, lease_id="old", execution_id="old"))
    for sender, answer in ((planner, repeated), (planner, amended), (old, amended)):
        (refused,) = run.submit(sender, answer)
        assert refused.event_type == "command_rejected"
    assert program_result(run.state) == result


@pytest.mark.parametrize("count", [2, 3])
@pytest.mark.parametrize("audit_first", [True, False])
def test_audit_and_integration_open_one_repair_in_either_order(
    count: int, audit_first: bool
) -> None:
    """A failed integration owns the repair. A failed audit opens it only when that passed."""
    run, audit, check = _reading(count)
    passed = _cross(check.files)["passed"]
    assert passed is (count == 3)
    planner = f"program-plan-{count + 1}"
    review = audited(audit.packet(), "failed", "Missing restore regression test.")
    replies = [(audit, review), (check, (0, json.dumps(_cross(check.files))))]
    first, second = replies if audit_first else replies[::-1]
    before = len(run.events)
    run.submit(*first)
    dispatched = None
    if not audit_first and not passed:
        assert set(run.start_ready()) == {planner}
        dispatched = program_packet(run.state, planner)
    else:
        assert planner not in node_states_view(run.state)
    run.submit(*second)
    packet = program_packet(run.state, planner)
    observed = run.records("semantic_artifact", check.node)[0]["record_id"]
    assert packet["sources"]["integration"]["record_id"] == observed
    if passed:
        assert packet["failed_audit"]["reason"] == review["reason"]
    else:
        assert "failed_audit" not in packet and "failed_audit" not in packet["sources"]
        assert dispatched in (None, packet)
    assert sum(e.event_type == "graph_patch_accepted" for e in run.events[before:]) == 1
    assert build_projection(run.events) == run.state
    with pytest.raises(ValueError):
        program_result(run.state)


# -- escalation ------------------------------------------------------------------------


def _escalated(*, history: bool, rename: bool = False) -> ProgramRun:
    """Two rejected drafts use up the budget. The escalation's advice then succeeds."""
    source = routine_source("feature-delivery-fixed")
    source["graph"].update(revision_budget=2, **({"escalation_history": True} if history else {}))
    if rename:
        source.update(id="alternative-delivery", name="Another name")
        source["graph"]["work"][0]["objective"] = "Prepare the first artifact."

    def write(turn: Turn) -> None:
        assert ("FIX-BASE" in turn.prompt) == (len(run.seen(turn.node)) == 3)

    def review(turn: Turn) -> dict[str, tuple[str, str]]:
        attempt = len(run.seen(turn.node))
        # The brief always shortens an earlier reason. Only the history keeps its end.
        reason = "draft incomplete " + "x" * 320 + f" END-{attempt}"
        return grades(turn) if attempt == 3 else grades(turn, "F", reason)

    advice = {
        "action": "retry",
        "responsible_actor": "escalation_planner",
        "graph_changes": [],
        "reason": "FIX-BASE using the exact required line.",
    }
    run = ProgramRun(
        RoutineConfig.model_validate(source),
        {name: ["/bin/check", name] for name in ("base-check", "acceptance")},
    ).start()
    return run.drive(
        standard(
            lambda _packet: None,
            worker_delivery_base=write,
            verifier_delivery_base=review,
            escalate_worker_delivery_base=lambda _turn: advice,
        )
    )


def test_an_escalation_may_read_earlier_reviews_without_gaining_authority() -> None:
    runs = [
        _escalated(history=True),
        _escalated(history=False),
        _escalated(history=True, rename=True),
    ]
    effects = []
    for run, history in zip(runs, (True, False, True), strict=True):
        (turn,) = run.seen("escalate-worker-delivery-base")
        node = turn.context.node_payload
        first, _latest, _passed = run.records("verification_report", BASE)
        packet = json.JSONDecoder().raw_decode(turn.prompt.split("Escalation packet:\n")[1])[0]
        if history:
            (prior,) = packet["prior_reviews"]
            assert prior["record_id"] == first["record_id"]
            assert prior["grades"] == first["value"]["grades"]
            assert "END-1" in str(prior) and "END-2" not in str(prior)
            # Built again after the retry it allowed, the brief gains no later review.
            replayed = task_unit_escalation_brief_view(run.state, turn.node)
            assert replayed is not None and replayed["prior_reviews"] == [prior]
        else:
            assert "prior_reviews" not in packet and "END-1" not in turn.prompt
        assert node["authority"]["allowed_actions"] == ["submit_records"]
        assert [claim["mode"] for claim in node["authority"]["resource_claims"]] == ["read"]
        effects.append(
            {
                "authority": node["authority"],
                "plan": run.records("recovery_plan")[0]["value"],
                "revisions": sorted(f.unit.revision for f in task_units_view(run.state).values()),
                "outstanding": program_result(run.state)["outstanding_count"],
            }
        )
    assert effects[0] == effects[1] == effects[2]
    assert (effects[0]["revisions"], effects[0]["outstanding"]) == ([1, 3], 0)
