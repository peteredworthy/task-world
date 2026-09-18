from orchestrator.config import resolve_plain_variables


def test_plain_variables_are_resolved_in_one_non_recursive_pass() -> None:
    variables = {
        "request": "Preserve the literal {{feature}} marker.",
        "feature": "expanded-feature",
    }

    assert resolve_plain_variables("{{request}} / {{feature}}", variables) == (
        "Preserve the literal {{feature}} marker. / expanded-feature"
    )


def test_plain_variables_preserve_unknown_placeholders() -> None:
    assert resolve_plain_variables("{{known}} / {{runtime_owned}}", {"known": "value"}) == (
        "value / {{runtime_owned}}"
    )
