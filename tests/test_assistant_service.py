"""Tests for AssistantService shutdown behavior and system prompt resolution."""

import logging
from unittest.mock import MagicMock, patch

import pytest

from src.assistant.service import _ASSISTANT_SYSTEM_PROMPT, AssistantService


class TestBuildSystemPrompt:
    """Test the system prompt priority chain."""

    def test_cli_prompt_highest_priority(self):
        asst_cfg = {"system_prompt": "config prompt"}
        result = AssistantService._build_system_prompt(asst_cfg, "fallback", "cli prompt")
        assert result == "cli prompt"

    def test_inline_config_over_file_and_default(self, tmp_path):
        prompt_file = tmp_path / "prompt.txt"
        prompt_file.write_text("file prompt")
        asst_cfg = {
            "system_prompt": "inline prompt",
            "system_prompt_file": str(prompt_file),
        }
        result = AssistantService._build_system_prompt(asst_cfg, "fallback")
        assert result == "inline prompt"

    def test_file_config_over_default(self, tmp_path):
        prompt_file = tmp_path / "prompt.txt"
        prompt_file.write_text("file prompt content")
        asst_cfg = {"system_prompt_file": str(prompt_file)}
        result = AssistantService._build_system_prompt(asst_cfg, "fallback")
        assert result == "file prompt content"

    def test_file_config_missing_file_falls_to_default(self):
        asst_cfg = {"system_prompt_file": "/nonexistent/path/prompt.txt"}
        result = AssistantService._build_system_prompt(asst_cfg, "fallback")
        assert result == _ASSISTANT_SYSTEM_PROMPT

    def test_file_config_empty_file_falls_to_default(self, tmp_path):
        prompt_file = tmp_path / "empty.txt"
        prompt_file.write_text("   ")
        asst_cfg = {"system_prompt_file": str(prompt_file)}
        result = AssistantService._build_system_prompt(asst_cfg, "fallback")
        assert result == _ASSISTANT_SYSTEM_PROMPT

    def test_default_prompt_when_nothing_configured(self):
        result = AssistantService._build_system_prompt({}, "fallback")
        assert result == _ASSISTANT_SYSTEM_PROMPT

    def test_default_prompt_mentions_slack_status_dedup(self):
        assert "Before posting a recurring status update to Slack" in _ASSISTANT_SYSTEM_PROMPT

    def test_cli_prompt_overrides_everything(self, tmp_path):
        prompt_file = tmp_path / "prompt.txt"
        prompt_file.write_text("file prompt")
        asst_cfg = {
            "system_prompt": "inline prompt",
            "system_prompt_file": str(prompt_file),
        }
        result = AssistantService._build_system_prompt(asst_cfg, "fallback", "cli wins")
        assert result == "cli wins"


# ── Tests: Shutdown behavior (Issue #904) ──────────────────────────────────────


class TestShutdownBehavior:
    """Test that shutdown properly handles exceptions and sets stop event."""

    @pytest.fixture
    def mock_config(self):
        cfg = MagicMock()
        cfg.services = {"assistant": {"channels": {}}}
        cfg.data_dir = "data"
        return cfg

    @pytest.fixture
    def mock_llm(self):
        return MagicMock()

    @pytest.fixture
    def mock_registry(self):
        return MagicMock()

    @pytest.fixture
    def mock_available_tools(self):
        return {}

    @pytest.fixture
    def mock_active_tools(self):
        return []

    @pytest.fixture
    def service(
        self, mock_config, mock_llm, mock_registry, mock_available_tools, mock_active_tools
    ):
        """Create a minimal AssistantService for testing shutdown."""
        # We need to mock most dependencies since creating a full service is complex
        with patch.object(AssistantService, "__init__", lambda *args, **kwargs: None):
            svc = AssistantService.__new__(AssistantService)
            svc._config = mock_config
            svc._poller = MagicMock()
            svc._scheduler = MagicMock()
            svc._deferral_mgr = None
            svc._campaign_mgr = None
            svc._executor = MagicMock()
            svc._session_mgr = MagicMock()
            svc._knowledge_store = None
            svc._stop_event = MagicMock()
            svc._shutting_down = False
            return svc

    def test_shutdown_sets_stop_event_on_success(self, service):
        """Shutdown sets _stop_event even when all operations succeed."""
        service._handle_shutdown(0, None)
        assert service._stop_event.set.called

    def test_shutdown_sets_stop_event_when_scheduler_save_fails(self, service):
        """Shutdown sets _stop_event even when scheduler.save() raises an exception."""
        service._scheduler.stop.side_effect = Exception("Disk full")
        service._handle_shutdown(0, None)
        assert service._stop_event.set.called

    def test_shutdown_sets_stop_event_when_session_save_fails(self, service):
        """Shutdown sets _stop_event even when session_mgr.save_all() raises."""
        service._session_mgr.save_all.side_effect = OSError("I/O error")
        service._handle_shutdown(0, None)
        assert service._stop_event.set.called

    def test_shutdown_continues_after_deferral_save_failure(self, service):
        """Shutdown continues to downstream operations after deferral save fails."""
        service._deferral_mgr = MagicMock()
        service._deferral_mgr.stop.side_effect = Exception("Deferral error")
        service._handle_shutdown(0, None)
        # If we got here without raising, shutdown continued properly
        assert service._stop_event.set.called

    def test_shutdown_logs_errors_during_subsystem_stops(self, service, caplog):
        """Shutdown logs errors when subsystem operations fail."""
        service._scheduler.stop.side_effect = ValueError("Invalid state")
        with caplog.at_level(logging.ERROR):
            service._handle_shutdown(0, None)
        assert "Failed to stop/schedule" in caplog.text
        assert "Invalid state" in caplog.text

    def test_shutdown_does_not_double_stop(self, service):
        """Calling _handle_shutdown twice doesn't cause issues."""
        service._shutting_down = False
        service._handle_shutdown(0, None)
        first_call_time = service._stop_event.set.call_count
        # Second call should return early due to _shutting_down check
        service._handle_shutdown(0, None)
        assert service._stop_event.set.call_count == first_call_time
