"""Architecture checks for delegated-state write boundaries."""

from pathlib import Path

from orchestrator.workflow import DELEGATION_OVERSIGHT_FACT_KEYS, DelegationState
from scripts.check_delegation_boundaries import COORDINATION_KEYS, check_file


ROOT = Path(__file__).parents[2]


def _violations(
    tmp_path: Path,
    source: str,
    relative: str = "src/orchestrator/api/routers/delegation_probe.py",
) -> list[str]:
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(source)
    return check_file(path, tmp_path)


def test_delegation_boundary_checker_passes_for_source_tree() -> None:
    violations = [
        violation
        for path in (ROOT / "src/orchestrator").rglob("*.py")
        for violation in check_file(path, ROOT)
    ]
    assert not violations


def test_checker_keys_are_owned_by_public_delegation_state() -> None:
    assert COORDINATION_KEYS == DELEGATION_OVERSIGHT_FACT_KEYS
    assert COORDINATION_KEYS == frozenset(DelegationState.model_fields)


def test_checker_rejects_broad_oversight_assignment(tmp_path: Path) -> None:
    violations = _violations(
        tmp_path,
        "def accidental_service_write(run):\n"
        "    run.oversight_state = {'delegation_results': []}\n",
    )
    assert any("run.oversight_state assignments may only occur" in item for item in violations)


def test_checker_rejects_current_coordination_key_updates(tmp_path: Path) -> None:
    violations = _violations(
        tmp_path,
        "def accidental_update(state):\n"
        "    state.update(delegation_results=[{'work_id': 'child'}])\n",
    )
    assert any("coordination JSON keys may only be updated" in item for item in violations)


def test_checker_rejects_current_coordination_key_assignment(tmp_path: Path) -> None:
    violations = _violations(
        tmp_path,
        "def accidental_assignment(state):\n    state['delegated_work'] = {'child': {}}\n",
    )
    assert any("coordination JSON keys may only be assigned" in item for item in violations)


def test_checker_allows_retired_parent_key_and_unrelated_state(tmp_path: Path) -> None:
    assert not _violations(
        tmp_path,
        "def unrelated_update(state):\n"
        "    state['delegation_owner_token'] = 'retired-parent-key'\n"
        "    state['display_name'] = 'ok'\n",
    )


def test_delegation_package_is_not_a_broad_write_allowlist(tmp_path: Path) -> None:
    violations = _violations(
        tmp_path,
        "def accidental_sibling_write(state):\n    state['delegation_results'] = []\n",
        "src/orchestrator/workflow/delegation/rogue.py",
    )
    assert any("coordination JSON keys may only be assigned" in item for item in violations)
