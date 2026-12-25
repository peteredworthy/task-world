"""Adding repositories: a real clone over loopback HTTP, and local directories."""

import threading
from collections.abc import AsyncGenerator, Generator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from orchestrator.config import GlobalConfig, PathsConfig
from tests.git_repositories import git, init_repo


class _QuietFiles(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def served(tmp_path: Path) -> Generator[tuple[Path, str], None, None]:
    """A directory and the address its files are served at."""
    root = tmp_path / "served"
    root.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietFiles, directory=str(root)))
    thread = threading.Thread(target=server.serve_forever, args=(0.01,))
    thread.start()
    yield root, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def repos_dir(tmp_path: Path) -> Path:
    path = tmp_path / "repos"
    path.mkdir()
    return path


@pytest.fixture
async def client(repos_dir: Path) -> AsyncGenerator[AsyncClient, None]:
    app = create_app(
        db_path=":memory:",
        auth_disabled=True,
        global_config=GlobalConfig(paths=PathsConfig(repos_dir=str(repos_dir))),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as value:
        yield value
    await app.state.engine.dispose()


async def _names(client: AsyncClient) -> set[str]:
    return {repo["name"] for repo in (await client.get("/api/repos")).json()["repos"]}


async def test_repository_url_is_cloned_once_under_its_own_name(
    client: AsyncClient, repos_dir: Path, served: tuple[Path, str]
) -> None:
    root, url = served
    source = root / "work"
    init_repo(source, "# Cloned\n")
    git(["branch", "topic"], cwd=source)

    missing = await client.post("/api/repos", json={"url": f"{url}/project.git"})
    assert missing.status_code == 422
    assert "Failed to clone" in missing.json()["detail"]
    assert await _names(client) == set()

    # Plain files over HTTP are enough for git once the ref index is written.
    git(["clone", "--bare", "work", "project.git"], cwd=root)
    git(["update-server-info"], cwd=root / "project.git")
    added = await client.post("/api/repos", json={"url": f"{url}/project.git/"})
    assert added.status_code == 201
    assert added.json() == {
        "name": "project",
        "path": str(repos_dir / "project"),
        "default_branch": "main",
    }
    assert (repos_dir / "project" / "README.md").read_text() == "# Cloned\n"
    assert await _names(client) == {"project"}
    branches = (await client.get("/api/repos/project/branches")).json()["branches"]
    assert any(branch["name"].endswith("topic") for branch in branches)

    again = await client.post("/api/repos", json={"url": f"{url}/project.git"})
    assert again.status_code == 409


async def test_local_repository_is_linked_and_removal_leaves_it_alone(
    client: AsyncClient, repos_dir: Path, tmp_path: Path
) -> None:
    source = tmp_path / "elsewhere" / "local"
    source.parent.mkdir()
    init_repo(source)
    added = await client.post("/api/repos", json={"path": str(source)})
    assert added.status_code == 201
    assert (added.json()["name"], added.json()["default_branch"]) == ("local", "main")
    assert (repos_dir / "local").resolve() == source
    assert await _names(client) == {"local"}
    assert (await client.post("/api/repos", json={"path": str(source)})).status_code == 409

    assert (await client.delete("/api/repos/local")).status_code == 204
    assert await _names(client) == set()
    assert (source / "README.md").exists()
    assert (await client.delete("/api/repos/local")).status_code == 404

    # One that already lives in the repositories directory needs no link.
    inside = repos_dir / "inside"
    init_repo(inside)
    present = await client.post("/api/repos", json={"path": str(inside)})
    assert (present.status_code, present.json()["path"]) == (201, str(inside))
    assert (await client.delete("/api/repos/inside")).status_code == 204
    assert not inside.exists()

    for refused in (
        {"path": str(tmp_path / "elsewhere")},
        {"path": str(tmp_path / "missing")},
        {"path": str(source), "url": "https://example.invalid/a.git"},
        {},
    ):
        assert (await client.post("/api/repos", json=refused)).status_code == 422
    assert await _names(client) == set()


async def test_removal_never_reaches_the_repositories_directory_or_its_parent(
    client: AsyncClient, repos_dir: Path
) -> None:
    init_repo(repos_dir / "kept", "# Kept\n")
    neighbour = repos_dir.parent / "neighbour.txt"
    neighbour.write_text("not a repository")

    for name in ("%2e", "%2e%2e"):
        assert (await client.delete(f"/api/repos/{name}")).status_code == 404

    assert await _names(client) == {"kept"}
    assert neighbour.read_text() == "not a repository"
