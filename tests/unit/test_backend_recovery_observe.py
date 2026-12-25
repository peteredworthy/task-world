"""Release observations cannot promote a partial, absent or skipped case."""

from pathlib import Path

import pytest

from scripts.backend_recovery.observe import OBSERVATIONS, assess, read_suite
from scripts.backend_recovery.report import CASES, PROOFS, ProofError


def test_observation_registry_covers_each_behavioral_case() -> None:
    assert set(OBSERVATIONS) == set(CASES) - set(PROOFS) - {"T0", "E1", "E2", "E3", "E4"}


def test_observation_refuses_altered_junit(tmp_path: Path) -> None:
    path = tmp_path / "test.xml"
    path.write_text("<testsuites/>")
    with pytest.raises(ProofError, match="digest"):
        read_suite(path, "0" * 64)


def test_grouped_qualification_and_default_must_both_pass(tmp_path: Path) -> None:
    from scripts.backend_recovery.workspace import digest

    key = OBSERVATIONS["L4"].tests[-1]
    module, name = key.rsplit(".", 1)
    path = tmp_path / "qualification.xml"
    path.write_text(
        f'<testsuite><testcase classname="{module}" name="{name}"/>'
        f'<testcase classname="{module}" name="{name}@two_start_run">'
        "<skipped/></testcase>"
        f'<testcase classname="{module}" name="{name}@unrelated"/></testsuite>'
    )
    results = read_suite(path, digest(path.read_bytes()))
    spec = OBSERVATIONS["L4"].model_copy(update={"tests": (key,)})
    checks, failure = assess(spec, results)
    assert [check["observed"] for check in checks] == ["passed", "skipped"]
    assert failure and key in failure


def test_observation_requires_exact_pass_and_preserves_partial_gap(tmp_path: Path) -> None:
    from scripts.backend_recovery.workspace import digest

    key = OBSERVATIONS["D1"].tests[0]
    spec = OBSERVATIONS["D1"].model_copy(update={"tests": (key,)})
    module, name = key.rsplit(".", 1)
    path = tmp_path / "test.xml"
    for skip in ("<skipped/>", ""):
        path.write_text(
            f'<testsuites><testsuite><testcase classname="{module}" name="{name}">'
            f"{skip}</testcase></testsuite></testsuites>"
        )
        outcomes = read_suite(path, digest(path.read_bytes()))
        checks, failure = assess(spec, outcomes)
        assert checks[0]["observed"] == ("skipped" if skip else "passed")
        assert bool(failure) == bool(skip)
    assert assess(spec, [])[1]
    partial = spec.model_copy(update={"gap": "second ordering unverified"})
    assert partial.gap
    assert partial.gap in str(assess(partial, outcomes)[1])
