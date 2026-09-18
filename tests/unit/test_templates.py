"""Tests for orchestrator.workflow.templates."""

from __future__ import annotations

from pathlib import Path


from orchestrator.workflow import derive_output_path, resolve_template


class TestResolveTemplate:
    """Tests for resolve_template()."""

    def test_simple_variable(self) -> None:
        result = resolve_template("Branch: {{feature}}", {"feature": "my-feat"})
        assert result == "Branch: my-feat"

    def test_item_stem(self) -> None:
        result = resolve_template("Processing {{item_stem}}", {"item_stem": "step-01"})
        assert result == "Processing step-01"

    def test_output_path(self) -> None:
        result = resolve_template("Write to {{output_path}}", {"output_path": "docs/out.md"})
        assert result == "Write to docs/out.md"

    def test_item_content(self) -> None:
        result = resolve_template(
            "Content: {{item_content}}", {"item_content": "file contents here"}
        )
        assert result == "Content: file contents here"

    def test_file_placeholder(self, tmp_path: Path) -> None:
        readme = tmp_path / "some" / "path.md"
        readme.parent.mkdir(parents=True, exist_ok=True)
        readme.write_text("Hello from file")

        result = resolve_template("Read: {{file:some/path.md}}", worktree_path=str(tmp_path))
        assert result == "Read: Hello from file"

    def test_file_not_found(self) -> None:
        result = resolve_template(
            "Read: {{file:nonexistent.md}}", worktree_path="/tmp/does-not-exist"
        )
        assert result == "Read: [File not found: nonexistent.md]"

    def test_file_reference_without_worktree_cannot_read_absolute_path(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "data.txt"
        target.write_text("direct read")

        result = resolve_template(f"Read: {{{{file:{target}}}}}")

        assert result == f"Read: [File not found: {target}]"
        assert "direct read" not in result

    def test_file_reference_rejects_absolute_path(self, tmp_path: Path) -> None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        target = tmp_path / "outside.txt"
        target.write_text("TOP SECRET")

        result = resolve_template(
            f"Read: {{{{file:{target}}}}}",
            worktree_path=str(worktree),
        )

        assert result == f"Read: [File not found: {target}]"
        assert "TOP SECRET" not in result

    def test_file_reference_rejects_parent_traversal(self, tmp_path: Path) -> None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        (tmp_path / "outside.txt").write_text("TOP SECRET")

        result = resolve_template(
            "Read: {{file:../outside.txt}}",
            worktree_path=str(worktree),
        )

        assert result == "Read: [File not found: ../outside.txt]"
        assert "TOP SECRET" not in result

    def test_file_reference_rejects_traversal_from_nested_variable(self, tmp_path: Path) -> None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        (tmp_path / "outside.txt").write_text("TOP SECRET")

        result = resolve_template(
            "Read: {{file:{{artifact}}}}",
            {"artifact": "../outside.txt"},
            worktree_path=str(worktree),
        )

        assert result == "Read: [File not found: ../outside.txt]"
        assert "TOP SECRET" not in result

    def test_file_reference_rejects_symlink_escape(self, tmp_path: Path) -> None:
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        outside = tmp_path / "outside.txt"
        outside.write_text("TOP SECRET")
        (worktree / "linked.txt").symlink_to(outside)

        result = resolve_template(
            "Read: {{file:linked.txt}}",
            worktree_path=str(worktree),
        )

        assert result == "Read: [File not found: linked.txt]"
        assert "TOP SECRET" not in result

    def test_multiple_variables(self) -> None:
        template = "{{greeting}}, {{name}}! Welcome to {{place}}."
        variables = {"greeting": "Hello", "name": "Alice", "place": "Wonderland"}
        result = resolve_template(template, variables)
        assert result == "Hello, Alice! Welcome to Wonderland."

    def test_no_variables_unchanged(self) -> None:
        template = "No placeholders here."
        assert resolve_template(template) == template

    def test_unknown_variable_left_as_is(self) -> None:
        result = resolve_template("Hello {{unknown}}", {"other": "val"})
        assert result == "Hello {{unknown}}"

    def test_empty_variables_dict(self) -> None:
        result = resolve_template("Hello {{name}}", {})
        assert result == "Hello {{name}}"

    def test_no_recursive_resolution(self) -> None:
        """Variable values containing {{...}} are NOT recursively expanded."""
        result = resolve_template("Result: {{outer}}", {"outer": "has {{inner}}", "inner": "deep"})
        assert result == "Result: has {{inner}}"

    def test_variable_value_cannot_inject_file_reference(self, tmp_path: Path) -> None:
        secret = tmp_path / "secret.txt"
        secret.write_text("TOP SECRET")
        injected_marker = "{{file:secret.txt}}"

        result = resolve_template(
            "Untrusted content: {{item_content}}",
            {"item_content": injected_marker},
            worktree_path=str(tmp_path),
        )

        assert result == f"Untrusted content: {injected_marker}"
        assert "TOP SECRET" not in result

    def test_file_contents_cannot_inject_another_file_reference(self, tmp_path: Path) -> None:
        (tmp_path / "outer.txt").write_text("{{file:secret.txt}}")
        (tmp_path / "secret.txt").write_text("TOP SECRET")

        result = resolve_template("{{file:outer.txt}}", worktree_path=str(tmp_path))

        assert result == "{{file:secret.txt}}"
        assert "TOP SECRET" not in result

    def test_whitespace_in_placeholder(self) -> None:
        """Whitespace around key is stripped."""
        result = resolve_template("{{ feature }}", {"feature": "trimmed"})
        assert result == "trimmed"

    def test_repeated_placeholder(self) -> None:
        result = resolve_template("{{x}} and {{x}}", {"x": "same"})
        assert result == "same and same"

    # --- Two-pass resolution tests ---

    def test_file_with_variable_in_path(self, tmp_path: Path) -> None:
        """{{file:docs/{{feature}}/plan.md}} resolves variable first, then reads file."""
        doc = tmp_path / "docs" / "auth" / "plan.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("Auth plan content")

        result = resolve_template(
            "Context: {{file:docs/{{feature}}/plan.md}}",
            {"feature": "auth"},
            worktree_path=str(tmp_path),
        )
        assert result == "Context: Auth plan content"

    def test_file_with_multiple_variables_in_path(self, tmp_path: Path) -> None:
        """Multiple variables inside a file: path are resolved."""
        doc = tmp_path / "docs" / "v2" / "auth" / "spec.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("v2 auth spec")

        result = resolve_template(
            "{{file:docs/{{version}}/{{feature}}/spec.md}}",
            {"version": "v2", "feature": "auth"},
            worktree_path=str(tmp_path),
        )
        assert result == "v2 auth spec"

    def test_variable_in_authored_file_path_cannot_inject_nested_file_read(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "secret.txt").write_text("TOP SECRET")
        (tmp_path / "{{file:secret.txt}}").write_text("literal marker filename")

        result = resolve_template(
            "{{file:{{path}}}}",
            {"path": "{{file:secret.txt}}"},
            worktree_path=str(tmp_path),
        )

        assert result == "literal marker filename"
        assert "TOP SECRET" not in result

    def test_file_variable_not_found_leaves_placeholder(self) -> None:
        """If the variable inside file: path is unknown, path stays unresolved."""
        result = resolve_template(
            "{{file:docs/{{feature}}/plan.md}}",
            {},
            worktree_path="/tmp/nonexistent",
        )
        # Variable not resolved → file path contains literal {{feature}}
        assert "File not found" in result or "{{feature}}" in result

    def test_plain_variable_and_file_mixed(self, tmp_path: Path) -> None:
        """Plain variables and file references coexist correctly."""
        doc = tmp_path / "readme.md"
        doc.write_text("README")

        result = resolve_template(
            "Branch: {{branch}} | Docs: {{file:readme.md}}",
            {"branch": "main"},
            worktree_path=str(tmp_path),
        )
        assert result == "Branch: main | Docs: README"

    def test_pass1_does_not_resolve_file_refs(self, tmp_path: Path) -> None:
        """file: refs survive pass 1 even when there are no variables to resolve."""
        doc = tmp_path / "data.txt"
        doc.write_text("data content")

        result = resolve_template(
            "{{file:data.txt}}",
            worktree_path=str(tmp_path),
        )
        assert result == "data content"


class TestDeriveOutputPath:
    """Tests for derive_output_path()."""

    def test_basic_stem_replacement(self) -> None:
        result = derive_output_path(
            "docs/dry-run/{{item_stem}}-notes.md",
            "docs/steps/step-01.md",
        )
        assert result == "docs/dry-run/step-01-notes.md"

    def test_with_additional_variables(self) -> None:
        result = derive_output_path(
            "docs/{{feature}}/{{item_stem}}.md",
            "inputs/overview.txt",
            variables={"feature": "auth"},
        )
        assert result == "docs/auth/overview.md"

    def test_no_stem_placeholder(self) -> None:
        result = derive_output_path("output/fixed-name.md", "anything.py")
        assert result == "output/fixed-name.md"

    def test_nested_input_path(self) -> None:
        result = derive_output_path(
            "out/{{item_stem}}.json",
            "a/b/c/deeply-nested.yaml",
        )
        assert result == "out/deeply-nested.json"

    def test_substituted_values_are_not_reprocessed(self) -> None:
        result = derive_output_path(
            "out/{{feature}}/{{item_stem}}.md",
            "inputs/{{suffix}}.txt",
            variables={"feature": "{{file:secret.txt}}", "suffix": "expanded"},
        )

        assert result == "out/{{file:secret.txt}}/{{suffix}}.md"
