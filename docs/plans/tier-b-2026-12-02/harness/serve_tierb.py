"""An isolated Orchestrator for tier B: its own port, database, repos and worktrees.

TIERB_ROOT holds orchestrator.db (journal beside it), repos/ and worktrees/.
TIERB_CODE is the checkout whose routines/ are served. Auth stays off, as
scripts/serve.py serves it.
"""

import os
from pathlib import Path

from orchestrator.api.app import create_app
from orchestrator.config import GlobalConfig
from orchestrator.config.enums import RoutineSource

root = Path(os.environ["TIERB_ROOT"])
code = Path(os.environ["TIERB_CODE"])
port = int(os.environ["TIERB_PORT"])
os.environ.setdefault("LOG_AUTO_CONFIG", "false")

app = create_app(
    db_path=str(root / "orchestrator.db"),
    routine_dirs=[(code / "routines", RoutineSource.LOCAL)],
    auth_disabled=True,
    global_config=GlobalConfig.model_validate(
        {
            "server": {"port": port},
            "paths": {"repos_dir": str(root / "repos"), "worktrees_dir": str(root / "worktrees")},
        }
    ),
    artifact_project_root=root,
)
