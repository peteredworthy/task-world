import asyncio
import json
from openhands.sdk.mcp import create_mcp_tools
from orchestrator.graph_runtime import GraphMcpExecutionRegistry, build_graph_mcp_server
from orchestrator.runners import _build_openhands_mcp_config
from tests.integration.test_graph_decision_runtime import _listening_graph_mcp


async def accept(payload):
    return "accepted"


async def main():
    registry = GraphMcpExecutionRegistry()
    mcp = build_graph_mcp_server(accept, None, allowed_tools=["submit_graph_patch"])
    registry.register("sdk-probe", mcp.sse_app(mount_path="/"))
    async with _listening_graph_mcp(registry) as base:
        url = base + "/mcp-graph/sdk-probe/sse"
        config = _build_openhands_mcp_config([], ["submit_graph_patch"], graph_mcp_url=url)
        assert config["mcpServers"]["orchestrator-graph-exec"]["url"] == url

        def consume():
            with create_mcp_tools(config, timeout=10) as client:
                names = [tool.name for tool in client.tools]
                assert len(names) == 1 and names[0].endswith("submit_graph_patch"), names
                rejected = client.call_async_from_sync(
                    client.call_tool_mcp, name="graph_grade", arguments={}, timeout=10
                )
                assert rejected.isError
                return names

        names = await asyncio.to_thread(consume)
        print(
            json.dumps(
                {
                    "runner": "openhands_local",
                    "configured_url": url,
                    "nondefault_port": True,
                    "sdk_connected": True,
                    "scoped_tools": names,
                    "undeclared_tool_rejected": True,
                    "model_calls": 0,
                }
            )
        )


asyncio.run(main())
