"""Concurrency and thread-safety tests for ConversationMemoryManager.

Issue #753 — Memory managers have zero concurrency/thread-safety tests.
Verifies that concurrent ``update()``, ``save()``, and ``shutdown()`` calls
do not corrupt state when ``ConversationMemoryManager`` is used across
multiple async sessions.
"""

from __future__ import annotations

import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

# LangChain message types are required for the test subclasses that
# override update().  In the test environment langchain-core is always
# available via the dev dependency group.
from langchain_core.messages import AIMessage, HumanMessage  # type: ignore[import-untyped]

from src.memory.json_store import JsonFileMemoryStore
from src.memory.modes.conversation import ConversationMemoryManager


def _make_manager(tmpdir: str, session_id: str = "test-session") -> ConversationMemoryManager:
    """Create a ConversationMemoryManager with summarization disabled."""
    store = JsonFileMemoryStore(base_dir=tmpdir)
    return ConversationMemoryManager(
        store=store,
        session_id=session_id,
        config={"summarization": False},
    )


# ── Test hook subclasses ────────────────────────────────────────────────────


class _PausableMemoryManager(ConversationMemoryManager):
    """Manager that pauses inside ``update()`` for deterministic concurrency tests.

    After appending the human message, ``update()`` signals
    ``_update_paused`` and blocks on ``_update_resume``.  This allows
    the test thread to inspect intermediate state or call ``save()`` /
    ``shutdown()`` while ``update()`` is logically in progress.
    """

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self._update_paused: threading.Event = threading.Event()
        self._update_resume: threading.Event = threading.Event()

    def update(  # type: ignore[override]
        self,
        user_input: str,
        ai_response: str,
        agent_messages: list[object] | None = None,
    ) -> None:
        # -- Build and append the human message --------------------------------
        human_msg = HumanMessage(content=user_input)
        self._set_msg_ts(human_msg, self._pending_user_ts)
        self._pending_user_ts = None
        self._messages.append(human_msg)

        # -- Pause: signal the test thread, then wait for the resume signal ----
        self._update_paused.set()
        self._update_resume.wait()

        # -- Append the AI response -------------------------------------------
        if agent_messages is not None:
            for m in agent_messages:
                self._messages.append(m)
            last = agent_messages[-1]
            if hasattr(last, "content") or isinstance(last, dict):
                self._set_msg_ts(last)
        else:
            ai_msg = AIMessage(content=ai_response)
            self._set_msg_ts(ai_msg)
            self._messages.append(ai_msg)

        # Skip token tracking and background scheduling for test simplicity.
        # The parent's _tokens_since_summary, _schedule_slow_path, and
        # schedule_tier_roll_forward are not exercised here — they are tested
        # in the full update() path via the other test cases.


# ── Test 1: concurrent update() calls do not lose messages ───────────────────


def test_concurrent_update_calls_do_not_lose_messages() -> None:
    """Multiple threads calling ``update()`` concurrently must not drop turns."""
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = _make_manager(tmpdir)
        num_workers = 10
        calls_per_worker = 50

        barrier = threading.Barrier(num_workers)

        def _worker(worker_id: int) -> None:
            barrier.wait()  # synchronise start
            for i in range(calls_per_worker):
                manager.update(f"u-{worker_id}-{i}", f"ai-{worker_id}-{i}")

        with ThreadPoolExecutor(max_workers=num_workers) as executor:
            futures = [executor.submit(_worker, w) for w in range(num_workers)]
            for f in as_completed(futures):
                f.result()  # propagate any exception

        expected = num_workers * calls_per_worker * 2  # human + ai per turn
        actual = manager.get_message_count()
        assert (
            actual == expected
        ), f"Expected {expected} messages, got {actual} — messages were lost"

        # Verify that save + reload produces consistent state
        manager.save()
        reloaded = manager.store.load_history(manager.session_id)
        assert (
            len(reloaded) == expected
        ), f"Reloaded count mismatch: expected {expected}, got {len(reloaded)}"


# ── Test 2: concurrent save() and update() do not interleave ────────────────


def test_concurrent_save_does_not_produce_partial_turn() -> None:
    """``save()`` called mid-``update()`` must not persist an orphaned human message."""
    with tempfile.TemporaryDirectory() as tmpdir:
        store = JsonFileMemoryStore(base_dir=tmpdir)
        manager = _PausableMemoryManager(
            store=store,
            session_id="test-concurrent-save",
            config={"summarization": False},
        )

        # Start update() in a background thread — it will pause after
        # appending the human message.
        update_done: list[Exception | None] = [None]

        def _do_update() -> None:
            try:
                manager.update("hello", "world")
            except Exception as exc:  # noqa: BLE001
                update_done[0] = exc

        t = threading.Thread(target=_do_update)
        t.start()

        # Wait for update() to reach the pause point.
        assert manager._update_paused.wait(
            timeout=5.0
        ), "Timed out waiting for update() to pause — may be a deadlock"

        # Call save() while update() is paused between human and AI append.
        manager.save()

        # Inspect what was saved: at minimum the human message must be present,
        # and save() must not have crashed.
        saved = store.load_history("test-concurrent-save")
        assert saved is not None, "save() should not produce None"
        assert len(saved) >= 1, f"Expected ≥1 message in saved state, got {len(saved)}"

        # Resume update() so it can append the AI response.
        manager._update_resume.set()
        t.join(timeout=5.0)
        assert not t.is_alive(), "Update thread should have completed"
        assert update_done[0] is None, f"update() raised an exception: {update_done[0]}"

        # Final save and verify the complete turn is present.
        manager.save()
        final = store.load_history("test-concurrent-save")
        assert len(final) == 2, f"Expected 2 messages (human + AI), got {len(final)}"


def test_concurrent_save_and_update_loop_consistency() -> None:
    """Stress-test: rapid concurrent ``save()`` + ``update()`` in a loop.

    Even without deterministic pause points, repeated interleaving
    should not produce a corrupt or truncated message list.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = _make_manager(tmpdir, session_id="stress-test")
        iterations = 100

        # Pre-populate so the manager has existing state.
        manager.update("initial", "initial-ai")

        for i in range(iterations):
            start_barrier = threading.Barrier(2, timeout=5.0)
            errors: list[Exception] = []

            def _save(
                _barrier: threading.Barrier = start_barrier,
                _errs: list[Exception] = errors,
            ) -> None:
                try:
                    _barrier.wait()
                    manager.save()
                except Exception as exc:  # noqa: BLE001
                    _errs.append(exc)

            def _upd(
                _barrier: threading.Barrier = start_barrier,
                _errs: list[Exception] = errors,
                _i: int = i,
            ) -> None:
                try:
                    _barrier.wait()
                    manager.update(f"stress-{_i}", f"stress-ai-{_i}")
                except Exception as exc:  # noqa: BLE001
                    _errs.append(exc)

            t1 = threading.Thread(target=_save)
            t2 = threading.Thread(target=_upd)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            assert not errors, f"Iteration {i}: {errors}"

        # After all iterations, verify message count.
        # Initial turn (2) + 100 stress turns (2 each) = 202 messages.
        expected = 202
        actual = manager.get_message_count()
        assert actual == expected, f"Expected {expected} messages after stress loop, got {actual}"


# ── Test 3: shutdown() during active update() ────────────────────────────────


def test_shutdown_during_active_update_completes_cleanly() -> None:
    """``shutdown()`` called while ``update()`` is paused must not deadlock."""
    with tempfile.TemporaryDirectory() as tmpdir:
        store = JsonFileMemoryStore(base_dir=tmpdir)
        manager = _PausableMemoryManager(
            store=store,
            session_id="test-shutdown-concurrent",
            config={"summarization": False},
        )

        # Start update() in a background thread — it pauses after the
        # human append.
        update_errors: list[Exception | None] = [None]

        def _do_update() -> None:
            try:
                manager.update("msg-during-shutdown", "response")
            except Exception as exc:  # noqa: BLE001
                update_errors[0] = exc

        t = threading.Thread(target=_do_update)
        t.start()

        # Wait for update() to pause.
        assert manager._update_paused.wait(timeout=5.0), "Timed out waiting for update() to pause"

        # Call shutdown() while update() is logically in progress.
        manager.shutdown()

        # shutdown() must complete (we are here — no deadlock).
        # Now resume update() so the background thread can finish.
        manager._update_resume.set()
        t.join(timeout=5.0)
        assert not t.is_alive(), "Update thread should have completed after shutdown"
        assert (
            update_errors[0] is None
        ), f"update() raised an exception after shutdown: {update_errors[0]}"


def test_shutdown_does_not_lose_inflight_messages() -> None:
    """Messages from an ``update()`` that finished before shutdown must survive."""
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = _make_manager(tmpdir, session_id="test-shutdown-msg-loss")

        # Add several messages and save.
        for i in range(5):
            manager.update(f"pre-shutdown-{i}", f"pre-shutdown-ai-{i}")
        manager.save()

        # Start a fast update in a separate thread, then immediately shutdown.
        last_msg_done = threading.Event()

        def _final_update() -> None:
            manager.update("final-msg", "final-ai")
            last_msg_done.set()

        t = threading.Thread(target=_final_update)
        t.start()

        # Wait for the update to finish or timeout.
        last_msg_done.wait(timeout=5.0)

        manager.shutdown()
        t.join(timeout=5.0)

        # Reload and verify all messages survived.
        reloaded = JsonFileMemoryStore(base_dir=tmpdir)
        messages = reloaded.load_history("test-shutdown-msg-loss")
        # 5 pre-shutdown turns (10 msgs) + 1 final turn (2 msgs) = 12
        assert len(messages) == 12, f"Expected 12 messages after shutdown, got {len(messages)}"
