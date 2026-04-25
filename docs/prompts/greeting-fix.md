# Fix: Agent Returning Empty Content for Simple Greetings

## Problem

When sending simple greetings like "Hello" to the agent, it returns empty content (`content=""`), triggering recovery flow instead of responding with a direct greeting.

## Evidence from Logs

```
2026-04-08 11:09:34.217 [DEBUG] [aee467f1] No AI content in 2 messages. Types: ['HumanMessage', 'AIMessage']
20266-04-08 11:09:34.217 [WARNING] [aee467f1] Agent returned empty content, attempting recovery
```

## Root Cause

The agent is producing `AIMessage` objects with `content=""` and `tool_calls=[...]` for simple greetings. According to the `extract_ai_content` function, tool-calling messages with empty content are skipped:

```python
# Thinking/reasoning content (Qwen3, QwQ, DeepSeek-R1, etc.)
# Only use this fallback for *final* messages — NOT for tool-calling messages.
# A tool-calling AIMessage has content="" plus tool_calls=[...]; its reasoning
# is just internal deliberation about which tool to invoke.
tool_calls = getattr(msg, "tool_calls", None)
has_tool_calls = bool(tool_calls)

if not has_tool_calls:
    additional = getattr(msg, "additional_kwargs", None)
    if additional and isinstance(additional, dict):
        reasoning = additional.get("reasoning_content") or additional.get("thinking")
        if reasoning and isinstance(reasoning, str) and reasoning.strip():
            return reasoning
```

The logic explicitly skips reasoning content when `has_tool_calls` is True, but the Gemma model is producing messages with both `content=""` AND `tool_calls=[...]` for greetings.

## Expected Behavior

According to the system prompt:
> For conversational messages, greetings, or questions answerable from training data (e.g. "hi", "how are you", "what is 2+2", "explain X"), respond directly without calling any tools.

The agent should:
1. Recognize greetings as conversational messages
2. NOT call any tools
3. Return a direct text response

## Solution Options

### Option 1: Update System Prompt (Recommended)
- Make the "When NOT to use tools" section more explicit
- Add explicit instruction: "For greetings like 'hi', 'hello', 'hey', always respond with a direct greeting without any tool calls"
- Add a specific example: "If the user says 'hi', respond with 'Hi there!' or similar greeting"

### Option 2: Fix extract_ai_content
- Allow reasoning content to be extracted even when `has_tool_calls` is True, if `content` is empty
- This would capture the model's internal reasoning that explains why it's returning empty content

### Option 3: Add Explicit "No Tool" Message Type
- Add a special message type for "no-op" responses
- Modify `extract_ai_content` to handle this case

## Implementation Plan

1. Update the `DEFAULT_SYSTEM_PROMPT` in `src/agent/core.py` to include explicit greeting instructions
2. Add test cases for simple greetings
3. Rebuild the Docker image and test with Gemma
4. Consider adding `extract_ai_content` improvement as backup

## Files to Modify

- `src/agent/core.py` - Update `DEFAULT_SYSTEM_PROMPT`
- `tests/` - Add regression tests for greeting responses
- Potentially `src/orchestration/runner.py` - Improve `extract_ai_content` for reasoning-only responses
