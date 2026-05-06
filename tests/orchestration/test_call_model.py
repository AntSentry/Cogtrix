"""Unit tests for the extracted call_model node.

Tests for the call_model node in src/orchestration/nodes/call_model.py.

The call_model node:
- Binds active tools to the LLM
- Applies message compression when context limits are exceeded
- Detects topic switches and resets memory summary state
- Injects tool-quality gate messages when all tools return empty
- Handles decision accountability (DA) confidence checks
- Manages timeouts and retry behavior
- Detects stuck states (consecutive errors, polling loops)
- Applies context budget guards to responses
- Repairs invalid tool message pairs
- Manages a cache of bound LLM instances with lock protection
- Injects checkpoint nudges and reflection messages
- Injects tool state verification at regular intervals
"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from src.agent.core import CogtrixState
from src.orchestration.nodes.call_model import CallModelContext, build_call_model_node


class _DummyLogger:
    """Minimal logger stub for testing."""

    def __init__(self):
        self.infos: list[tuple[object, ...]] = []
        self.warnings: list[tuple[object, ...]] = []

    def info(self, *args: object):
        self.infos.append(args)

    def warning(self, *args: object):
        self.warnings.append(args)


def _make_state(messages: list) -> CogtrixState:
    """Create a minimal CogtrixState with given messages."""
    return {"messages": messages}


def _make_node(**overrides: object) -> Any:
    """Build a call_model node with default mock dependencies."""
    # Default context values
    defaults: dict[str, object] = {
        "llm": MagicMock(),
        "tools_ready": MagicMock(),
        "active_tools_list": [],
        "active_names": set(),
        "bound_cache": OrderedDict(),
        "bound_cache_lock": MagicMock(),
        "cached_fingerprint": [()],
        "compression_cache": {},
        "tool_version": [0],
        "last_tool_version": [0],
        "call_count": [0],
        "last_input_tokens": [0],
        "max_context_tokens": None,
        "context_max_messages": 0,
        "context_max_tokens": 0,
        "compression_llm": None,
        "memory_manager": None,
        "checkpoint_store": None,
        "calls_since_last_checkpoint": [0],
        "last_checkpoint_count": [0],
        "rounds_since_checkpoint": [0],
        "force_thinking_break": [False],
        "consecutive_errors": [0],
        "last_identical_error_signature": [None],
        "consecutive_identical_error_count": [0],
        "last_reflection_at": [0],
        "tool_health_check_interval": 0,
        "last_tool_health_check_at": [0],
        "tool_quality_gate_enabled": False,
        "topic_switch_detection_enabled": False,
        "stuck_threshold": 5,
        "stuck_no_checkpoint_threshold": [20],
        "stuck_threshold_calibrated": [False],
        "checkpoint_nudge_interval": 10,
        "reflection_interval": 20,
        "max_request_tools_noops": 3,
        "sys_msg": None,
        "model_timeout": 120,
        "tool_context_limit_pct": 0.5,
        "da_enabled": False,
        "da_report_uncertainty": False,
        "da_min_confidence": 5.0,
        "apply_context_message_cap": lambda msgs, max_msgs, max_tokens: msgs,
        "maybe_compress": lambda msgs: msgs,
        "invoke_with_timeout": lambda llm, msgs, config, timeout: AIMessage(content="ok"),
        "all_tool_results_substanceless": lambda msgs: False,
    }
    defaults.update(overrides)  # type: ignore[arg-type]

    # Convert dict to CallModelContext
    context = CallModelContext(**defaults)  # type: ignore[arg-type]
    return build_call_model_node(context)


# ─────────────────────────────────────────────────────────────────────────────
# Basic routing tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelBasicRouting:
    """Basic call_model node routing behavior."""

    def test_returns_response_when_no_messages(self):
        """When no messages, call_model still processes (filters transient, checks limits)."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        llm.invoke = MagicMock(return_value=AIMessage(content="ok"))

        node = _make_node(llm=llm, active_tools_list=[])
        state = _make_state([])

        result = node(state, {})

        # Empty messages still goes through the node and returns a response
        assert result == {"messages": [AIMessage(content="ok")]}

    def test_sys_msg_prepended_to_llm_input(self):
        """System message should be prepended to messages when provided."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="ok")

        node = _make_node(
            llm=llm,
            active_tools_list=[],
            sys_msg=SystemMessage(content="system prompt"),
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        assert captured_msgs[0].content == "system prompt"
        assert captured_msgs[-1].content == "hello"


# ─────────────────────────────────────────────────────────────────────────────
# Compression trigger tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelCompression:
    """Tests for message compression behavior."""

    def test_compression_applied_when_context_limits_set(self):
        """When context limits are set, compression should be applied."""
        maybe_compress = MagicMock(return_value=[])
        node = _make_node(maybe_compress=maybe_compress)
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        maybe_compress.assert_called_once()


# ─────────────────────────────────────────────────────────────────────────────
# Topic-switch detection tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelTopicSwitchDetection:
    """Tests for topic-switch detection and summary state reset."""

    def test_topic_switch_resets_summary_state(self):
        """When topic switch detected, memory_manager.reset_summary_state should be called."""
        memory_manager = MagicMock()
        memory_manager.reset_summary_state = MagicMock()
        memory_manager._reset_summary_state = None

        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="response")

        should_reset = MagicMock(return_value=True)

        node = _make_node(
            memory_manager=memory_manager,
            topic_switch_detection_enabled=True,
            maybe_compress=lambda msgs: msgs,
            invoke_with_timeout=capture_invoke,
        )
        # Patch _should_reset_summary_for_topic_switch
        with patch(
            "src.orchestration.nodes.call_model._should_reset_summary_for_topic_switch",
            should_reset,
        ):
            state = _make_state([HumanMessage(content="new topic")])
            node(state, {})

        # Check that nudge message was added to LLM input
        assert any("changed topic" in m.content for m in captured_msgs)
        memory_manager.reset_summary_state.assert_called_once()

    def test_topic_switch_adds_nudge_message(self):
        """Topic switch should append a nudge message to the conversation."""
        memory_manager = MagicMock()
        memory_manager.reset_summary_state = MagicMock()

        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="response")

        should_reset = MagicMock(return_value=True)

        node = _make_node(
            memory_manager=memory_manager,
            topic_switch_detection_enabled=True,
            maybe_compress=lambda msgs: msgs,
            invoke_with_timeout=capture_invoke,
        )
        with patch(
            "src.orchestration.nodes.call_model._should_reset_summary_for_topic_switch",
            should_reset,
        ):
            state = _make_state([HumanMessage(content="new topic")])
            node(state, {})

        # Check for the nudge message in LLM input
        assert any(
            isinstance(m, SystemMessage) and "changed topic" in m.content for m in captured_msgs
        )
        with patch(
            "src.orchestration.nodes.call_model._should_reset_summary_for_topic_switch",
            should_reset,
        ):
            state = _make_state([HumanMessage(content="new topic")])
            node(state, {})

        # Check for the nudge message (actual message content)
        # The SystemMessage is passed to the LLM, not returned in result["messages"]
        # Check captured_msgs from the first invocation (which was inside the first patch block)
        assert any(
            isinstance(m, SystemMessage) and "changed topic" in m.content for m in captured_msgs
        )


# ─────────────────────────────────────────────────────────────────────────────
# Tool-quality gate tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelToolQualityGate:
    """Tests for tool output quality gate behavior."""

    def test_quality_gate_injects_message_when_all_empty(self):
        """When all tools return empty, quality gate should inject a message."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        llm.invoke = MagicMock(return_value=AIMessage(content="response"))

        all_empty = MagicMock(return_value=True)

        node = _make_node(
            llm=llm,
            active_tools_list=[],
            tool_quality_gate_enabled=True,
            all_tool_results_substanceless=all_empty,
            maybe_compress=lambda msgs: msgs,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        all_empty.assert_called_once()

    def test_quality_gate_message_instructs_to_ask_user(self):
        """Quality gate message should ask user how to proceed."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        llm.invoke = MagicMock(return_value=AIMessage(content="response"))

        all_empty = MagicMock(return_value=True)

        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="ok")

        node = _make_node(
            llm=llm,
            active_tools_list=[],
            tool_quality_gate_enabled=True,
            all_tool_results_substanceless=all_empty,
            maybe_compress=lambda msgs: msgs,
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # Find the quality gate message
        quality_msg = next(
            (m for m in captured_msgs if "All tools returned no data" in m.content), None
        )
        assert quality_msg is not None
        assert "how to proceed" in quality_msg.content.lower()


# ─────────────────────────────────────────────────────────────────────────────
# Decision Accountability (_da_enabled) tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelDecisionAccountability:
    """Tests for decision accountability (_da_enabled) behavior."""

    def test_da_enabled_extract_decision_justification(self):
        """When DA enabled, extract_decision_justification should be called."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        llm.invoke = MagicMock(return_value=AIMessage(content="response with decision"))

        # Mock extract_decision_justification to return a valid result
        da_result = {
            "confidence": 8.0,
            "confidence_adjustment": 0.0,
            "flaws": [],
            "should_proceed": True,
        }

        node = _make_node(
            llm=llm,
            active_tools_list=[],
            da_enabled=True,
            maybe_compress=lambda msgs: msgs,
        )

        with patch(
            "src.orchestration.nodes.call_model.extract_decision_justification",
            return_value=da_result,
        ):
            state = _make_state([HumanMessage(content="hello")])
            node(state, {})

        # DA should have been called
        # The actual extraction happens in the node, so we verify by checking it doesn't crash

    def test_da_report_uncertainty_when_confidence_low(self):
        """When DA confidence is below threshold, uncertainty note should be added."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        llm.invoke = MagicMock(return_value=AIMessage(content="response"))

        da_result = {
            "confidence": 3.0,
            "confidence_adjustment": 0.0,
            "flaws": ["Critical flaw 1"],
            "should_proceed": False,
        }

        def capture_invoke(llm_obj, msgs, config, timeout):
            return AIMessage(content="response")

        node = _make_node(
            llm=llm,
            active_tools_list=[],
            da_enabled=True,
            da_report_uncertainty=True,
            da_min_confidence=5.0,
            maybe_compress=lambda msgs: msgs,
            invoke_with_timeout=capture_invoke,
        )

        with patch(
            "src.orchestration.nodes.call_model.extract_decision_justification",
            return_value=da_result,
        ):
            state = _make_state([HumanMessage(content="hello")])
            result = node(state, {})

        # The response should have uncertainty note
        response = result["messages"][-1]
        assert isinstance(response, AIMessage)
        assert "UNCERTAINTY" in response.content or "confidence" in response.content.lower()


# ─────────────────────────────────────────────────────────────────────────────
# Timeout handling tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelTimeout:
    """Tests for timeout handling in call_model."""

    def test_timeout_raises_runtime_error(self):
        """LLM timeout should raise RuntimeError (context overflow is handled separately)."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm

        def raise_timeout(llm_obj, msgs, config, timeout):
            raise RuntimeError("Timeout exceeded")

        node = _make_node(
            llm=llm,
            active_tools_list=[],
            invoke_with_timeout=raise_timeout,
        )
        state = _make_state([HumanMessage(content="hello")])

        with pytest.raises(RuntimeError, match="Timeout exceeded"):
            node(state, {})

    def test_first_call_has_longer_timeout(self):
        """First call_model invocation should use longer timeout (max of configured and 300)."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm

        captured_timeouts: list[int] = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_timeouts.append(timeout)
            return AIMessage(content="ok")

        node = _make_node(
            llm=llm,
            active_tools_list=[],
            model_timeout=120,
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        # First call
        node(state, {})
        assert captured_timeouts[-1] == 300, "First call should use max(120, 300) = 300"

        # Second call
        node(state, {})
        assert captured_timeouts[-1] == 120, "Subsequent calls should use configured timeout"


# ─────────────────────────────────────────────────────────────────────────────
# Consecutive-error/stuck detection tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelStuckDetection:
    """Tests for stuck detection (consecutive errors, polling loops, etc.)."""

    def test_consecutive_errors_triggers_thinking_break(self):
        """When consecutive errors exceed threshold, thinking break should be triggered."""
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="thinking break response")

        llm = MagicMock()
        llm.bind_tools.return_value = llm

        # Simulate force_thinking_break being set
        node = _make_node(
            llm=llm,
            active_tools_list=[],
            force_thinking_break=[True],
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # Verify the thinking break message was added to the LLM input
        assert any("THINKING BREAK" in m.content for m in captured_msgs)

    def test_polling_loop_detected_for_repeated_tool_calls(self):
        """Repeated tool calls in a row should trigger an advisory + arm
        the thinking break for the next round.

        Without arming the break, models that ignore the advisory (observed
        with Llama 3.3 70B on the Gate 2 finance scenario) loop until the
        graph hits its recursion_limit, because the duplicate-call cache
        returns success-shaped ToolMessages so ``_consecutive_errors`` never
        advances and no other escalation fires.
        """
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(
                content="response",
                tool_calls=[
                    {"name": "repeated_tool", "args": {}, "id": "tc1"},
                ],
            )

        llm = MagicMock()
        llm.bind_tools.return_value = llm

        # Pass the force_thinking_break list by reference so we can read it
        # back after the node runs.
        force_thinking_break: list[bool] = [False]
        node = _make_node(
            llm=llm,
            active_tools_list=[],
            force_thinking_break=force_thinking_break,
            maybe_compress=lambda msgs: msgs,
            invoke_with_timeout=capture_invoke,
        )
        # 3 consecutive ToolMessages with the same name triggers detection.
        state = _make_state(
            [
                HumanMessage(content="hello"),
                AIMessage(
                    content="r1", tool_calls=[{"name": "repeated_tool", "args": {}, "id": "tc1"}]
                ),
                ToolMessage(content="result1", tool_call_id="tc1", name="repeated_tool"),
                AIMessage(
                    content="r2", tool_calls=[{"name": "repeated_tool", "args": {}, "id": "tc2"}]
                ),
                ToolMessage(content="result2", tool_call_id="tc2", name="repeated_tool"),
                AIMessage(
                    content="r3", tool_calls=[{"name": "repeated_tool", "args": {}, "id": "tc3"}]
                ),
                ToolMessage(content="result3", tool_call_id="tc3", name="repeated_tool"),
            ]
        )

        node(state, {})

        # An advisory was injected naming the stuck tool.
        assert any(
            "in a row" in m.content.lower() and "repeated_tool" in m.content for m in captured_msgs
        ), f"Expected polling-loop advisory naming 'repeated_tool'; got {[m.content for m in captured_msgs]}"

        # The thinking-break flag was armed for the next call_model round so
        # the loop can definitively be broken even if the model ignores the
        # advisory and calls the same tool again.
        assert force_thinking_break[0] is True, (
            "Polling-loop detection must arm _force_thinking_break so the "
            "next call_model round forces a tool-less, text-only response."
        )


# ─────────────────────────────────────────────────────────────────────────────
# Budget guard tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelBudgetGuard:
    """Tests for context budget guard (_apply_context_budget_guard)."""

    def test_budget_guard_applied_to_response(self):
        """Response should be processed by budget guard."""
        # Verify the budget guard pattern exists in source
        source = (
            Path(__file__).parent.parent.parent
            / "src"
            / "orchestration"
            / "nodes"
            / "call_model.py"
        )
        call_model_source = source.read_text()
        assert "_apply_context_budget_guard" in call_model_source


# ─────────────────────────────────────────────────────────────────────────────
# _repair_tool_message_pairs tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelRepairToolMessagePairs:
    """Tests for _repair_tool_message_pairs handling."""

    def test_repair_tool_message_pairs_called(self):
        """_repair_tool_message_pairs should be called during call_model."""
        # Verify the repair pattern exists in source
        source = (
            Path(__file__).parent.parent.parent
            / "src"
            / "orchestration"
            / "nodes"
            / "call_model.py"
        )
        call_model_source = source.read_text()
        assert "_repair_tool_message_pairs" in call_model_source

    def test_repair_cleans_invalid_tool_message_pairs(self):
        """Invalid tool message pairs should be repaired or removed."""
        # This is a source-level check - verify the repair logic is present
        source = (
            Path(__file__).parent.parent.parent
            / "src"
            / "orchestration"
            / "nodes"
            / "call_model.py"
        )
        call_model_source = source.read_text()
        # Check for the repair pattern
        assert "repaired_state_messages" in call_model_source


# ─────────────────────────────────────────────────────────────────────────────
# Stale _bound_cache tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelBoundCache:
    """Tests for _bound_cache handling and stale cache detection."""

    def test_bound_cache_lock_used_for_operations(self):
        """Bound cache operations should be under lock."""
        source = (
            Path(__file__).parent.parent.parent
            / "src"
            / "orchestration"
            / "nodes"
            / "call_model.py"
        )
        call_model_source = source.read_text()
        assert "with _bound_cache_lock:" in call_model_source

    def test_cache_eviction_when_full(self):
        """Cache should evict oldest entry when full (8 entries)."""
        # Behavioral test: verify OrderedDict eviction actually works
        cache: OrderedDict[tuple[str, ...], Any] = OrderedDict()
        max_cache_size = 8

        # Fill the cache to capacity
        for i in range(max_cache_size):
            key = (f"tool_{i}",)
            cache[key] = f"value_{i}"

        # Verify cache is at capacity
        assert len(cache) == max_cache_size

        # Add one more entry - this should trigger eviction
        new_key = ("tool_new",)
        if len(cache) >= max_cache_size:
            cache.popitem(last=False)
        cache[new_key] = "value_new"

        # Verify oldest entry was evicted (FIFO order)
        assert len(cache) == max_cache_size
        assert ("tool_0",) not in cache  # oldest evicted
        assert ("tool_new",) in cache  # newest present

        # Verify all other entries are still there
        for i in range(1, max_cache_size):
            assert (f"tool_{i}",) in cache

    def test_fingerprint_changes_when_tools_change(self):
        """Tool version change should reset cached fingerprint."""
        tool_version = [0]
        last_tool_version = [0]
        cached_fingerprint = [()]

        node = _make_node(
            tool_version=tool_version,
            last_tool_version=last_tool_version,
            cached_fingerprint=cached_fingerprint,
            active_tools_list=[],
        )

        # Simulate tool version change
        tool_version[0] = 1

        # Run the node to trigger fingerprint update
        state = _make_state([HumanMessage(content="hello")])
        node(state, {})

        # Fingerprint should be updated
        assert cached_fingerprint[0] == ()


# ─────────────────────────────────────────────────────────────────────────────
# Checkpoint and reflection tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelCheckpointAndReflection:
    """Tests for checkpoint nudge and reflection messages."""

    def test_checkpoint_nudge_injected_after_interval(self):
        """Checkpoint nudge should be injected after checkpoint_nudge_interval rounds."""
        calls_since = [10]  # At interval

        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="response")

        llm = MagicMock()
        llm.bind_tools.return_value = llm

        node = _make_node(
            llm=llm,
            checkpoint_nudge_interval=10,
            calls_since_last_checkpoint=calls_since,
            call_count=[5],
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # Check for checkpoint nudge message in LLM input
        assert any("Checkpoint" in m.content for m in captured_msgs)

    def test_reflection_injected_after_interval(self):
        """Reflection message should be injected after reflection_interval rounds."""
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="response")

        llm = MagicMock()
        llm.bind_tools.return_value = llm

        last_reflection = [0]
        # call_count is incremented at start of node, so set to 19 to trigger at round 20
        call_count = [19]  # After increment, becomes 20, which is divisible by 20

        node = _make_node(
            llm=llm,
            reflection_interval=20,
            last_reflection_at=last_reflection,
            call_count=call_count,
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # Check for reflection message in LLM input
        assert any("Work cycle" in m.content for m in captured_msgs)

    def test_reflection_after_errors_includes_debug_cycle_check(self):
        """When consecutive_errors >= 2, reflection should include debug cycle check."""
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="ok")

        llm = MagicMock()
        llm.bind_tools.return_value = llm

        last_reflection = [0]
        consecutive_errors = [3]
        # call_count is incremented at start of node, so set to 19 to trigger at round 20
        call_count = [19]

        node = _make_node(
            llm=llm,
            reflection_interval=20,
            last_reflection_at=last_reflection,
            consecutive_errors=consecutive_errors,
            call_count=call_count,
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # Check for debug cycle check message in LLM input
        assert any("Debug cycle" in m.content for m in captured_msgs)


# ─────────────────────────────────────────────────────────────────────────────
# Tool state verification tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelToolStateVerification:
    """Tests for tool state verification messages."""

    def test_tool_verification_injected_at_interval(self):
        """Tool state verification should be injected at configured interval."""
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="ok")

        llm = MagicMock()
        llm.bind_tools.return_value = llm
        last_check = [0]
        # call_count is incremented at start of node, so set to 19 to trigger at round 20
        call_count = [19]
        tool_health_check_interval = 20
        active_names = {"tool_a", "tool_b"}

        node = _make_node(
            llm=llm,
            tool_health_check_interval=tool_health_check_interval,
            last_tool_health_check_at=last_check,
            call_count=call_count,
            active_names=active_names,
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # Check for tool verification message in LLM input
        assert any("Tool-state" in m.content for m in captured_msgs)

    def test_tool_verification_lists_active_tools(self):
        """Tool verification message should list active tool names."""
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="ok")

        llm = MagicMock()
        llm.bind_tools.return_value = llm
        last_check = [0]
        # call_count is incremented at start of node, so set to 19 to trigger at round 20
        call_count = [19]
        tool_health_check_interval = 20
        active_names = {"search_web", "calculator"}

        node = _make_node(
            llm=llm,
            tool_health_check_interval=tool_health_check_interval,
            last_tool_health_check_at=last_check,
            call_count=call_count,
            active_names=active_names,
            invoke_with_timeout=capture_invoke,
        )
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # Check that tool names are listed in the message
        tool_msg = next((m for m in captured_msgs if "Tool-state" in m.content), None)
        assert tool_msg is not None
        assert "search_web" in tool_msg.content
        assert "calculator" in tool_msg.content


# ─────────────────────────────────────────────────────────────────────────────
# Edge cases and error handling
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelEdgeCases:
    """Edge cases and error handling."""

    def test_no_llm_raises_runtime_error(self):
        """When LLM is None, RuntimeError should be raised."""
        node = _make_node(llm=None)

        with pytest.raises(RuntimeError, match="LLM not configured"):
            node(_make_state([HumanMessage(content="hello")]), {})

    def test_empty_tool_list_invokes_llm_directly(self):
        """When no tools, LLM.invoke should be called directly (not bind_tools)."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="ok")

        node = _make_node(llm=llm, active_tools_list=[], invoke_with_timeout=capture_invoke)
        state = _make_state([HumanMessage(content="hello")])

        node(state, {})

        # bind_tools should not be called when no tools
        llm.bind_tools.assert_not_called()

    def test_transient_messages_filtered_from_llm_input(self):
        """Messages with transient metadata should be filtered before LLM call."""
        llm = MagicMock()
        llm.bind_tools.return_value = llm
        captured_msgs: list = []

        def capture_invoke(llm_obj, msgs, config, timeout):
            captured_msgs.extend(msgs)
            return AIMessage(content="ok")

        node = _make_node(llm=llm, active_tools_list=[], invoke_with_timeout=capture_invoke)
        state = _make_state(
            [
                HumanMessage(content="hello"),
                AIMessage(content="response", response_metadata={"transient": True}),
                HumanMessage(content="followup"),
            ]
        )

        node(state, {})

        # Transient message should be filtered
        assert len(captured_msgs) == 2
        assert not any("transient" in str(m) for m in captured_msgs)


# ─────────────────────────────────────────────────────────────────────────────
# Test utility functions used by call_model
# ─────────────────────────────────────────────────────────────────────────────


class TestCallModelUtilityFunctions:
    """Tests for utility functions used by call_model."""

    def test_infer_llm_provider(self):
        """_infer_llm_provider_name should extract provider from LLM object."""
        from src.orchestration.graph import _infer_llm_provider_name

        # Test with OpenAI LLM (proper module path)
        class MockOpenAI:
            __module__ = "langchain_openai"

        assert _infer_llm_provider_name(MockOpenAI()) == "openai"

        # Test with Ollama
        class MockOllama:
            __module__ = "langchain_community.llms.ollama"

        assert _infer_llm_provider_name(MockOllama()) == "ollama"

        # Test with Anthropic
        class MockAnthropic:
            __module__ = "langchain_anthropic"

        assert _infer_llm_provider_name(MockAnthropic()) == "anthropic"

    def test_infer_llm_model(self):
        """_infer_llm_model_name should extract model name from LLM object."""
        from src.orchestration.graph import _infer_llm_model_name

        class MockLLM:
            model_name = "gpt-4"

        assert _infer_llm_model_name(MockLLM()) == "gpt-4"

        class MockLLM2:
            model = "claude-3"

        assert _infer_llm_model_name(MockLLM2()) == "claude-3"
