"""Regression tests for graceful memory shutdown handling."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from src.memory.context import MemoryContext
from src.memory.manager import BaseMemoryManager


class _DummyMemoryManager(BaseMemoryManager):
    @property
    def mode_name(self) -> str:
        return "dummy"

    def prepare_context(self, user_input: str) -> MemoryContext:  # noqa: ARG002
        return MemoryContext()

    def update(
        self,
        user_input: str,  # noqa: ARG002
        ai_response: str,  # noqa: ARG002
        agent_messages: list[object] | None = None,  # noqa: ARG002
    ) -> None:
        return None


def _make_manager() -> _DummyMemoryManager:
    return _DummyMemoryManager(
        store=SimpleNamespace(base_path=None),
        session_id="session-1",
    )


def test_shutdown_calls_save_when_background_is_idle():
    manager = _make_manager()
    manager.save = MagicMock()

    manager.shutdown()

    manager.save.assert_called_once_with()
    assert manager._bg_future is None


def test_shutdown_suppresses_keyboard_interrupt_from_save():
    manager = _make_manager()
    manager.save = MagicMock(side_effect=KeyboardInterrupt)

    manager.shutdown()

    manager.save.assert_called_once_with()
    assert manager._bg_future is None


def test_shutdown_suppresses_system_exit_from_save():
    manager = _make_manager()
    manager.save = MagicMock(side_effect=SystemExit)

    manager.shutdown()

    manager.save.assert_called_once_with()
    assert manager._bg_future is None


def test_shutdown_suppresses_os_error_from_save():
    """Real-world exception: disk-full or permission errors during save."""
    manager = _make_manager()
    manager.save = MagicMock(side_effect=OSError("No space left on device"))

    manager.shutdown()

    manager.save.assert_called_once_with()
    assert manager._bg_future is None


def test_shutdown_suppresses_permission_error_from_save():
    """Real-world exception: permission denied during save."""
    manager = _make_manager()
    manager.save = MagicMock(side_effect=PermissionError("Permission denied"))

    manager.shutdown()

    manager.save.assert_called_once_with()
    assert manager._bg_future is None


def test_shutdown_skips_save_when_background_job_is_still_running():
    manager = _make_manager()
    manager.save = MagicMock()
    manager.save_messages_only = MagicMock()
    manager._save_hybrid_meta = MagicMock()
    manager._save_mode_meta = MagicMock()
    manager._save_tier_cache = MagicMock()
    bg_future = MagicMock()
    bg_future.running.return_value = True
    bg_future.done.return_value = False
    manager._bg_future = bg_future

    manager.shutdown()

    manager.save.assert_not_called()
    manager.save_messages_only.assert_called_once_with()
    manager._save_hybrid_meta.assert_called_once_with(block=False)
    manager._save_mode_meta.assert_called_once_with()
    manager._save_tier_cache.assert_called_once_with(block=False)
    bg_future.cancel.assert_called_once_with()
    assert manager._bg_future is None
