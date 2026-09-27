"""Propagate the action-availability fixture contract across bounded Task A tests."""

from __future__ import annotations

import argparse
from pathlib import Path


REPLACEMENTS = {
    "tests/integration/test_api_runs.py": (
        '    assert "resume" in before.json()["available_actions"]\n'
        "    assert missing.status_code == 409\n",
        '    assert "resume" in before.json()["available_actions"]\n'
        '    assert before.json()["action_availability"]["resume"] == {\n'
        '        "available": True,\n'
        '        "required_inputs": ["agent_runner"],\n'
        "    }\n"
        "    assert missing.status_code == 409\n",
    ),
    "tests/integration/test_graph_lifecycle_product_readback.py": (
        '            assert "resume" in before.json()["available_actions"]\n'
        "            assert missing.status_code == 409\n",
        '            assert "resume" in before.json()["available_actions"]\n'
        '            assert before.json()["action_availability"]["resume"] == {\n'
        '                "available": True,\n'
        '                "required_inputs": ["agent_runner"],\n'
        "            }\n"
        "            assert missing.status_code == 409\n",
    ),
    "ui/src/components/run/__tests__/ResumeDialog.test.tsx": (
        "    agent_runner_type_display: 'Retired runner',\n    } as RunResponse;\n",
        "    agent_runner_type_display: 'Retired runner',\n"
        "      action_availability: { resume: { available: true, required_inputs: ['agent_runner'] } },\n"
        "    } as RunResponse;\n",
    ),
    "ui/tests/components/RunCard.test.tsx": (
        "    available_actions: actionsByStatus[status] ?? [],\n",
        "    available_actions: actionsByStatus[status] ?? [],\n"
        "    action_availability: Object.fromEntries(\n"
        "      (actionsByStatus[status] ?? []).map(action => [action, { available: true, required_inputs: [] }]),\n"
        "    ),\n",
    ),
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    changed = False
    for relative, (before, after) in REPLACEMENTS.items():
        path = root / relative
        text = path.read_text()
        if after in text:
            continue
        if before not in text:
            raise SystemExit(f"missing exact anchor: {relative}")
        if args.check:
            raise SystemExit(f"contract propagation required: {relative}")
        path.write_text(text.replace(before, after, 1))
        changed = True
    if changed:
        print("propagated action availability contract")


if __name__ == "__main__":
    main()
