"""Exercise persistent storage and composition through two real app processes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any

import httpx


class ProbeError(RuntimeError):
    """An independently observed product expectation failed."""


@contextmanager
def _server(app: Path) -> Iterator[tuple[httpx.Client, int]]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        fd = listener.fileno()
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app", "--fd", str(fd), "--log-level", "error"],
            cwd=app,
            env={"PATH": os.environ["PATH"], "HOME": str(app.parent)},
            pass_fds=(fd,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", timeout=3, trust_env=False
            ) as client:
                deadline = time.monotonic() + 15
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        client.get("/api/files")
                    except httpx.ConnectError:
                        time.sleep(0.05)
                        continue
                    yield client, process.pid
                    return
                raise ProbeError("app did not start")
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise ProbeError("app did not stop cleanly") from None


def probe_endpoints(app: Path) -> dict[str, int]:
    with _server(app) as (client, _):
        return {
            path: client.get(path).status_code
            for path in ("/", "/api/files", "/api/quota", "/api/trash", "/api/activity")
        }


def _check(met: bool, label: str) -> None:
    if not met:
        raise ProbeError(label)


def _post(client: httpx.Client, route: str, **body: Any) -> dict[str, Any]:
    return client.post("/api/" + route, json=body).raise_for_status().json()


def _get(client: httpx.Client, route: str, **params: Any) -> Any:
    return client.get("/api/" + route, params=params).raise_for_status().json()


def _version_quota(client: httpx.Client, path: str, versions: list[dict[str, Any]]) -> None:
    used = _get(client, "quota")["used_bytes"]
    _post(client, "quota", max_bytes=used)
    for operation, extra in (("versions/restore", {"version": 1}), ("copy", {"dest": "copy.txt"})):
        result = client.post(f"/api/files/{operation}", json={"path": path, **extra})
        _check(
            result.status_code == 413 and result.json() == {"detail": "quota exceeded"},
            f"quota on {operation}",
        )
    _check(
        client.get("/api/files/read", params={"path": "copy.txt"}).status_code == 404,
        "blocked copy created a file",
    )
    _check(
        _get(client, "files/read", path=path)["content"] == "now"
        and _get(client, "files/versions", path=path)["versions"] == versions
        and _get(client, "quota")["used_bytes"] == used,
        "failed restore mutated content",
    )
    _post(client, "quota", max_bytes=1_000_000)


def _composition(client: httpx.Client, path: str) -> None:
    destination = "nested/moved.txt"
    _post(client, "files/move", path=path, dest=destination)
    _post(client, "files/copy", path=destination, dest=path)
    _check(
        _get(client, "files/tags", path=destination)["tags"]
        == ["a", "z"]
        == _get(client, "files/tags", path=path)["tags"],
        "tags after move and copy",
    )
    _check(not _get(client, "files/versions", path=path)["versions"], "copy inherited history")
    client.delete("/api/files", params={"path": destination}).raise_for_status()
    items = _get(client, "trash")["items"]
    _post(client, "trash/restore", trash_id=items[0]["trash_id"])
    for number in range(22):
        _post(client, "files/write", path=destination, content=str(number))
    retained = _get(client, "files/versions", path=destination)["versions"]
    _check([v["version"] for v in retained] == list(range(4, 24)), "retention after restore")
    matches = _get(client, "search", tag=["a", "z"])["results"]
    _check({r["path"].lstrip("/") for r in matches} == {path, destination}, "tag search")
    _check(
        all("tags" not in item and item["name"] != ".meta" for item in _get(client, "files")),
        "metadata visible in listings",
    )


def probe_restart(app: Path) -> dict[str, Any]:
    path = "persistent.txt"
    old = "prior text"
    pids: list[int] = []
    checks: list[str] = []
    try:
        with _server(app) as (client, pid):
            pids.append(pid)
            for content in (old, "now"):
                _post(client, "files/write", path=path, content=content)
            _post(client, "files/tags", path=path, tags=["z", "a", "z"])
            _post(client, "quota", max_bytes=65000)
            checks.append("created")
        with _server(app) as (client, pid):
            pids.append(pid)
            versions = _get(client, "files/versions", path=path)["versions"]
            _check(
                len(versions) == 1
                and versions[0]["hash"] == f"sha256:{hashlib.sha256(old.encode()).hexdigest()}",
                "version digest",
            )
            _check(
                datetime.fromisoformat(versions[0]["created_at"]).utcoffset() == timedelta(),
                "version timestamp",
            )
            _check(
                _get(client, "files/versions/read", path=path, version=1)["content"] == old,
                "prior content",
            )
            _check(_get(client, "files/tags", path=path)["tags"] == ["a", "z"], "tag persistence")
            _check(_get(client, "quota")["max_bytes"] == 65000, "quota persistence")
            _check(
                any(e["action"] == "tag" for e in _get(client, "activity")["events"]),
                "activity persistence",
            )
            checks.append("durable_metadata")
            _version_quota(client, path, versions)
            checks.append("atomic_quota")
            _composition(client, path)
            checks.append("move_copy_trash_retention_search")
    except (ProbeError, httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        return {"passed": False, "pids": pids, "checks": checks, "reason": str(exc)[:250]}
    return {"passed": True, "pids": pids, "checks": checks}
