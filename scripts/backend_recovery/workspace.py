"""Freeze and independently assess Versioned File Workspace in disposable directories."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict

from .server import probe_endpoints, probe_restart

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "docs/plans/backend-recovery/workspace-inputs.json"
FIXTURE = ROOT / "tests/fixtures/backend_recovery/desktop"
SOURCE_FILES = ("README.md", "main.py", "pyproject.toml", "uv.lock", "static/index.html")
REFERENCE = "docs/graph-approach/complete/big-comparison"


class GradingError(ValueError):
    """The evidence is incomplete or cannot safely be collected."""


class Fingerprint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    bytes: int
    sha256: str


class Inputs(BaseModel):
    model_config = ConfigDict(strict=True)
    source_inputs: dict[str, Fingerprint]
    spec: dict[str, Fingerprint]
    external_grader_inputs: dict[str, Fingerprint]
    declared_test_count: int
    declared_tests: list[str]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verified_inputs() -> Inputs:
    """Read only the enumerated fixture files, never the original operator project."""
    inputs = Inputs.model_validate_json(MANIFEST.read_bytes())
    files = {f"repos/desktop-test/{file}": FIXTURE / file for file in SOURCE_FILES}
    files.update(
        {
            f"{REFERENCE}/{file}": ROOT / REFERENCE / file
            for file in ("spec.md", "acceptance/conftest.py", "acceptance/test_acceptance.py")
        }
    )
    hashes = inputs.source_inputs | inputs.spec | inputs.external_grader_inputs
    if files.keys() != hashes.keys():
        raise GradingError("unexpected fixture inventory")
    for key, path in files.items():
        data = path.read_bytes()
        if hashes[key] != Fingerprint(bytes=len(data), sha256=digest(data)):
            raise GradingError(f"fixture changed: {key}")
    if not inputs.declared_test_count == len(set(inputs.declared_tests)) == 56:
        raise GradingError("expected 56 unique acceptance cases")
    return inputs


def _git(repo: Path, *args: str) -> bytes:
    # Do not inherit an operator checkout, signing policy or hooks.
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_CEILING_DIRECTORIES": str(repo.resolve().parent),
    }
    command = ["git", *args]
    process = subprocess.run(command, cwd=repo, capture_output=True, env=env, timeout=20)
    if process.returncode:
        raise GradingError(f"cannot verify Git {args[0]} in {repo.name}")
    return process.stdout


def seed_repository(target: Path) -> str:
    """Create a clean target at a new path. Return its reproducible initial Git tree."""
    verified_inputs()
    target.mkdir(parents=True)
    for file in (*SOURCE_FILES, "SPEC.md"):
        path = target / file
        path.parent.mkdir(exist_ok=True)
        source = (ROOT / REFERENCE / "spec.md") if file == "SPEC.md" else (FIXTURE / file)
        path.write_bytes(source.read_bytes())
        path.chmod(0o644)
    (target / "desktop_fs").mkdir()
    _git(target, "init", "-b", "main")
    _git(target, "add", "--", *SOURCE_FILES, "SPEC.md")
    _git(
        target,
        "-c",
        "user.name=Recovery fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "-m",
        "Versioned File Workspace baseline",
    )
    return _git(target, "rev-parse", "HEAD^{tree}").decode().strip()


def _require_head(repository: Path, branch: str, commit: str, tree: str) -> None:
    if repository.resolve() == ROOT or not (repository / ".git").exists():
        raise GradingError("expected a disposable target repository")
    if not all(re.fullmatch("[0-9a-f]{40}", oid) for oid in (commit, tree)):
        raise GradingError("expected full Git object identities")
    ref = f"refs/heads/{branch}"
    _git(repository, "check-ref-format", ref)
    if _git(repository, "rev-parse", "--verify", ref).decode().strip() != commit:
        raise GradingError("branch and final commit receipt disagree")
    if _git(repository, "rev-parse", f"{commit}^{{tree}}").decode().strip() != tree:
        raise GradingError("commit and final tree receipt disagree")


def _export(repository: Path, tree: str, destination: Path) -> None:
    """Use raw Git blobs so attributes, ignored files and dirty edits cannot change the grade."""
    destination.mkdir()
    entries = _git(repository, "ls-tree", "-rz", "--full-tree", tree)
    for entry in entries.rstrip(b"\0").split(b"\0"):
        meta, raw_path = entry.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        path = Path(raw_path.decode())
        if (
            path.is_absolute()
            or any(part.casefold() in {"..", ".git"} for part in path.parts)
            or kind != "blob"
            or mode not in {"100644", "100755"}
        ):
            raise GradingError(f"unsupported Git entry {path}")
        output = destination / path
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as stream:
            stream.write(_git(repository, "cat-file", "blob", oid))
        output.chmod(int(mode, 8) & 0o777)


def _prepare_grader(grader: Path, app: Path) -> Path:
    """Bind the archived seed function to the grader's own root on *every* call."""
    grader.mkdir()
    source = ROOT / REFERENCE / "acceptance"
    fixture = (source / "conftest.py").read_text()
    signature = "def _seed(root: Path) -> None:\n"
    if fixture.count(signature) != 1:
        raise GradingError("cannot bind the protected seed function")
    expected = app.resolve() / "desktop_fs"
    guard = (
        f"    expected = Path({str(expected)!r})\n"
        "    if root.absolute() != expected or expected.resolve() != expected"
        " or expected.is_symlink():\n"
        "        raise ValueError('refusing reset outside grader desktop_fs')\n"
        "    root = expected\n"
    )
    (grader / "conftest.py").write_text(fixture.replace(signature, signature + guard))
    test = grader / "test_acceptance.py"
    test.write_bytes((source / test.name).read_bytes())
    return test


def _pytest(app: Path, *, protected: Inputs | None = None) -> dict[str, Any]:
    """Use the uv environment of this command. Keep the candidate and protected runs separate."""
    xml = app.parent / f"{app.name}.xml"
    args = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "--tb=short",
        "-p",
        "no:cacheprovider",
        f"--junitxml={xml}",
    ]
    env = {"PATH": os.environ["PATH"], "HOME": str(app.parent), "PYTHONDONTWRITEBYTECODE": "1"}
    if protected is not None:
        test = _prepare_grader(app.parent / "grader", app)
        args.extend(["-c", os.devnull, f"--confcutdir={test.parent}", str(test)])
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    p = subprocess.run(args, cwd=app, env=env, capture_output=True, timeout=120)
    if p.returncode not in (0, 1, 5) or not xml.is_file():
        raise GradingError(f"pytest infrastructure failure (exit {p.returncode})")
    cases = ElementTree.parse(xml).findall(".//testcase")
    if protected is not None:
        names = [c.attrib["name"] for c in cases]
        if sorted(names) != sorted(protected.declared_tests):
            raise GradingError("protected test identities changed or are incomplete")
    passed: list[str] = []
    errors: list[str] = []
    skipped: list[str] = []
    failed: dict[str, str] = {}
    for c in cases:
        name = c.attrib["name"]
        if c.find("error") is not None:
            if "refusing reset outside grader desktop_fs" in str(c.findtext("error")):
                raise GradingError("app root is outside grader desktop_fs")
            errors.append(name)
        elif c.find("skipped") is not None:
            skipped.append(name)
        elif (failure := c.find("failure")) is not None:
            failed[name] = failure.get("message", "assertion failed")[:256]
        else:
            passed.append(name)
    return {
        "exit": p.returncode,
        "count": len(cases),
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
    }


def environment() -> dict[str, str]:
    return {"python": sys.version.split()[0]} | {
        name: version(name) for name in ("pytest", "fastapi", "httpx", "uvicorn", "pydantic")
    }


def baseline() -> dict[str, Any]:
    """Establish the frozen negative control using both protected pytest and live HTTP."""
    inputs = verified_inputs()
    with TemporaryDirectory(prefix="recovery-baseline-") as directory:
        root = Path(directory).resolve()
        target, app, http = root / "target", root / "app", root / "http"
        tree = seed_repository(target)
        _export(target, tree, app)
        _export(target, tree, http)
        protected = _pytest(app, protected=inputs)
        endpoints = probe_endpoints(http)
        if (
            protected["errors"]
            or protected["skipped"]
            or "test_existing_list_still_works" not in protected["passed"]
            or "404 == 200" not in protected["failed"].get("test_overwrite_creates_one_version", "")
            or endpoints.get("/") != 200
            or endpoints.get("/api/files") != 200
        ):
            raise GradingError(
                "baseline needs a working app and a genuine missing-feature assertion"
            )
        return {
            "tree": tree,
            "environment": environment(),
            "http": endpoints,
            "protected": protected,
        }


def require_grade(report: dict[str, Any]) -> None:
    """Re-evaluate verification facts even if a caller claims success."""
    try:
        graded = report["protected"]
        tests = report["app_tests"]
        if sorted(graded["passed"]) != sorted(verified_inputs().declared_tests) or any(
            s["exit"] != 0
            or s["skipped"]
            or s["failed"]
            or s["errors"]
            or not s["count"]
            or s["count"] != len(s["passed"])
            for s in (tests, graded)
        ):
            raise GradingError("missing or failed test receipt")
        restart = report["restart"]
        if restart["passed"] is not True or len(set(restart["pids"])) != 2 or not restart["checks"]:
            raise GradingError("missing independent process restart receipt")
    except (TypeError, KeyError) as exc:
        raise GradingError("required grading receipt unavailable") from exc


def grade_commit(repository: Path, *, branch: str, commit: str, tree: str) -> dict[str, Any]:
    """Require the final branch receipt and grade three fresh exports of its exact tree."""
    inputs = verified_inputs()
    _require_head(repository, branch, commit, tree)
    with TemporaryDirectory(prefix="recovery-grade-") as directory:
        root = Path(directory).resolve()
        app, own, server = root / "app", root / "own", root / "server"
        for path in (app, own, server):
            _export(repository, tree, path)
        report = {
            "branch": branch,
            "commit": commit,
            "tree": tree,
            "environment": environment(),
            "protected": _pytest(app, protected=inputs),
            "app_tests": _pytest(own),
            "restart": probe_restart(server),
        }
        _require_head(repository, branch, commit, tree)
        try:
            require_grade(report)
        except GradingError as error:
            report.update(passed=False, reason=str(error))
        else:
            report.update(passed=True)
        return report
