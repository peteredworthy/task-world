"""Shared template and output-path behavior used at API boundaries."""

from pathlib import Path

from orchestrator.workflow import derive_output_path, resolve_template


def test_resolve_template_with_variables() -> None:
    result = resolve_template(
        "Process {{feature}} in {{mode}}",
        variables={"feature": "auth", "mode": "strict"},
    )
    assert result == "Process auth in strict"


def test_resolve_template_file_reference(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("Important notes here")
    result = resolve_template("Context: {{file:notes.md}}", worktree_path=str(tmp_path))
    assert result == "Context: Important notes here"


def test_resolve_template_file_not_found(tmp_path: Path) -> None:
    result = resolve_template("Context: {{file:missing.md}}", worktree_path=str(tmp_path))
    assert "[File not found: missing.md]" in result


def test_derive_output_path() -> None:
    result = derive_output_path("output/processed/{{item_stem}}-result.md", "output/step-01.md")
    assert result == "output/processed/step-01-result.md"


def test_derive_output_path_with_variables() -> None:
    result = derive_output_path(
        "output/{{version}}/{{item_stem}}.txt", "src/main.py", variables={"version": "v2"}
    )
    assert result == "output/v2/main.txt"
