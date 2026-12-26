"""Tests for OpenHands agent tool filtering and MCP config."""

import os
from typing import Any

import pytest

from orchestrator import runners
from orchestrator.config.models import MCPServerConfig
from orchestrator.runners.mcp_scope import (
    BUILDER_WORKFLOW_MCP_TOOLS,
    RECOVERY_WORKFLOW_MCP_TOOLS,
    VERIFIER_WORKFLOW_MCP_TOOLS,
)

# Reading an OpenHands name from runners loads the SDK, which takes over a second.
# Do it while a test runs, not on import, and keep those tests on one worker.
pytestmark = pytest.mark.xdist_group("openhands-sdk")


def _build_openhands_mcp_config(*args: Any, **kwargs: Any) -> Any:
    return runners._build_openhands_mcp_config(*args, **kwargs)


def _scoped_orchestrator_url(*tool_names: str, is_verifier: bool = False) -> str:
    workflow_tools = VERIFIER_WORKFLOW_MCP_TOOLS if is_verifier else BUILDER_WORKFLOW_MCP_TOOLS
    scoped_tools = ",".join(sorted(workflow_tools | set(tool_names)))
    return f"http://localhost:8000/mcp-scoped/{scoped_tools}/sse"


class TestOpenHandsMCPConfig:
    """Tests for MCP config conversion to OpenHands format."""

    def test_url_transport(self) -> None:
        """Test URL transport with MCP server config."""
        mcp = MCPServerConfig(name="remote", url="https://mcp.example.com")
        config = _build_openhands_mcp_config([mcp])
        assert config is not None
        assert "mcpServers" in config
        assert "remote" in config["mcpServers"]
        assert config["mcpServers"]["remote"]["url"] == "https://mcp.example.com"

    def test_stdio_transport(self) -> None:
        """Test stdio transport with command and args."""
        mcp = MCPServerConfig(name="local", command="ctx7", args=["--verbose"], cwd="worktree")
        config = _build_openhands_mcp_config([mcp], working_dir="/tmp/work")
        assert config is not None
        assert "mcpServers" in config
        assert "local" in config["mcpServers"]
        assert config["mcpServers"]["local"]["command"] == "ctx7"
        assert config["mcpServers"]["local"]["args"] == ["--verbose"]
        assert config["mcpServers"]["local"]["cwd"] == "/tmp/work"

    def test_stdio_transport_no_args(self) -> None:
        """Test stdio transport without args."""
        mcp = MCPServerConfig(name="local", command="ctx7")
        config = _build_openhands_mcp_config([mcp])
        assert config is not None
        assert config["mcpServers"]["local"]["command"] == "ctx7"
        assert "args" not in config["mcpServers"]["local"]

    def test_none_input_returns_none(self) -> None:
        """Test that None input returns None."""
        config = _build_openhands_mcp_config(None)
        assert config is None

    def test_empty_list_returns_none(self) -> None:
        """Test that empty list returns None."""
        config = _build_openhands_mcp_config([])
        assert config is None

    def test_multiple_servers(self) -> None:
        """Test multiple MCP servers in single config."""
        servers = [
            MCPServerConfig(name="a", url="https://a.com"),
            MCPServerConfig(name="b", command="b-cmd"),
        ]
        config = _build_openhands_mcp_config(servers)
        assert config is not None
        assert len(config["mcpServers"]) == 2
        assert "a" in config["mcpServers"]
        assert "b" in config["mcpServers"]
        assert config["mcpServers"]["a"]["url"] == "https://a.com"
        assert config["mcpServers"]["b"]["command"] == "b-cmd"

    def test_orchestrator_url_scoped_to_available_tools(self) -> None:
        """Orchestrator MCP URLs are scoped before being passed to OpenHands."""
        server = MCPServerConfig(name="orchestrator", url="http://localhost:8000/mcp/sse")
        config = _build_openhands_mcp_config(
            [server],
            available_tools=["orchestrator_wait_for_run"],
        )
        assert config is not None
        assert config["mcpServers"]["orchestrator"]["url"] == _scoped_orchestrator_url(
            "orchestrator_wait_for_run"
        )

    def test_orchestrator_url_verifier_scoped_to_verifier_tools(self) -> None:
        """Verifier MCP URLs use the verifier workflow tools."""
        server = MCPServerConfig(name="orchestrator", url="http://localhost:8000/mcp/sse")
        config = _build_openhands_mcp_config([server], is_verifier=True)

        assert config is not None
        url = config["mcpServers"]["orchestrator"]["url"]
        assert url == _scoped_orchestrator_url(is_verifier=True)
        assert "orchestrator_set_grade" in url
        assert "orchestrator_update_checklist" not in url
        assert "orchestrator_complete_recovery" not in url

    def test_verifier_cannot_reintroduce_recovery_tool_through_task_tools(self) -> None:
        server = MCPServerConfig(name="orchestrator", url="http://localhost:8000/mcp/sse")
        config = _build_openhands_mcp_config(
            [server],
            available_tools=["orchestrator_complete_recovery"],
            is_verifier=True,
        )

        assert config is not None
        url = config["mcpServers"]["orchestrator"]["url"]
        assert "orchestrator_complete_recovery" not in url

    def test_orchestrator_url_recovery_scoped_to_recovery_tools(self) -> None:
        server = MCPServerConfig(name="orchestrator", url="http://localhost:8000/mcp/sse")
        config = _build_openhands_mcp_config([server], phase="recovering")
        assert config is not None
        scoped_tools = ",".join(sorted(RECOVERY_WORKFLOW_MCP_TOOLS))
        assert config["mcpServers"]["orchestrator"]["url"] == (
            f"http://localhost:8000/mcp-scoped/{scoped_tools}/sse"
        )

    def test_graph_execution_mcp_is_available_without_external_servers(self) -> None:
        config = _build_openhands_mcp_config(
            None,
            graph_mcp_url="http://localhost:8000/mcp-graph/token/sse",
        )
        assert config == {
            "mcpServers": {
                "orchestrator-graph-exec": {"url": "http://localhost:8000/mcp-graph/token/sse"}
            }
        }

    def test_graph_execution_removes_global_clarification_side_channel(self) -> None:
        server = MCPServerConfig(name="orchestrator", url="http://localhost:8000/mcp/sse")
        config = _build_openhands_mcp_config(
            [server],
            graph_mcp_url="http://localhost:8000/mcp-graph/token/sse",
        )
        assert config is not None
        assert (
            "orchestrator_request_clarification" not in config["mcpServers"]["orchestrator"]["url"]
        )
        assert "orchestrator-graph-exec" in config["mcpServers"]

    def test_env_variables(self) -> None:
        """Test environment variables are included in config."""
        mcp = MCPServerConfig(
            name="test", url="https://test.com", env={"VAR1": "value1", "VAR2": "value2"}
        )
        config = _build_openhands_mcp_config([mcp])
        assert config is not None
        assert config["mcpServers"]["test"]["env"] == {"VAR1": "value1", "VAR2": "value2"}

    def test_auth_token_from_env_var(self) -> None:
        """Test auth token resolved from environment variable."""
        # Set up environment variable
        os.environ["TEST_AUTH_TOKEN"] = "secret123"
        try:
            mcp = MCPServerConfig(
                name="secured", url="https://secure.com", auth_token_env="TEST_AUTH_TOKEN"
            )
            config = _build_openhands_mcp_config([mcp])
            assert config is not None
            assert config["mcpServers"]["secured"]["env"] == {"AUTH_TOKEN": "secret123"}
        finally:
            del os.environ["TEST_AUTH_TOKEN"]

    def test_auth_token_missing_env_var(self) -> None:
        """Test graceful handling when auth token env var is not set."""
        # Ensure the env var doesn't exist
        if "MISSING_TOKEN_VAR" in os.environ:
            del os.environ["MISSING_TOKEN_VAR"]

        mcp = MCPServerConfig(
            name="secured", url="https://secure.com", auth_token_env="MISSING_TOKEN_VAR"
        )
        config = _build_openhands_mcp_config([mcp])
        assert config is not None
        # Should not include AUTH_TOKEN if env var is missing
        assert "env" not in config["mcpServers"]["secured"] or "AUTH_TOKEN" not in config[
            "mcpServers"
        ]["secured"].get("env", {})

    def test_auth_token_with_existing_env(self) -> None:
        """Test auth token merged with existing env variables."""
        os.environ["MY_TOKEN"] = "token456"
        try:
            mcp = MCPServerConfig(
                name="merged",
                url="https://merged.com",
                env={"EXISTING_VAR": "existing_value"},
                auth_token_env="MY_TOKEN",
            )
            config = _build_openhands_mcp_config([mcp])
            assert config is not None
            env = config["mcpServers"]["merged"]["env"]
            assert env["EXISTING_VAR"] == "existing_value"
            assert env["AUTH_TOKEN"] == "token456"
        finally:
            del os.environ["MY_TOKEN"]

    def test_mcp_config_structure(self) -> None:
        """Test the full MCP config structure with all fields."""
        os.environ["SECURE_TOKEN"] = "secret789"
        try:
            servers = [
                MCPServerConfig(
                    name="api_server",
                    url="https://api.example.com",
                    env={"DEBUG": "true"},
                ),
                MCPServerConfig(
                    name="local_server",
                    command="start-server",
                    args=["--port", "8080"],
                    auth_token_env="SECURE_TOKEN",
                ),
            ]
            config = _build_openhands_mcp_config(servers)

            assert config is not None
            assert "mcpServers" in config

            # Check api_server
            assert config["mcpServers"]["api_server"]["url"] == "https://api.example.com"
            assert config["mcpServers"]["api_server"]["env"] == {"DEBUG": "true"}

            # Check local_server
            assert config["mcpServers"]["local_server"]["command"] == "start-server"
            assert config["mcpServers"]["local_server"]["args"] == ["--port", "8080"]
            assert config["mcpServers"]["local_server"]["env"]["AUTH_TOKEN"] == "secret789"
        finally:
            del os.environ["SECURE_TOKEN"]
