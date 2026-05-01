"""Recovery node factories for phantom and action-intent retries."""

from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.messages.modifier import RemoveMessage

from src.agent.core import CogtrixState
from src.logging_config import get_logger


def build_handle_phantom_node(
    phantom_count: list[int],
    max_retries: int,
    logger: Callable[[], Any] = get_logger,
) -> Callable[[CogtrixState], dict]:
    """Build the phantom-recovery node bound to the run-local retry counter."""

    def handle_phantom(state: CogtrixState) -> dict:
        phantom_count[0] += 1
        msgs = state["messages"]
        last = msgs[-1]
        log = logger()
        log.warning(
            "Phantom tool call detected, attempt %d/%d. Injecting hint.",
            phantom_count[0],
            max_retries,
        )
        if phantom_count[0] > max_retries:
            return {
                "messages": [
                    RemoveMessage(id=last.id),
                    AIMessage(
                        content=(
                            "I encountered persistent formatting issues with tool calls "
                            "and could not complete the request. Please try rephrasing "
                            "your question, or I can try to answer based on what I know."
                        )
                    ),
                ]
            }
        return {
            "messages": [
                RemoveMessage(id=last.id),
                HumanMessage(
                    content=(
                        "Your last tool call could not be parsed by the server. "
                        "Please retry with the normal structured tool-call format, "
                        "or provide your answer directly if you do not need tools."
                    )
                ),
            ]
        }

    return handle_phantom


def build_handle_action_intent_node(
    action_intent_count: list[int],
    max_retries: int,
    logger: Callable[[], Any] = get_logger,
) -> Callable[[CogtrixState], dict]:
    """Build the action-intent recovery node bound to the run-local retry counter."""

    def handle_action_intent(state: CogtrixState) -> dict:
        action_intent_count[0] += 1
        log = logger()
        log.warning(
            "Action-intent without tool call detected, attempt %d/%d. Injecting nudge.",
            action_intent_count[0],
            max_retries,
        )
        if action_intent_count[0] > max_retries:
            # Give up and let the model's last response stand as-is.
            return {"messages": []}
        return {
            "messages": [
                HumanMessage(
                    content=(
                        "You described an action but did not call any tools. "
                        "Please proceed now: call the appropriate tool(s) to carry "
                        "out what you described, rather than explaining it in text."
                    )
                )
            ]
        }

    return handle_action_intent
