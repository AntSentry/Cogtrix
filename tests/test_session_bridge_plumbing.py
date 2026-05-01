"""Targeted session bridge regression tests."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.api.session_bridge import warm_session


@pytest.mark.asyncio
async def test_warm_session_threads_memory_manager_into_run_config() -> None:
    """warm_session should carry the live memory manager into AgentRunConfig."""
    record = SimpleNamespace(
        id="sess-bridge",
        user_id="user-1",
        name="Bridge test",
        config_json=json.dumps({"memory_mode": "conversation"}),
        token_counts_json=json.dumps({}),
        state="idle",
    )

    app_state = MagicMock()
    app_state.config = None
    app_state.tool_registry = None
    app_state.mcp_manager = MagicMock()
    app_state.mcp_manager.tools_ready = None

    mock_mm = MagicMock()
    mock_llm = MagicMock()

    with (
        patch("src.api.session_bridge._build_memory_manager", return_value=mock_mm),
        patch("src.api.session_bridge._build_llm", return_value=mock_llm),
    ):
        session = await warm_session(record, app_state)

    assert session.memory_manager is mock_mm
    assert session.run_config.memory_manager is mock_mm
