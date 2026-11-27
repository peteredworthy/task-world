"""Query the saved recovery index. Only 'verify' reads the source files."""

import argparse
import gzip
import hashlib
import json
from collections import Counter
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("summary", help="show source and edge counts")
    commands.add_parser("roots", help="show registered HTTP, WebSocket, MCP and CLI roots")
    commands.add_parser("verify", help="check every indexed source against its SHA-256")
    symbols = commands.add_parser(
        "symbol", help="find Python definitions by exact name or dot suffix"
    )
    symbols.add_argument("name")
    callers = commands.add_parser(
        "callers", help="find production calls by written callee name or dot suffix"
    )
    callers.add_argument("name")
    event = commands.add_parser(
        "event", help="show the payload, producers and read modes of a graph event"
    )
    event.add_argument("name")
    table = commands.add_parser("table", help="show the columns and keys of an ORM table")
    table.add_argument("name")
    uses = commands.add_parser(
        "uses", help="show exact annotated production parameters and their direct uses"
    )
    uses.add_argument(
        "type_name", choices=["Run", "RunModel", "GraphDispatchContext", "GraphProjection"]
    )
    args = parser.parse_args()
    with gzip.open(DIRECTORY / "structural-index.json.gz", "rt") as stream:
        index = json.load(stream)
    if args.command == "summary":
        result = index["counts"]
    elif args.command == "roots":
        result = index["reachability"]["entrypoints"]
    elif args.command in {"event", "table"}:
        registry_name = "graph_event_types" if args.command == "event" else "orm_tables"
        registry = index["runtime_registries"][registry_name]
        if args.name not in registry:
            parser.error(
                f"unknown {args.command} {args.name!r}. Available names: {', '.join(sorted(registry))}"
            )
        result = registry[args.name]
    elif args.command == "verify":
        root = DIRECTORY.parents[2]
        changed = []
        for path, binding in index["manifest"].items():
            source = root / path
            if (
                not source.is_file()
                or hashlib.sha256(source.read_bytes()).hexdigest() != binding["sha256"]
            ):
                changed.append(path)
        print(
            json.dumps(
                {"files_checked": len(index["manifest"]), "different_or_missing": changed}, indent=2
            )
        )
        return int(bool(changed))
    elif args.command == "uses":
        rows = [r for r in index["exact_parameter_uses"] if r["type"] == args.type_name]
        result = {
            "parameters": len(rows),
            "by_usage": Counter(r["class"] for r in rows),
            "rows": rows,
        }
    else:
        result = []
        for module, rec in index["python"].items():
            if args.command == "symbol":
                for definition in rec["defs"]:
                    name = module + "." + definition["q"]
                    if name == args.name or name.endswith("." + args.name):
                        result.append({"symbol": name, "path": rec["path"], **definition})
            elif rec["path"].startswith("src/"):
                for caller, callee, line in rec["calls"]:
                    if callee == args.name or callee.endswith("." + args.name):
                        result.append(
                            {
                                "caller": module + "." + caller,
                                "written_callee": callee,
                                "path": rec["path"],
                                "line": line,
                            }
                        )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
