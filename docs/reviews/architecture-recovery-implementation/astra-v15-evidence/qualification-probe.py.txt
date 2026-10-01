import asyncio
import json
import tempfile
from pathlib import Path
from httpx import AsyncClient, ASGITransport
from orchestrator.api import create_app
from orchestrator.config import GlobalConfig, PathsConfig
from orchestrator.db import (
    init_db,
    ReliablePlanQualificationRepository,
    ReliablePlanQualificationReferenceError,
)
from tests.integration.conftest import _init_repo
from tests.integration.test_reliable_plan_product_path_qualification import (
    test_run_api_consumes_server_qualification_once_and_rejects_forgery,
)


class RecordingClient(AsyncClient):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.proof = []

    async def post(self, url, **kwargs):
        r = await super().post(url, **kwargs)
        self.proof.append(
            {
                "url": url,
                "status": r.status_code,
                "detail": r.json().get("detail"),
                "reference": kwargs.get("json", {}).get("reliable_plan_qualification_reference"),
            }
        )
        return r


async def main():
    root = Path(tempfile.mkdtemp(prefix="qualification-route-proof-"))
    repos = root / "repos"
    repos.mkdir()
    repo = repos / "proof"
    repo.mkdir()
    _init_repo(repo)
    app = create_app(
        db_path=str(root / "proof.db"),
        global_config=GlobalConfig(
            paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(root / "worktrees"))
        ),
    )
    await init_db(app.state.engine)
    async with RecordingClient(transport=ASGITransport(app=app), base_url="http://proof") as c:
        await test_run_api_consumes_server_qualification_once_and_rejects_forgery(
            (c, None, repos, root / "worktrees", app), repo
        )
        consumed = next(p for p in c.proof if p["status"] == 409)
        assert "consumed" not in consumed["detail"]
        causes = []
        async with app.state.session_factory() as s:
            repository = ReliablePlanQualificationRepository(s)
            for operation in ["consume", "require_bound"]:
                try:
                    await getattr(repository, operation)("rpq_missing", "unbound-run")
                except ReliablePlanQualificationReferenceError as e:
                    causes.append({"operation": operation, "cause": e.cause, "message": str(e)})
            await repository.issue("rpq_fresh", {})
            try:
                await repository.require_bound("rpq_fresh", "wrong-run")
            except ReliablePlanQualificationReferenceError as e:
                causes.append(
                    {"operation": "require_bound_existing", "cause": e.cause, "message": str(e)}
                )
        assert [p["cause"] for p in causes] == ["unknown", "unbound", "unbound"]
        print(json.dumps({"route": c.proof, "repository": causes}, indent=2))
    await app.state.engine.dispose()


asyncio.run(main())
