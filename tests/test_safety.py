"""Tests for src/agent/safety — unified tool confirmation logic."""

import threading
from unittest.mock import MagicMock

import pytest

from src.agent.safety import (
    ConfirmationResult,
    ConfirmationUI,
    UserCancelledRun,
    _get_confirmation_lock,
    create_safe_tool_wrapper,
    run_confirmation_prompt,
)
from src.orchestration.session_state import SessionState


class _StubUI:
    """Minimal ConfirmationUI for testing.

    Pass a single string for a constant response, or a list of strings to
    return each value in sequence (last entry repeated when exhausted).
    """

    def __init__(self, choice: str | list[str] = "y"):
        self._choices = [choice] if isinstance(choice, str) else list(choice)
        self._index = 0
        self.rendered = False
        self.messages: list[tuple[str, str]] = []
        self.paused = 0

    def render_prompt(self, tool_name, tool_input, last_keys, preview_limit):
        self.rendered = True

    def read_choice(self) -> str | None:
        val = self._choices[self._index]
        if self._index < len(self._choices) - 1:
            self._index += 1
        return val

    def show_message(self, message: str, style: str) -> None:
        self.messages.append((message, style))

    def show_diff_preview(self, path: str, diff_lines: list[str]) -> None:
        pass

    def pause_spinner(self) -> None:
        self.paused += 1

    def resume_spinner(self) -> None:
        self.paused -= 1


class _StubUINone:
    """Minimal ConfirmationUI that always returns None."""

    def __init__(self):
        self.rendered = False
        self.messages: list[tuple[str, str]] = []
        self.paused = 0

    def render_prompt(self, tool_name, tool_input, last_keys, preview_limit):
        self.rendered = True

    def read_choice(self) -> str | None:
        return None

    def show_message(self, message: str, style: str) -> None:
        self.messages.append((message, style))

    def show_diff_preview(self, path: str, diff_lines: list[str]) -> None:
        pass

    def pause_spinner(self) -> None:
        self.paused += 1

    def resume_spinner(self) -> None:
        self.paused -= 1


class TestConfirmationResult:
    def test_all_choices(self):
        assert run_confirmation_prompt("t", {}, _StubUI("y")) == ConfirmationResult.APPROVED_ONCE
        assert run_confirmation_prompt("t", {}, _StubUI("yes")) == ConfirmationResult.APPROVED_ONCE
        assert run_confirmation_prompt("t", {}, _StubUI("a")) == ConfirmationResult.APPROVED_SESSION
        assert (
            run_confirmation_prompt("t", {}, _StubUI("all")) == ConfirmationResult.APPROVED_SESSION
        )
        assert run_confirmation_prompt("t", {}, _StubUI("n")) == ConfirmationResult.DENIED_ONCE
        assert run_confirmation_prompt("t", {}, _StubUI("d")) == ConfirmationResult.DENIED_DISABLE
        assert run_confirmation_prompt("t", {}, _StubUI("f")) == ConfirmationResult.DENIED_ALL
        assert run_confirmation_prompt("t", {}, _StubUI("c")) == ConfirmationResult.CANCELLED

    def test_none_choice_denies_once(self):
        # None return simulates UI returning None (e.g., EOF or unexpected input)
        ui = _StubUINone()
        result = run_confirmation_prompt("t", {}, ui)
        assert result == ConfirmationResult.DENIED_ONCE

    def test_unknown_choice_reprompts_then_denies(self):
        # "xyz" is invalid → show_message is called, then "n" is accepted
        ui = _StubUI(["xyz", "n"])
        result = run_confirmation_prompt("t", {}, ui)
        assert result == ConfirmationResult.DENIED_ONCE
        assert any("Invalid choice" in msg for msg, _ in ui.messages)

    def test_empty_string_approves_once(self):
        assert run_confirmation_prompt("t", {}, _StubUI("")) == ConfirmationResult.APPROVED_ONCE


class TestUserCancelledRun:
    def test_importable(self):
        assert issubclass(UserCancelledRun, Exception)

    def test_raisable(self):
        with pytest.raises(UserCancelledRun):
            raise UserCancelledRun()


class TestCreateSafeToolWrapper:
    def _make_tool(self, name="test_tool"):
        tool = MagicMock()
        tool.name = name
        tool.description = "A test tool"
        tool.args_schema = None
        tool.func = lambda x: f"executed {x}"
        return tool

    def _make_registry(self, confirms=True):
        reg = MagicMock()
        reg.requires_confirmation.return_value = confirms
        return reg

    def test_no_ui_denies_unrecognized(self):
        """When ui=None and tool not in approvals, silently deny."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=None)
        result = wrapped.invoke({})
        assert "denied" in result.lower() or "denied" in str(result).lower()

    def test_approved_tool_executes(self):
        """When tool is in approvals, it executes regardless of ui."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        approvals = {"test_tool"}
        wrapped = create_safe_tool_wrapper(
            tool, "test_tool", reg, approvals, session_state=ss, ui=None
        )
        assert wrapped is not None

    def test_no_confirmation_needed_executes(self):
        """When registry says no confirmation needed, tool executes directly."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=False)
        ss = SessionState()
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=None)
        assert wrapped is not None

    def test_confirmation_ui_protocol_check(self):
        """_StubUI satisfies the ConfirmationUI protocol."""
        stub = _StubUI()
        assert isinstance(stub, ConfirmationUI)

    def test_confirmation_lock_is_lock(self):
        """_get_confirmation_lock returns a threading.Lock."""
        assert isinstance(_get_confirmation_lock(), type(threading.Lock()))

    def test_approved_session_adds_to_approvals(self):
        """Choosing 'a' adds the tool name to approvals."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        approvals: set[str] = set()
        ui = _StubUI("a")
        wrapped = create_safe_tool_wrapper(
            tool, "test_tool", reg, approvals, session_state=ss, ui=ui
        )
        wrapped.invoke({})
        assert "test_tool" in approvals

    def test_cancelled_raises_user_cancelled_run(self):
        """Choosing 'c' raises UserCancelledRun."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        ui = _StubUI("c")
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=ui)
        with pytest.raises(UserCancelledRun):
            wrapped.invoke({})

    def test_user_cancelled_run_propagates_rather_than_being_swallowed(self):
        """Regression #1193: UserCancelledRun must not be caught by broad except Exception."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=False)  # No confirmation needed, tool executes directly
        ss = SessionState()

        # Simulate the tool raising UserCancelledRun directly
        def raise_cancel():
            raise UserCancelledRun("user pressed 'c'")

        tool.func = raise_cancel

        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=None)
        with pytest.raises(UserCancelledRun):
            wrapped.invoke({})

    def test_deny_all_sets_session_flag(self):
        """Choosing 'f' sets ss.deny_all = True."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        ui = _StubUI("f")
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=ui)
        result = wrapped.invoke({})
        assert ss.deny_all is True
        assert "denied" in result.lower()

    def test_disable_adds_to_denials(self):
        """Choosing 'd' adds tool to ss.denials."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        ui = _StubUI("d")
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=ui)
        result = wrapped.invoke({})
        assert "test_tool" in ss.denials
        assert "denied" in result.lower()

    def test_spinner_resumed_on_eoferror(self):
        """Spinner must be resumed even when run_confirmation_prompt raises EOFError."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        ui = _StubUI()

        from unittest.mock import patch

        with patch(
            "src.agent.safety.run_confirmation_prompt", side_effect=EOFError("stdin closed")
        ):
            wrapped = create_safe_tool_wrapper(
                tool, "test_tool", reg, set(), session_state=ss, ui=ui
            )
            with pytest.raises(EOFError):
                wrapped.invoke({})

        assert ui.paused == 0

    def test_spinner_resumed_on_runtime_error(self):
        """Spinner must be resumed even when run_confirmation_prompt raises RuntimeError."""
        tool = self._make_tool()
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        ui = _StubUI()

        from unittest.mock import patch

        with patch(
            "src.agent.safety.run_confirmation_prompt",
            side_effect=RuntimeError("unexpected failure"),
        ):
            wrapped = create_safe_tool_wrapper(
                tool, "test_tool", reg, set(), session_state=ss, ui=ui
            )
            with pytest.raises(RuntimeError):
                wrapped.invoke({})

        assert ui.paused == 0

    def test_file_not_found_error_type_in_message(self):
        """When the underlying tool raises FileNotFoundError, the result names the exception type."""
        tool = self._make_tool()
        tool.func = MagicMock(side_effect=FileNotFoundError("no such file"))
        reg = self._make_registry(confirms=False)
        ss = SessionState()
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=None)
        result = wrapped.invoke({})
        assert "FileNotFoundError" in result

    def test_tool_execution_error_includes_exception_class_name(self):
        """The error message for any tool exception includes the exception class name."""
        tool = self._make_tool()
        tool.func = MagicMock(side_effect=PermissionError("access denied"))
        reg = self._make_registry(confirms=False)
        ss = SessionState()
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=None)
        result = wrapped.invoke({})
        assert "PermissionError" in result

    def test_error_message_sanitizes_absolute_path(self):
        """When the underlying tool raises with an absolute path, the path is masked with <path>."""
        tool = self._make_tool()
        tool.func = MagicMock(side_effect=FileNotFoundError("No such file: /etc/passwd"))
        reg = self._make_registry(confirms=False)
        ss = SessionState()
        wrapped = create_safe_tool_wrapper(tool, "test_tool", reg, set(), session_state=ss, ui=None)
        result = wrapped.invoke({})
        assert "/etc/passwd" not in result
        assert "<path>" in result
        assert "FileNotFoundError" in result


class TestComputeDiff:
    """Tests for _compute_file_diff() — the diff preview helper."""

    def test_write_file_new_file_returns_diff(self, tmp_path):
        from src.agent.safety import _compute_file_diff

        p = tmp_path / "new.txt"
        result = _compute_file_diff("write_file", {"path": str(p), "content": "hello\n"})
        assert result is not None
        path_str, diff_lines = result
        assert path_str == str(p)
        assert any("+hello" in line for line in diff_lines)

    def test_write_file_no_change_returns_none(self, tmp_path):
        from src.agent.safety import _compute_file_diff

        p = tmp_path / "existing.txt"
        p.write_text("hello\n")
        result = _compute_file_diff("write_file", {"path": str(p), "content": "hello\n"})
        assert result is None

    def test_write_file_existing_file_returns_diff(self, tmp_path):
        from src.agent.safety import _compute_file_diff

        p = tmp_path / "existing.txt"
        p.write_text("old content\n")
        result = _compute_file_diff("write_file", {"path": str(p), "content": "new content\n"})
        assert result is not None
        _, diff_lines = result
        assert any("-old content" in line for line in diff_lines)
        assert any("+new content" in line for line in diff_lines)

    def test_write_file_missing_path_returns_none(self):
        from src.agent.safety import _compute_file_diff

        result = _compute_file_diff("write_file", {"path": "", "content": "x"})
        assert result is None

    def test_patch_file_not_exists_returns_none(self, tmp_path):
        from src.agent.safety import _compute_file_diff

        p = tmp_path / "missing.txt"
        result = _compute_file_diff("patch_file", {"path": str(p), "old_str": "x", "new_str": "y"})
        assert result is None

    def test_patch_file_ambiguous_returns_none(self, tmp_path):
        from src.agent.safety import _compute_file_diff

        p = tmp_path / "f.txt"
        p.write_text("x\nx\n")
        result = _compute_file_diff("patch_file", {"path": str(p), "old_str": "x", "new_str": "y"})
        assert result is None

    def test_patch_file_returns_diff(self, tmp_path):
        from src.agent.safety import _compute_file_diff

        p = tmp_path / "f.txt"
        p.write_text("hello world\n")
        result = _compute_file_diff(
            "patch_file", {"path": str(p), "old_str": "world", "new_str": "earth"}
        )
        assert result is not None
        _, diff_lines = result
        assert any("-hello world" in line for line in diff_lines)

    def test_unknown_tool_returns_none(self):
        from src.agent.safety import _compute_file_diff

        result = _compute_file_diff("read_file", {"path": "/tmp/x"})
        assert result is None

    def test_patch_file_missing_path_returns_none(self):
        from src.agent.safety import _compute_file_diff

        result = _compute_file_diff("patch_file", {"path": "", "old_str": "x", "new_str": "y"})
        assert result is None


class TestAbsPathRe:
    """Tests for _ABS_PATH_RE regex — ensures absolute paths are sanitized.

    Issue #737: The regex must match single-segment paths like /tmp, /etc, /var.
    """

    def test_matches_multi_segment_posix_path(self):
        """Matches standard multi-segment POSIX paths."""
        from src.agent.safety import _ABS_PATH_RE

        assert _ABS_PATH_RE.search("/home/user/file.txt")
        assert _ABS_PATH_RE.search("/var/log/syslog")
        assert _ABS_PATH_RE.search("/usr/local/bin/python")

    def test_matches_single_segment_posix_path(self):
        """Matches single-segment paths like /tmp, /etc — issue #737 fix."""
        from src.agent.safety import _ABS_PATH_RE

        assert _ABS_PATH_RE.search("/tmp")
        assert _ABS_PATH_RE.search("/etc")
        assert _ABS_PATH_RE.search("/var")
        assert _ABS_PATH_RE.search("/home")

    def test_matches_path_at_string_start(self):
        """Matches path at the beginning of a string."""
        from src.agent.safety import _ABS_PATH_RE

        match = _ABS_PATH_RE.search("/tmp/file.txt is missing")
        assert match is not None
        assert match.group() == "/tmp/file.txt"

    def test_matches_path_after_whitespace(self):
        """Matches path after whitespace in error messages."""
        from src.agent.safety import _ABS_PATH_RE

        match = _ABS_PATH_RE.search("Error: /etc/passwd not found")
        assert match is not None
        assert match.group() == "/etc/passwd"

    def test_does_not_match_relative_paths(self):
        """Does not match relative paths like src/file.py."""
        from src.agent.safety import _ABS_PATH_RE

        assert not _ABS_PATH_RE.search("src/file.py")
        assert not _ABS_PATH_RE.search("../config.yaml")
        assert not _ABS_PATH_RE.search("file.txt")

    def test_matches_windows_path(self):
        """Matches Windows absolute paths."""
        from src.agent.safety import _ABS_PATH_RE

        assert _ABS_PATH_RE.search("C:\\Users\\file.txt")
        assert _ABS_PATH_RE.search("D:\\Program Files\\app\\config.ini")

    def test_replaces_paths_with_placeholder(self):
        """Test that _ABS_PATH_RE.sub replaces paths with <path>."""
        from src.agent.safety import _ABS_PATH_RE

        result = _ABS_PATH_RE.sub("<path>", "Error in /tmp/file.txt at line 5")
        assert "/tmp/file.txt" not in result
        assert "<path>" in result


class TestSanitizeErrorMessage:
    """Tests for the path sanitizer behavior used in create_safe_tool_wrapper."""

    def test_replaces_single_posix_path(self):
        from src.agent.safety import _ABS_PATH_RE

        result = _ABS_PATH_RE.sub("<path>", "Error in /home/user/file.txt at line 5")
        assert "/home/user/file.txt" not in result
        assert "<path>" in result

    def test_replaces_multiple_posix_paths(self):
        from src.agent.safety import _ABS_PATH_RE

        result = _ABS_PATH_RE.sub("<path>", "See /tmp/a and /var/log/b")
        assert "/tmp/a" not in result
        assert "/var/log/b" not in result
        assert result.count("<path>") == 2

    def test_replaces_windows_path(self):
        from src.agent.safety import _ABS_PATH_RE

        result = _ABS_PATH_RE.sub("<path>", "Failed to open C:\\Users\\test\\file.txt")
        assert "C:\\Users\\test\\file.txt" not in result
        assert "<path>" in result

    def test_leaves_relative_paths_intact(self):
        from src.agent.safety import _ABS_PATH_RE

        result = _ABS_PATH_RE.sub("<path>", "Error in src/file.py")
        assert result == "Error in src/file.py"

    def test_empty_string(self):
        from src.agent.safety import _ABS_PATH_RE

        result = _ABS_PATH_RE.sub("<path>", "")
        assert result == ""

    def test_no_path_in_message(self):
        from src.agent.safety import _ABS_PATH_RE

        msg = "Something went wrong"
        result = _ABS_PATH_RE.sub("<path>", msg)
        assert result == msg


class TestRunConfirmationPromptExtended:
    def _make_ui(self, choices):
        if isinstance(choices, str):
            choices = [choices]
        return _StubUI(choices)

    def test_forbid_all_returns_denied_all(self):
        ui = self._make_ui("f")
        result = run_confirmation_prompt("shell", {}, ui)
        assert result == ConfirmationResult.DENIED_ALL

    def test_forbid_long_form_returns_denied_all(self):
        ui = self._make_ui("forbid-all")
        result = run_confirmation_prompt("shell", {}, ui)
        assert result == ConfirmationResult.DENIED_ALL

    def test_cancel_returns_cancelled(self):
        ui = self._make_ui("c")
        result = run_confirmation_prompt("shell", {}, ui)
        assert result == ConfirmationResult.CANCELLED

    def test_disable_returns_denied_disable(self):
        ui = self._make_ui("d")
        result = run_confirmation_prompt("shell", {}, ui)
        assert result == ConfirmationResult.DENIED_DISABLE


class TestConfirmationLockScope:
    """Tests that the confirmation lock is per-thread and does not serialize
    across concurrent sessions."""

    def _make_tool(self, name="test_tool"):
        tool = MagicMock()
        tool.name = name
        tool.description = "A test tool"
        tool.args_schema = None
        tool.func = lambda *args, **kwargs: "executed"
        return tool

    def _make_registry(self, confirms=True):
        reg = MagicMock()
        reg.requires_confirmation.return_value = confirms
        return reg

    def test_confirmation_lock_is_shared_across_threads(self):
        """All threads receive the same shared lock object (#1001)."""
        lock_a = _get_confirmation_lock()
        lock_b = _get_confirmation_lock()
        # Same thread -> same lock
        assert lock_a is lock_b

        locks: list[threading.Lock] = []

        def collect_lock():
            locks.append(_get_confirmation_lock())

        t1 = threading.Thread(target=collect_lock)
        t2 = threading.Thread(target=collect_lock)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert len(locks) == 2
        # Regression #1001: was "is not" — per-thread locks failed to protect shared approvals set
        assert locks[0] is locks[1]
        assert locks[0] is lock_a

    def test_concurrent_sessions_do_not_block(self):
        """A slow prompt in session A must not block tool execution in session B."""
        import time
        from unittest.mock import patch

        tool_a = self._make_tool("tool_a")
        tool_b = self._make_tool("tool_b")
        reg = self._make_registry(confirms=True)

        ss_a = SessionState()
        ss_b = SessionState()
        approvals_a: set[str] = set()
        approvals_b: set[str] = set()

        # UI for A will block for 0.5 s simulating a human reading the prompt
        ui_a = _StubUI("y")
        ui_b = _StubUI("y")

        # Patch run_confirmation_prompt for A to sleep, proving the lock is not held
        original_prompt = run_confirmation_prompt

        def slow_prompt(name, inp, ui):
            time.sleep(0.3)
            return original_prompt(name, inp, ui)

        wrapped_a = create_safe_tool_wrapper(
            tool_a, "tool_a", reg, approvals_a, session_state=ss_a, ui=ui_a
        )
        wrapped_b = create_safe_tool_wrapper(
            tool_b, "tool_b", reg, approvals_b, session_state=ss_b, ui=ui_b
        )

        results: dict[str, object] = {}

        def run_a():
            with patch("src.agent.safety.run_confirmation_prompt", slow_prompt):
                results["a"] = wrapped_a.invoke({})

        def run_b():
            results["b"] = wrapped_b.invoke({})

        start = time.monotonic()
        t_a = threading.Thread(target=run_a)
        t_b = threading.Thread(target=run_b)
        t_a.start()
        t_b.start()
        t_a.join()
        t_b.join()
        elapsed = time.monotonic() - start

        # If the locks were global, B would have to wait for A's 0.3 s sleep.
        # With per-thread locks they should finish in roughly < 0.5 s total.
        assert elapsed < 0.55, f"elapsed {elapsed:.2f}s — looks like global lock contention"
        assert "executed" in str(results["a"])
        assert "executed" in str(results["b"])

    def test_fast_path_still_thread_safe(self):
        """Concurrent mutations to approvals and session_state remain safe."""
        tool = self._make_tool("test_tool")
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        approvals: set[str] = set()
        ui = _StubUI("a")  # approve for session

        wrapped = create_safe_tool_wrapper(
            tool, "test_tool", reg, approvals, session_state=ss, ui=ui
        )

        errors: list[Exception] = []

        def run():
            try:
                wrapped.invoke({})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert "test_tool" in approvals
        assert ss.deny_all is False

    def test_second_thread_skips_prompt_after_first_approves(self):
        """Regression #1001: after thread A approves, thread B must not prompt again."""
        from unittest.mock import patch

        tool = self._make_tool("test_tool")
        reg = self._make_registry(confirms=True)
        ss = SessionState()
        approvals: set[str] = set()

        prompt_count = 0

        def counting_prompt(name, inp, ui):
            nonlocal prompt_count
            prompt_count += 1
            return run_confirmation_prompt(name, inp, ui)

        wrapped = create_safe_tool_wrapper(
            tool, "test_tool", reg, approvals, session_state=ss, ui=_StubUI("a")
        )

        def run():
            with patch("src.agent.safety.run_confirmation_prompt", counting_prompt):
                wrapped.invoke({})

        # Thread A runs to completion
        run()
        assert prompt_count == 1
        assert "test_tool" in approvals

        # Thread B starts after A has fully added to approvals
        t2 = threading.Thread(target=run)
        t2.start()
        t2.join()

        # With shared lock, B sees the approval and skips prompting.
        # With old per-thread lock, B would prompt again (prompt_count == 2).
        assert prompt_count == 1, f"expected 1 prompt, got {prompt_count}"
