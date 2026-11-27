"""Run the five frozen cases through HTTP APIs without model transport."""

import argparse
import asyncio
from pathlib import Path

from orchestrator.graph_runtime import run_frozen_evaluation_api_probe


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    args = parser.parse_args()
    result = await run_frozen_evaluation_api_probe(args.workspace)
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
