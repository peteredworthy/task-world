"""Exercise the installed local hook definitions with a real, disposable Git index."""

import os
from pathlib import Path
import subprocess

import yaml

ROOT = Path(__file__).parents[2]


def test_precommit_guards_staged_python_and_javascript_without_blocking_legacy_uses(
    tmp_path: Path,
) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PRE_COMMIT"))}
    env["PRE_COMMIT_HOME"] = str(tmp_path / "cache")

    def run(*args: str, exit_code: int = 0) -> str:
        result = subprocess.run(
            args, cwd=tmp_path, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        assert result.returncode == exit_code, result.stdout
        return result.stdout

    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    hooks = [
        hook
        for repo in config["repos"]
        if repo["repo"] == "local"
        for hook in repo["hooks"]
        if hook["id"] in {"no-python-mocks", "no-js-mocks"}
    ]
    assert {h["id"] for h in hooks} == {"no-python-mocks", "no-js-mocks"}
    (tmp_path / ".pre-commit-config.yaml").write_text(
        yaml.safe_dump({"repos": [{"repo": "local", "hooks": hooks}]})
    )
    for name in ("scripts", "ui"):
        (tmp_path / name).symlink_to(ROOT / name, target_is_directory=True)
    run("git", "init", "-q")
    run("git", "config", "user.email", "testing@example.invalid")
    run("git", "config", "user.name", "Test")
    run("git", "config", "commit.gpgsign", "false")
    legacy = tmp_path / "legacy.test.tsx"
    legacy.write_text("import {vi} from 'vitest'\nconst legacy = vi.fn()\n")
    run("git", "add", "legacy.test.tsx")
    run("git", "commit", "-qm", "Existing UI case")
    run("pre-commit", "install")

    bad = {
        "helper.py": "from unittest.mock import MagicMock as Pretend\n",
        "hooks.ts": "import { vi as tools } from 'vitest'\ntools.spyOn(api, 'get')\n",
        "browser.mjs": "import { mock as substitute } from 'node:test'\nsubstitute.fn()\n",
        "page.jsx": "jest.mock('./client')\n",
        "example.js": "const stub = require('sinon')\n",
    }
    for name, code in bad.items():
        (tmp_path / name).write_text(code)
    legacy.write_text(legacy.read_text() + "const second = vi.fn()\n")
    run("git", "add", *bad.keys(), legacy.name)
    output = run("git", "commit", "-qm", "Reject Python mocks", exit_code=1)
    assert "helper.py:1" in output
    (tmp_path / "helper.py").write_text("def exercise(client): return client.patch('/path')\n")
    run("git", "add", "helper.py")
    output = run("git", "commit", "-qm", "Reject UI mocks", exit_code=1)
    for name in bad.keys() - {"helper.py"}:
        assert f"{name}:" in output
    assert "legacy.test.tsx:3" in output
    assert run("git", "rev-list", "--count", "HEAD").strip() == "1"

    for name in bad:
        if name != "helper.py":
            (tmp_path / name).write_text("// vi.mock('client')\nconst sample = 'jest.fn()'\n")
    legacy.write_text("import {vi} from 'vitest'\nconst legacy = vi.fn()\nconst value = 42\n")
    run("git", "add", *bad.keys(), legacy.name)
    run("git", "commit", "-qm", "Real dependencies and unchanged legacy use")
    assert run("git", "rev-list", "--count", "HEAD").strip() == "2"
