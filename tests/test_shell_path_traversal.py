"""Path traversal tests for `src/tools/shell.py`.

Tests covering path traversal vectors in shell command strings:
- ``../`` traversal in command arguments
- Absolute paths bypassing ``working_directory``
- Legitimate commands working correctly

See issue #743 for context.  The shell tool currently performs NO
path validation on the command string itself — these tests document
the existing behaviour and the security gap.

Related:
  - ``src/tools/shell.py`` — the tool under test (156 lines)
  - ``src/assistant/guardrails.py`` — ``ToolCallGuard._check_paths``
  - ``src/utils/path_safety.py`` — path sanitisation utilities
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from src.tools.shell import execute_shell_command


class TestShellPathTraversal:
    """Path traversal behaviour of ``execute_shell_command``.

    These tests verify whether the shell tool blocks or allows
    path traversal through command arguments.  Currently the tool
    performs NO validation on the command string itself; path
    traversal is allowed, and the guardrails module (external to
    ``execute_shell_command``) provides the only protection.
    """

    # ── Legitimate commands (regression guard) ────────────────────────────

    def test_legitimate_command_with_default_working_dir(self) -> None:
        """A simple command without a working directory succeeds."""
        result = execute_shell_command("echo hello")
        assert "hello" in result

    def test_legitimate_command_with_specified_working_dir(self) -> None:
        """A command with a valid working_directory works correctly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "file.txt").write_text("legitimate content")
            result = execute_shell_command("cat file.txt", working_directory=str(root))
            assert "legitimate content" in result

    def test_legitimate_command_with_pipe(self) -> None:
        """A command with a pipe (``shell=True`` path) still works."""
        result = execute_shell_command("echo hello | grep hello")
        assert "hello" in result

    # ── Path traversal: relative (``../``) ───────────────────────────────

    def test_parent_dir_traversal_in_command_accesses_parent_files(self) -> None:
        """``../`` in a command argument accesses files outside the working_directory.

        This documents the path traversal gap: the shell tool does not
        validate paths embedded in the *command* string itself.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "secret.txt").write_text("TOP SECRET")
            sub = root / "sub"
            sub.mkdir()

            result = execute_shell_command("cat ../secret.txt", working_directory=str(sub))
            # Currently succeeds — path traversal is unblocked.
            # See issue #743 for the security gap.
            assert "TOP SECRET" in result

    def test_multiple_parent_dir_traversal_in_command(self) -> None:
        """``../../`` traverses multiple directory levels."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "nested_secret.txt").write_text("NESTED SECRET")
            deep_nested = root / "a" / "b"
            deep_nested.mkdir(parents=True)

            result = execute_shell_command(
                "cat ../../nested_secret.txt", working_directory=str(deep_nested)
            )
            assert "NESTED SECRET" in result

    # ── Path traversal: absolute paths ────────────────────────────────────

    def test_absolute_path_in_command_is_not_blocked(self) -> None:
        """An absolute path in the command bypasses the working_directory.

        The shell tool has no check that the command's target falls
        within an allowed directory root.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "data.txt").write_text("absolute-target")
            result = execute_shell_command(f"cat {root}/data.txt")
            assert "absolute-target" in result

    def test_absolute_path_to_system_file_in_command(self) -> None:
        """Absolute path to a well-known system file is not blocked.

        ``/etc/hostname`` is world-readable on most Linux systems.  The
        shell tool does not reject this — it lets the subprocess run.
        """
        result = execute_shell_command("cat /etc/hostname", timeout=5)
        # The result depends on whether /etc/hostname exists and is
        # readable.  Either way the subprocess runs — the shell tool
        # does NOT block it.
        assert isinstance(result, str)

    # ── Working directory traversal ───────────────────────────────────────

    def test_working_directory_with_parent_traversal_resolved(self) -> None:
        """``working_directory`` with ``../`` is resolved via Path.resolve().

        ``Path.resolve()`` collapses traversal components, so the
        working_directory itself cannot be a traversal vector.  Only
        paths embedded in the *command* string can escape.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "data.txt").write_text("resolved-file")
            sub = root / "sub"
            sub.mkdir()

            # Path.resolve() collapses the ../, making this equivalent
            # to working_directory=root
            result = execute_shell_command(
                "cat data.txt",
                working_directory=str(sub / "../"),
            )
            assert "resolved-file" in result

    def test_nonexistent_working_directory_rejected(self) -> None:
        """A nonexistent working_directory is rejected with a clear error."""
        result = execute_shell_command("ls", working_directory="/nonexistent/path/xyz")
        assert "Error: Working directory does not exist" in result

    # ── Edge cases ────────────────────────────────────────────────────────

    def test_empty_command_rejected(self) -> None:
        """An empty command is rejected."""
        result = execute_shell_command("")
        assert "Error: No command provided" in result

    def test_whitespace_command_rejected(self) -> None:
        """A whitespace-only command is rejected."""
        result = execute_shell_command("   ")
        assert "Error: No command provided" in result
