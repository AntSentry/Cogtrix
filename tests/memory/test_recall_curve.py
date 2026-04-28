"""Pytest integration for the memory recall curve harness.

This keeps the Bender-owned pytest integration layer deterministic and fast
while Leela/Hermes finish the larger corpus, QA generator, and judge pieces
from issue #133.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

os.environ.setdefault("COGTRIX_DB_URL", "sqlite+aiosqlite:///:memory:")

import pytest
from langchain_core.messages import BaseMessage

from src.memory.base import BaseMemoryStore
from src.memory.modes.code import CodeDevelopmentMemoryManager
from src.memory.modes.conversation import ConversationMemoryManager
from src.memory.modes.reasoning import ReasoningMemoryManager
from src.orchestration.graph import _apply_context_message_cap


class MockStore(BaseMemoryStore):
    """In-memory persistence stub for recall curve tests."""

    def __init__(self) -> None:
        self._history: dict[str, list[object]] = {}

    def load_history(self, session_id: str) -> list[object]:
        return list(self._history.get(session_id, []))

    def save_history(self, session_id: str, messages: list[object]) -> None:
        self._history[session_id] = list(messages)


MODE_FACTORIES = {
    "conversation": ConversationMemoryManager,
    "code": CodeDevelopmentMemoryManager,
    "reasoning": ReasoningMemoryManager,
}

REDUCED_CORPUS_SIZE = 240
FULL_CORPUS_SIZE = 480
CURVE_CHECKPOINTS = (50, 100, 200, 240)
CAP_SIZES = (50, 100, 200, 0)

FULL_CORPUS_ENABLED = os.getenv("COGTRIX_MEMORY_RECALL_FULL") == "1"


def _build_corpus(size: int) -> list[tuple[str, str]]:
    """Create a deterministic synthetic corpus with unique answer tokens."""
    return [
        (f"Chunk {index:04d}: keep track of the target fact.", f"FACT-{index:04d}")
        for index in range(size)
    ]


def _make_manager(mode_name: str, session_id: str, working_memory_size: int) -> object:
    manager_cls = MODE_FACTORIES[mode_name]
    store = MockStore()
    manager = manager_cls(store, session_id, {"working_memory_size": working_memory_size})
    manager.load()
    return manager


def _joined_text(messages: Iterable[BaseMessage]) -> str:
    return "\n".join(str(getattr(message, "content", "")) for message in messages)


def _score_recall(messages: Iterable[BaseMessage], answers: list[str]) -> float:
    text = _joined_text(messages)
    if not answers:
        return 1.0
    hits = sum(1 for answer in answers if answer in text)
    return hits / len(answers)


def _run_curve(mode_name: str, corpus_size: int) -> dict[int, list[float]]:
    """Return recall curves for each cap size at the configured checkpoints."""
    working_memory_size = corpus_size * 2 + 20
    manager = _make_manager(
        mode_name,
        f"{mode_name}-recall-curve-{corpus_size}",
        working_memory_size=working_memory_size,
    )
    corpus = _build_corpus(corpus_size)
    checkpoints = set(CURVE_CHECKPOINTS)
    checkpoints.add(corpus_size)

    curves: dict[int, list[float]] = {cap: [] for cap in CAP_SIZES}
    seen_answers: list[str] = []

    for index, (_question, answer) in enumerate(corpus, start=1):
        manager.update(_question, answer)
        seen_answers.append(answer)

        if index not in checkpoints:
            continue

        context = manager.prepare_context(f"recall-check-{index}")
        base_messages = list(context.messages)
        for cap in CAP_SIZES:
            capped_messages = _apply_context_message_cap(base_messages, cap)
            curves[cap].append(_score_recall(capped_messages, seen_answers))

    return curves


@pytest.mark.parametrize("mode_name", sorted(MODE_FACTORIES))
@pytest.mark.parametrize(
    "corpus_size",
    [
        pytest.param(REDUCED_CORPUS_SIZE, id="reduced"),
        pytest.param(
            FULL_CORPUS_SIZE,
            id="nightly",
            marks=pytest.mark.skipif(
                not FULL_CORPUS_ENABLED,
                reason="Nightly-only full corpus; enable with COGTRIX_MEMORY_RECALL_FULL=1",
            ),
        ),
    ],
)
def test_recall_curve_is_monotonic_and_cap_sensitive(
    mode_name: str,
    corpus_size: int,
) -> None:
    """The recall curve should worsen as the cap shrinks and stay deterministic."""
    curves = _run_curve(mode_name, corpus_size)

    expected_checkpoints = list(CURVE_CHECKPOINTS) + [corpus_size]
    if corpus_size in CURVE_CHECKPOINTS:
        expected_checkpoints = list(CURVE_CHECKPOINTS)

    for cap in CAP_SIZES:
        assert len(curves[cap]) == len(expected_checkpoints)
        assert curves[cap] == sorted(curves[cap], reverse=True)

    final_scores = [curves[cap][-1] for cap in CAP_SIZES]
    assert final_scores[0] < final_scores[1] < final_scores[2] < final_scores[3]
    assert curves[0][-1] == pytest.approx(1.0)


@pytest.mark.parametrize("mode_name", sorted(MODE_FACTORIES))
def test_recall_curve_is_deterministic(mode_name: str) -> None:
    """Running the same corpus twice should yield the same curve."""
    first = _run_curve(mode_name, REDUCED_CORPUS_SIZE)
    second = _run_curve(mode_name, REDUCED_CORPUS_SIZE)

    assert first == second
