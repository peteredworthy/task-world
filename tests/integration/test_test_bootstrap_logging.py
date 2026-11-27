"""Optional SDK collection must preserve the test host's logging configuration."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

import pytest


pytestmark = pytest.mark.graph_qualification


async def test_bootstrap_keeps_configured_logging_when_graph_collection_loads_sdk(
    tmp_path: Path,
) -> None:
    worktree = Path(__file__).resolve().parents[2]
    probe = r"""
import importlib
import json
import logging
import os
from pathlib import Path
import sys

worktree = Path(sys.argv[1])
sys.path.insert(0, str(worktree))
sys.path.insert(0, str(worktree / "src"))
configured = {"": logging.WARNING, "sqlalchemy": logging.WARNING,
              "sqlalchemy.engine.Engine": logging.ERROR, "qualification.probe": logging.CRITICAL}
for name, level in configured.items():
    logging.getLogger(name).setLevel(level)
before = {name: logging.getLogger(name).level for name in configured}
seen = []
class ObservedLogHandler(logging.Handler):
    def emit(self, record):
        if record.name == "sqlalchemy" and record.getMessage().startswith("bootstrap-proof-"):
            seen.append([record.levelno, record.getMessage()])
handler = ObservedLogHandler()
logging.getLogger().addHandler(handler)
importlib.import_module("tests.conftest")
importlib.import_module("tests.integration.test_native_work_result_inspection")
importlib.import_module("tests.unit.test_graph_process_ownership")
after = {name: logging.getLogger(name).level for name in configured}
logging.getLogger("sqlalchemy").warning("bootstrap-proof-warning")
logging.getLogger("sqlalchemy").error("bootstrap-proof-error")
result = {"before": before, "after": after, "warning_error_records": seen,
          "sdk_logger_loaded": "openhands.sdk.logger.logger" in sys.modules,
          "sdk_auto_config_enabled": getattr(sys.modules.get("openhands.sdk.logger.logger"), "ENV_AUTO_CONFIG", None),
          "auto_config_after_bootstrap": os.environ.get("LOG_AUTO_CONFIG")}
Path(sys.argv[2]).write_text(json.dumps(result, indent=2) + "\n")
print(json.dumps(result))
"""
    evidence_path = tmp_path / "logging-bootstrap.json"
    environment = {**os.environ, "LOG_AUTO_CONFIG": "true", "LOG_LEVEL": "INFO"}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        probe,
        str(worktree),
        str(evidence_path),
        cwd=worktree,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    assert process.returncode == 0, stderr.decode("utf-8", errors="replace")
    result = json.loads(stdout.decode("utf-8"))
    assert result["sdk_logger_loaded"] is True
    assert result["sdk_auto_config_enabled"] is False
    assert result["after"] == result["before"], (
        "Collecting graph tests must not let an optional SDK rewrite configured host logger levels."
    )
    assert result["auto_config_after_bootstrap"] == "false"
    assert result["warning_error_records"] == [
        [30, "bootstrap-proof-warning"],
        [40, "bootstrap-proof-error"],
    ]
