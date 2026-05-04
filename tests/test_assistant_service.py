"""Tests for AssistantService system prompt resolution and executor lifecycle."""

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


class TestExecutorLifecycle:
    """Regression tests for ThreadPoolExecutor cleanup on __init__ failure."""

    @staticmethod
    def _make_config() -> MagicMock:
        cfg = MagicMock()
        cfg.services = {
            "assistant": {
                "knowledge": {"enabled": False},
                "guardrails": {},
            }
        }
        cfg.data_dir = "data"
        return cfg

    def test_executor_shutdown_on_init_failure(self, monkeypatch):
        """When __init__ raises after the executor is created, the executor is shut down."""
        mock_executor = MagicMock()

        # Make _discover_channels raise to trigger a post-executor failure
        def _raise(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated init failure")

        monkeypatch.setattr(AssistantService, "_discover_channels", _raise)

        with patch("src.assistant.service.ThreadPoolExecutor", return_value=mock_executor):
            with pytest.raises(RuntimeError, match="simulated init failure"):
                AssistantService(
                    config=self._make_config(),
                    llm=MagicMock(),
                    registry=MagicMock(),
                    system_prompt="",
                    available_tools={},
                    active_tools=[],
                    agent_runner=MagicMock(),
                )

        mock_executor.shutdown.assert_called_once_with(wait=False)

    def test_executor_not_leaked_when_discover_channels_fails(self, monkeypatch):
        """Regression: executor pool is shut down even when channel discovery fails."""
        mock_executor = MagicMock()

        def _raise(*_args: object, **_kwargs: object) -> None:
            raise ValueError("channel discovery failed")

        monkeypatch.setattr(AssistantService, "_discover_channels", _raise)

        with patch("src.assistant.service.ThreadPoolExecutor", return_value=mock_executor):
            with pytest.raises(ValueError, match="channel discovery failed"):
                AssistantService(
                    config=self._make_config(),
                    llm=MagicMock(),
                    registry=MagicMock(),
                    system_prompt="",
                    available_tools={},
                    active_tools=[],
                    agent_runner=MagicMock(),
                )

        mock_executor.shutdown.assert_called_once_with(wait=False)
