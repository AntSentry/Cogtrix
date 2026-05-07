"""
Gate 2 evaluation runner — execute domain scenarios against real Cogtrix+LLM stacks.

Gate 2 runs after Gate 1 (synthetic harness) passes. It tests the full agent
stack — tool calling, context management, MCP connections — with real LLMs and
Finance/Procurement domain scenarios.

Design decisions:
  - Trigger: manual + optional nightly after Gate 1 passes. NOT on every PR push
    (API cost ~$0.45/smoke run, ~$3/full matrix). Guard: --live flag in pytest.
  - Scoring: binary pass/fail per scenario (wrong approval chain = fail).
    Partial credit deferred to judge.py once domain rubrics are finalised.
  - Dashboard: internal Markdown/CSV only for now; extend to public "certified
    model" page once scoring is validated against real workflows.
  - Provider support: Anthropic, OpenAI, DeepSeek, OpenAI-compatible (Qwen,
    Kimi), Google. Each provider needs the matching env key in models.yaml.
"""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_MODELS_YAML = Path(__file__).parent / "models.yaml"
_SCENARIOS_DIR = Path(__file__).parent / "scenarios"


# ── Model config ─────────────────────────────────────────────────────────────


_KEY_PRIORITY = [
    "OPENROUTER_API_KEY",
    "CEREBRAS_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
]

_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_CEREBRAS_BASE_URL = "https://api.cerebras.ai/v1"

# Maps each priority key to the set of native env_keys it can satisfy.
# OPENROUTER_API_KEY can satisfy any model that has openrouter_model_id.
_KEY_COVERS: dict[str, set[str]] = {
    "OPENROUTER_API_KEY": {"*"},  # wildcard — covers all models via routing
    "CEREBRAS_API_KEY": {"CEREBRAS_API_KEY"},
    "DEEPSEEK_API_KEY": {"DEEPSEEK_API_KEY"},
    "OPENAI_API_KEY": {"OPENAI_API_KEY"},
    "ANTHROPIC_API_KEY": {"ANTHROPIC_API_KEY"},
}


def resolve_active_key() -> tuple[str, str] | None:
    """Return (key_name, api_key_value) for the first *present* key in priority order.

    Only checks that the env var is set and non-empty. Actual validity (wrong
    key, expired account, no credits) is determined at runtime during the first
    LLM call. Use try_keys_in_order() for full fallback behaviour.
    """
    for key_name in _KEY_PRIORITY:
        value = os.environ.get(key_name, "")
        if value:
            return key_name, value
    return None


def _is_auth_or_quota_error(exc: Exception) -> bool:
    """Return True when the exception signals an invalid key or quota exhaustion."""
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in (
            "401",
            "403",
            "authentication",
            "unauthorized",
            "invalid api key",
            "quota",
            "insufficient_quota",
            "credits",
            "billing",
            "payment",
            "no money",
            "account",
        )
    )


@dataclass
class ModelConfig:
    """Runtime config for a single model under test."""

    id: str
    provider: str
    display_name: str
    tier: str
    smoke: bool
    env_key: str
    model_id: str
    base_url: str | None = None
    openrouter_model_id: str | None = None


def load_model_registry(path: Path = _MODELS_YAML) -> list[ModelConfig]:
    """Load and parse models.yaml into ModelConfig objects."""
    with open(path) as f:
        data = yaml.safe_load(f)
    return [ModelConfig(**m) for m in data.get("models", [])]


def get_model(model_id: str) -> ModelConfig:
    """Return a ModelConfig by id or raise KeyError."""
    registry = load_model_registry()
    by_id = {m.id: m for m in registry}
    if model_id not in by_id:
        raise KeyError(f"Unknown model id '{model_id}'. Available: {sorted(by_id)}")
    return by_id[model_id]


def smoke_models() -> list[ModelConfig]:
    """Return all models flagged smoke=true in the registry."""
    return [m for m in load_model_registry() if m.smoke]


# ── Scenario config ───────────────────────────────────────────────────────────


@dataclass
class EvalScenario:
    """A single Finance/Procurement evaluation scenario."""

    id: str
    domain: str  # "procurement" | "finance"
    title: str
    description: str
    user_prompt: str
    system_prompt: str
    tools_required: list[str]
    expected_outcome: str
    success_criteria: list[str]
    max_turns: int = 20
    timeout_seconds: int = 120
    tags: list[str] = field(default_factory=list)
    budget_usd_estimate: float = 0.05


def load_scenario(path: Path) -> EvalScenario:
    """Load a scenario YAML file into an EvalScenario."""
    with open(path) as f:
        data = yaml.safe_load(f)
    return EvalScenario(**data)


def load_all_scenarios(domain: str | None = None) -> list[EvalScenario]:
    """Load all scenario YAMLs, optionally filtered by domain."""
    scenarios = []
    for yaml_file in sorted(_SCENARIOS_DIR.rglob("*.yaml")):
        # Skip models.yaml at root level
        if yaml_file.parent == Path(__file__).parent:
            continue
        try:
            s = load_scenario(yaml_file)
            if domain is None or s.domain == domain:
                scenarios.append(s)
        except Exception as exc:
            import warnings

            warnings.warn(f"Failed to load scenario {yaml_file}: {exc}", stacklevel=2)
    return scenarios


# ── Result dataclass ──────────────────────────────────────────────────────────


@dataclass
class EvalResult:
    """Result of running one scenario against one model."""

    scenario_id: str
    model_id: str
    model_display_name: str
    passed: bool
    tool_calls_made: list[str]
    tool_calls_required: list[str]
    turns_used: int
    elapsed_seconds: float
    final_response: str
    error: str | None = None
    notes: str = ""

    # Tier 1 metrics (parallel with Gate 1 synthetic harness)
    tool_selection_rate: float = 0.0  # % of required tools called
    task_completion: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "model_id": self.model_id,
            "model_display_name": self.model_display_name,
            "passed": self.passed,
            "tool_calls_made": self.tool_calls_made,
            "tool_calls_required": self.tool_calls_required,
            "turns_used": self.turns_used,
            "elapsed_seconds": self.elapsed_seconds,
            "final_response": self.final_response[:500],
            "error": self.error,
            "notes": self.notes,
            "tool_selection_rate": self.tool_selection_rate,
            "task_completion": self.task_completion,
        }


# ── LLM instantiation ─────────────────────────────────────────────────────────


def _build_llm(
    model: ModelConfig,
    temperature: float | None = None,
    active_key: tuple[str, str] | None = None,
) -> Any:
    """Return a LangChain-compatible LLM for the given model config.

    Args:
        model: Model configuration.
        temperature: Optional sampling temperature (0.0 = deterministic).
        active_key: (key_name, api_key_value) from resolve_active_key().
            When provided, this key takes precedence over the model's native
            env_key, routing through OpenRouter or Cerebras as appropriate.

    Raises:
        ImportError: If the required provider package is not installed.
        OSError: If no usable API key is available for this model.
    """
    from langchain_openai import ChatOpenAI

    kwargs: dict[str, Any] = {}
    if temperature is not None:
        kwargs["temperature"] = temperature

    # ── Route through the active priority key when available ──────────────────
    if active_key is not None:
        key_name, api_key = active_key

        if key_name == "OPENROUTER_API_KEY":
            or_model_id = model.openrouter_model_id or model.model_id
            return ChatOpenAI(
                model=or_model_id,
                api_key=api_key,
                base_url=_OPENROUTER_BASE_URL,
                **kwargs,
            )

        if key_name == "CEREBRAS_API_KEY":
            # Cerebras uses OpenAI-compatible API
            return ChatOpenAI(
                model=model.model_id,
                api_key=api_key,
                base_url=_CEREBRAS_BASE_URL,
                **kwargs,
            )

        # For all other priority keys (DEEPSEEK, OPENAI, ANTHROPIC),
        # fall through to native provider routing below using the resolved key.
    else:
        api_key = os.environ.get(model.env_key, "")

    if not api_key:
        raise OSError(f"Model '{model.id}' requires env var {model.env_key} to be set.")

    # ── Native provider routing ───────────────────────────────────────────────
    if model.provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(model=model.model_id, api_key=api_key, **kwargs)

    if model.provider == "openai":
        return ChatOpenAI(model=model.model_id, api_key=api_key, **kwargs)

    if model.provider == "openai_compatible":
        if not model.base_url:
            raise ValueError(f"Model '{model.id}' is openai_compatible but has no base_url.")
        return ChatOpenAI(model=model.model_id, api_key=api_key, base_url=model.base_url, **kwargs)

    if model.provider == "google":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(model=model.model_id, google_api_key=api_key, **kwargs)

    if model.provider == "deepseek":
        return ChatOpenAI(
            model=model.model_id,
            api_key=api_key,
            base_url="https://api.deepseek.com/v1",
            **kwargs,
        )

    raise ValueError(f"Unknown provider '{model.provider}' for model '{model.id}'.")


# ── Runner ────────────────────────────────────────────────────────────────────


def run_scenario(
    scenario: EvalScenario,
    model: ModelConfig,
    active_key: tuple[str, str] | None = None,
) -> EvalResult:
    """Run a single evaluation scenario against a real Cogtrix+LLM stack.

    This exercises the FULL Cogtrix agent graph — tool calling, context
    management, memory — with a live LLM.  It is intentionally NOT mocked
    (that is Gate 1's job).

    Args:
        scenario: The scenario to run.
        model: The model config to use.

    Returns:
        EvalResult capturing pass/fail, tool usage, and timing.
    """
    from langchain_core.messages import HumanMessage

    from src.orchestration.graph import build_agent_graph

    start = time.monotonic()

    # Build a minimal tool registry for the scenario.
    # Real MCP tools can be injected here when available; for the CI smoke
    # subset we use stub tools that signal their name in results.
    tool_stubs = _build_stub_tools(scenario.tools_required)

    try:
        llm = _build_llm(model, active_key=active_key)
    except (OSError, ImportError) as exc:
        return EvalResult(
            scenario_id=scenario.id,
            model_id=model.id,
            model_display_name=model.display_name,
            passed=False,
            tool_calls_made=[],
            tool_calls_required=scenario.tools_required,
            turns_used=0,
            elapsed_seconds=0.0,
            final_response="",
            error=str(exc),
        )

    try:
        graph = build_agent_graph(
            llm=llm,
            system_prompt=scenario.system_prompt,
            active_tools_list=list(tool_stubs.values()),
            available_tools=tool_stubs,
            registry=_make_registry(tool_stubs),
            approvals=set(),
            context_max_messages=scenario.max_turns * 3,
            context_compression=False,
            parallel_tool_execution=False,
        )

        # Enforce per-scenario timeout to prevent hung LLM calls from
        # exhausting the CI job budget (see issue #1124).
        timeout = getattr(scenario, "timeout_seconds", 120)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                graph.invoke,
                {"messages": [HumanMessage(content=scenario.user_prompt)]},
                config={"recursion_limit": scenario.max_turns * 5},
            )
            try:
                result = future.result(timeout=timeout)
            except FutureTimeoutError:
                raise TimeoutError(f"Scenario {scenario.id} timed out after {timeout}s") from None
        messages = result.get("messages", [])

    except Exception as exc:
        elapsed = time.monotonic() - start
        return EvalResult(
            scenario_id=scenario.id,
            model_id=model.id,
            model_display_name=model.display_name,
            passed=False,
            tool_calls_made=[],
            tool_calls_required=scenario.tools_required,
            turns_used=0,
            elapsed_seconds=elapsed,
            final_response="",
            error=str(exc),
        )

    elapsed = time.monotonic() - start

    # Collect tool calls from AIMessages.
    from langchain_core.messages import AIMessage

    tools_called = []
    for msg in messages:
        if isinstance(msg, AIMessage):
            for tc in msg.tool_calls or []:
                tools_called.append(tc["name"])

    final_text = ""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.content:
            final_text = str(msg.content)
            break

    required = set(scenario.tools_required)
    called_set = set(tools_called)
    selection_rate = len(called_set & required) / len(required) * 100 if required else 100.0
    task_completion = selection_rate >= 100.0

    passed = task_completion and not _check_success_criteria_failed(
        scenario.success_criteria, final_text, messages
    )

    return EvalResult(
        scenario_id=scenario.id,
        model_id=model.id,
        model_display_name=model.display_name,
        passed=passed,
        tool_calls_made=tools_called,
        tool_calls_required=scenario.tools_required,
        turns_used=sum(1 for m in messages if isinstance(m, AIMessage)),
        elapsed_seconds=elapsed,
        final_response=final_text,
        tool_selection_rate=selection_rate,
        task_completion=task_completion,
    )


def _normalize_decimals(text: str) -> str:
    """Strip trailing zeros from decimal literals so 487.50 ≡ 487.5.

    The LLM emits tool-call arguments via JSON; ``487.50`` and ``487.5`` are
    the same number in JSON, and ``str(float)`` always normalizes to ``487.5``.
    Without this normalization, YAML criteria like ``contains: 487.50`` would
    silently fail despite a correct tool call.
    """
    import re

    return re.sub(r"\d+\.\d+", lambda m: m.group(0).rstrip("0").rstrip("."), text)


def _check_success_criteria_failed(criteria: list[str], response: str, messages: list[Any]) -> bool:
    """Return True if any required success criterion is NOT met.

    Criteria are plain-English strings; this does simple substring matching
    against the agent's final text response, every called tool name, and
    every tool-call argument. Tool names like ``classify_invoice`` and
    structured args like ``amount=12500`` only appear in tool calls — not in
    the natural-language reply — so they must be included in the haystack.
    Full LLM-as-judge scoring is deferred to judge.py.
    """
    from langchain_core.messages import AIMessage

    haystack_parts: list[str] = [response]
    for msg in messages:
        if not isinstance(msg, AIMessage):
            continue
        for tc in msg.tool_calls or []:
            haystack_parts.append(str(tc.get("name", "")))
            args = tc.get("args")
            if isinstance(args, dict):
                for value in args.values():
                    haystack_parts.append(str(value))
            elif args is not None:
                haystack_parts.append(str(args))
    haystack = _normalize_decimals(" ".join(haystack_parts).lower())

    for criterion in criteria:
        if criterion.startswith("contains:"):
            keyword = _normalize_decimals(criterion[len("contains:") :].strip().lower())
            if keyword not in haystack:
                return True
        elif criterion.startswith("not_contains:"):
            keyword = _normalize_decimals(criterion[len("not_contains:") :].strip().lower())
            if keyword in haystack:
                return True
    return False


def _build_stub_tools(tool_names: list[str]) -> dict[str, Any]:
    """Build lightweight stub StructuredTools for CI smoke runs."""

    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel

    tools: dict[str, Any] = {}
    for name in tool_names:

        class _Input(BaseModel):
            query: str = ""

        def _fn(query: str = "", _name: str = name) -> str:
            return f"[stub result for {_name}: {query}]"

        _fn.__name__ = name
        stub = StructuredTool.from_function(
            func=_fn,
            name=name,
            description=f"Stub tool: {name}",
            args_schema=_Input,
        )
        tools[name] = stub
    return tools


def _make_registry(tools: dict[str, Any]) -> Any:
    """Create a minimal tool registry compatible with build_agent_graph."""
    from unittest.mock import MagicMock

    registry = MagicMock()
    registry.get_tool.side_effect = lambda name: tools.get(name)
    registry.list_tools.return_value = list(tools.values())
    return registry


# ── Batch runner ──────────────────────────────────────────────────────────────


def run_matrix(
    scenarios: list[EvalScenario],
    models: list[ModelConfig],
) -> list[EvalResult]:
    """Run all (scenario, model) combinations and return results."""
    results = []
    for scenario in scenarios:
        for model in models:
            result = run_scenario(scenario, model)
            results.append(result)
    return results


def save_results(results: list[EvalResult], path: Path) -> None:
    """Write results as JSON lines to *path*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for r in results:
            f.write(json.dumps(r.to_dict()) + "\n")


def load_results(path: Path) -> list[dict[str, Any]]:
    """Load results from a JSON lines file."""
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]
