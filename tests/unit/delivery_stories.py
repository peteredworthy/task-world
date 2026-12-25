"""Accepted feature deliveries for tests that continue from the middle of a run."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache
import json
import sys
from typing import Any

from orchestrator.config import ProgramCommand, RoutineConfig
from tests.unit.graph_program_harness import Agent, Files, ProgramRun, Turn, routine_source

Packet = dict[str, Any]

ALWAYS_PASS = {"acceptance": ["/usr/bin/true"]}
GOAL = "Write hello to greeting.txt and its uppercase form to uppercase.txt."


def team(files: Files, *plans: Mapping[str, Any]) -> Agent:
    """Do every job up to an audit. `plans[n]` answers the n-th planning question, and
    each task writes the paths of its scope from `files`."""

    def agent(turn: Turn) -> Any:
        packet = turn.packet()
        if turn.kind == "verifier":
            return {text.partition(":")[0]: ("A", "Good.") for text in turn.context.requirements}
        if "work" in packet:
            turn.files.update({path: files[path] for path in packet["work"]["scope"]})
            return None
        if turn.node.startswith("program-plan-"):
            return proposal(packet, **plans[len(packet["accepted"])])
        return {"observations": ["Nothing is implemented yet."]}

    return agent


def program_input(prompt: str) -> Packet:
    """The JSON object a prompt gives a data agent or planner."""
    return json.JSONDecoder().raw_decode(prompt.split("Program input:\n", 1)[1])[0]


def proposal(packet: Packet, key: str, *, finish: bool = False, **work: Any) -> dict[str, Any]:
    return {
        "work": {
            "key": key,
            "objective": f"Implement {key}.",
            "scope": [f"{key}.txt"],
            "covers": ["specification"],
            "needs": [item["work"]["key"] for item in packet["accepted"][-1:]],
            **work,
        },
        "finish": finish,
        "because": "Needed next.",
        "evidence": list(packet["sources"]),
    }


def verdict(packet: Packet, failure: str = "") -> dict[str, Any]:
    return {
        "verdict": "failed" if failure else "passed",
        "reason": failure or "The accepted tree meets the specification.",
        "coverage": packet["coverage"],
        "evidence": list(packet["sources"]),
    }


def approved(commands: Mapping[str, list[str]]) -> dict[str, Any]:
    """Run parameters that approve each command under the operator's default limits."""
    return {
        "_program_commands": {
            name: ProgramCommand(argv=argv).model_dump(mode="json")
            for name, argv in commands.items()
        }
    }


def delivery(commands: Mapping[str, list[str]], *, specification: str, **graph: Any) -> ProgramRun:
    """A started run of the shipped coding program, with `graph` settings replaced."""
    source = routine_source("feature-delivery")
    source["graph"].update(graph)
    return ProgramRun(
        RoutineConfig.model_validate(source),
        commands,
        specification=specification,
        parameters=approved(commands),
    ).start()


# -- one accepted change, with the next still to be planned -------------------


@cache
def before_plan(node: str) -> ProgramRun:
    """Stop at the first or second planning question. Fork before use."""
    return delivery(ALWAYS_PASS, specification="Add two files.").drive(
        team({"base.txt": b"base-ok\n"}, {"key": "base"}), before=node
    )


# -- a feature audit that will find missing work ------------------------------


@cache
def greeting_before_audit(max_decisions: int = 8) -> ProgramRun:
    """One accepted change that asked for its audit too early. Fork before use."""
    return delivery(
        ALWAYS_PASS,
        specification=GOAL,
        max_decisions=max_decisions,
    ).drive(
        team({"greeting.txt": b"hello\n"}, {"key": "greeting", "finish": True}),
        before="program-audit",
    )


# -- a cross-feature check that will fail although each change passed ----------


CROSS_CHECK = """import json
from pathlib import Path
ok = Path('trash').read_text() == Path('version').read_text()
print(json.dumps({
    'passed': ok,
    'reason': 'ok' if ok else 'trash bypasses quota',
    'observation': {'status': 413, 'trash_entry_preserved': ok},
}))
"""
QUOTA_COMMANDS = {
    "acceptance": ["/usr/bin/true"],
    "cross": [sys.executable, "-B", "-c", CROSS_CHECK],
}


@cache
def quota_delivery() -> ProgramRun:
    """Version and trash each pass, but trash bypasses the quota. Stops before the
    audit and the cross-feature check of both. Fork before use."""
    return delivery(
        QUOTA_COMMANDS,
        specification="Version and trash restore must both enforce quota.",
        integration_command="cross",
        parallel_audit=True,
    ).drive(
        team(
            {"version": b"quota", "trash": b"restore"},
            {"key": "version", "scope": ["version"]},
            {"key": "trash", "scope": ["trash"], "finish": True},
        ),
        before="program-audit-2",
    )
