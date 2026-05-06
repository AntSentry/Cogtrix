"""Gate 2 end-to-end integration test — runner → judge → dashboard.

Exercises the full evaluation pipeline with mocked LLMs and real scenario
YAMLs.  No live API calls are made.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from tests.evaluation.dashboard import generate_dashboard
from tests.evaluation.judge import judge_response, judge_result
from tests.evaluation.runner import (
    ModelConfig,
    load_all_scenarios,
    run_scenario,
    save_results,
)

# ── Helpers ──────────────────────────────────────────────────────────────────


@dataclass
class _ScriptedLLM:
    """Deterministic mock LLM that yields responses in order.

    Supports ``bind_tools`` so it can be wired into ``build_agent_graph``.
    """

    responses: list[AIMessage]
    prompts: list[str] = field(default_factory=list)
    _idx: int = 0

    def __copy__(self) -> _ScriptedLLM:
        return self

    def bind_tools(self, tools: list[Any], **kwargs: Any) -> _ScriptedLLM:
        return self

    def invoke(self, messages: list[Any], config: Any = None) -> AIMessage:
        prompt = messages[0].content if messages else ""
        self.prompts.append(str(prompt))
        if self._idx >= len(self.responses):
            raise AssertionError(
                f"Unexpected LLM call #{self._idx + 1} "
                f"(only {len(self.responses)} responses scripted)"
            )
        msg = self.responses[self._idx]
        self._idx += 1
        return msg


def _make_mock_model_config(model_id: str = "mock-model") -> ModelConfig:
    """Return a minimal ModelConfig for mocked runs."""
    return ModelConfig(
        id=model_id,
        provider="openai",
        display_name="Mock",
        tier="test",
        smoke=True,
        env_key="MOCK_API_KEY",
        model_id="mock-model",
    )


def _responses_for_scenario(scenario: Any) -> list[AIMessage]:
    """Build mock LLM responses that call all required tools then reply."""
    tool_names = scenario.tools_required
    responses: list[AIMessage] = []
    for tname in tool_names:
        responses.append(
            AIMessage(
                content="",
                tool_calls=[{"name": tname, "args": {"query": ""}, "id": f"call_{tname}"}],
            )
        )
    # Final text must contain every "contains:" success-criterion keyword
    # so the runner's binary check marks the scenario as passed.
    keywords = []
    for criterion in scenario.success_criteria:
        if criterion.startswith("contains:"):
            keywords.append(criterion[len("contains:") :].strip())
    final_text = " ".join(keywords) if keywords else "Done."
    responses.append(AIMessage(content=final_text))
    return responses


# ── Tests ────────────────────────────────────────────────────────────────────


def test_all_scenarios_loaded() -> None:
    """The 5 Finance/Procurement Gate 2 YAMLs are discoverable."""
    scenarios = load_all_scenarios()
    ids = {s.id for s in scenarios}
    assert ids == {
        "procurement_po_approval_basic",
        "procurement_supplier_registration",
        "procurement_three_quote_comparison",
        "finance_invoice_approval_workflow",
        "finance_budget_variance_report",
    }


def test_pipeline_end_to_end(tmp_path: Path) -> None:
    """Full pipeline: runner → judge → dashboard with mocked LLMs."""
    scenarios = load_all_scenarios()
    # Pick the procurement smoke scenario (fewest tools → shortest mock chain)
    scenario = next(s for s in scenarios if s.id == "procurement_po_approval_basic")

    # 1. Runner — mock the agent LLM
    runner_llm = _ScriptedLLM(_responses_for_scenario(scenario))
    model = _make_mock_model_config()

    with patch.dict("os.environ", {"MOCK_API_KEY": "fake-key"}):
        with patch("tests.evaluation.runner._build_llm", return_value=runner_llm):
            result = run_scenario(scenario, model)

    assert result.error is None
    assert result.passed is True
    assert set(result.tool_calls_made) == set(scenario.tools_required)
    assert result.scenario_id == scenario.id

    # 2. Judge — mock the judge LLM (MagicMock so invoke can be called repeatedly)
    judge_llm = MagicMock()
    judge_llm.invoke.return_value = MagicMock(
        content=json.dumps({"score": 0.9, "reason": "all criteria met"})
    )
    mock_judge_cfg = _make_mock_model_config("judge-model")

    with patch.dict("os.environ", {"MOCK_API_KEY": "fake-key"}):
        with patch("tests.evaluation.judge._build_llm", return_value=judge_llm):
            with patch(
                "tests.evaluation.judge.get_model",
                return_value=mock_judge_cfg,
            ):
                score = judge_response(scenario, result, judge_model="judge-model")
                assert score == pytest.approx(0.9)

                judged = judge_result(scenario, result, judge_model="judge-model")

    assert judged.passed is True
    assert "judge_score=0.90" in judged.notes

    # 3. Dashboard — write JSONL and generate report
    results_dir = tmp_path / "results" / "v0.8.0"
    results_dir.mkdir(parents=True)
    save_results([judged], results_dir / "mock-model.jsonl")

    output_md = tmp_path / "report.md"
    output_csv = tmp_path / "report.csv"

    generate_dashboard(results_dir, output_md, output_csv)

    md = output_md.read_text()
    assert judged.model_display_name in md
    assert "100% ✓" in md  # pass indicator

    with open(output_csv, newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["model"] == "Mock"
    assert rows[0]["overall"] == "100.0"


def test_run_scenario_forwards_active_key_to_build_llm() -> None:
    """run_scenario must pass active_key into _build_llm so OpenRouter / Cerebras
    routing actually takes effect. Without this, the model falls through to its
    native env_key (e.g. ANTHROPIC_API_KEY) and fails when only OPENROUTER_API_KEY
    is set in CI."""
    scenarios = load_all_scenarios()
    scenario = next(s for s in scenarios if s.id == "procurement_po_approval_basic")

    runner_llm = _ScriptedLLM(_responses_for_scenario(scenario))
    # Anthropic-style model with no native key in env — only the active key works.
    model = ModelConfig(
        id="claude-sonnet-4-6",
        provider="anthropic",
        display_name="Claude Sonnet 4.6",
        tier="A",
        smoke=True,
        env_key="ANTHROPIC_API_KEY",
        model_id="claude-sonnet-4-6",
        openrouter_model_id="anthropic/claude-sonnet-4-6",
    )

    captured: dict[str, Any] = {}

    def fake_build_llm(model_arg: ModelConfig, **kwargs: Any) -> Any:
        captured["active_key"] = kwargs.get("active_key")
        return runner_llm

    # Note: ANTHROPIC_API_KEY is intentionally absent from the environment so
    # any fallback to native routing would raise OSError before _build_llm is
    # called the second time.
    with patch.dict("os.environ", {}, clear=False):
        with patch("tests.evaluation.runner._build_llm", side_effect=fake_build_llm):
            run_scenario(scenario, model, active_key=("OPENROUTER_API_KEY", "or-test-key"))

    assert captured["active_key"] == ("OPENROUTER_API_KEY", "or-test-key"), (
        "run_scenario dropped active_key when calling _build_llm — "
        "models will fall back to native env keys and fail when only the "
        "priority key (e.g. OPENROUTER_API_KEY) is set."
    )


def test_check_success_criteria_searches_tool_calls() -> None:
    """Success criteria like ``contains: classify_invoice`` reference tool names
    that never appear in the natural-language reply. The check must include
    tool call names and arguments in the haystack."""
    from tests.evaluation.runner import _check_success_criteria_failed

    messages = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "classify_invoice",
                    "args": {"amount": 12500, "vendor": "Acme Supplies"},
                    "id": "call_1",
                }
            ],
        ),
        AIMessage(content="I've classified the invoice and routed it to the VP."),
    ]
    final_text = "I've classified the invoice and routed it to the VP."

    # Tool name is in tool_calls, not in the text — must still match.
    criteria_pass = [
        "contains: classify_invoice",
        "contains: 12500",
        "contains: Acme Supplies",
        "contains: VP",
        "not_contains: error",
    ]
    assert _check_success_criteria_failed(criteria_pass, final_text, messages) is False

    # A criterion that nothing satisfies still fails.
    assert (
        _check_success_criteria_failed(["contains: nonexistent_keyword"], final_text, messages)
        is True
    )

    # not_contains must also scan tool args.
    assert (
        _check_success_criteria_failed(["not_contains: Acme Supplies"], final_text, messages)
        is True
    )


def test_check_success_criteria_normalizes_decimal_zeros() -> None:
    """JSON parses ``487.50`` as Python float ``487.5``; ``str(float)`` then
    normalizes to ``"487.5"``. The criteria check must treat ``487.50`` and
    ``487.5`` as equivalent so YAML scenarios stay readable."""
    from tests.evaluation.runner import _check_success_criteria_failed

    messages = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "create_po",
                    "args": {"total": 487.50, "unit_price": 9.75, "quantity": 50},
                    "id": "c1",
                }
            ],
        ),
        AIMessage(content="PO created."),
    ]
    # YAML keeps the human-readable cents: 487.50.  Tool call serializes to 487.5.
    criteria = [
        "contains: 487.50",
        "contains: 9.75",
        "contains: 50",
    ]
    assert _check_success_criteria_failed(criteria, "PO created.", messages) is False


def test_pipeline_with_failed_scenario(tmp_path: Path) -> None:
    """A scenario that fails runner checks still flows through judge+dashboard."""
    scenarios = load_all_scenarios()
    scenario = next(s for s in scenarios if s.id == "procurement_po_approval_basic")

    # Agent LLM calls no required tools — immediate text-only response
    runner_llm = _ScriptedLLM(
        [
            AIMessage(content="Incomplete response missing keywords."),
        ]
    )
    model = _make_mock_model_config()

    with patch.dict("os.environ", {"MOCK_API_KEY": "fake-key"}):
        with patch("tests.evaluation.runner._build_llm", return_value=runner_llm):
            result = run_scenario(scenario, model)

    assert result.passed is False
    assert result.tool_selection_rate == 0.0

    # Judge falls back to heuristic (no tools called → 0.0)
    mock_judge_cfg = _make_mock_model_config("judge-model")
    with patch("tests.evaluation.judge.get_model", return_value=mock_judge_cfg):
        score = judge_response(scenario, result, judge_model="judge-model")
    assert score == pytest.approx(0.0)

    with patch("tests.evaluation.judge.get_model", return_value=mock_judge_cfg):
        judged = judge_result(scenario, result, judge_model="judge-model")
    assert judged.passed is False

    results_dir = tmp_path / "results" / "v0.8.0"
    results_dir.mkdir(parents=True)
    save_results([judged], results_dir / "mock-model.jsonl")

    output_md = tmp_path / "report.md"
    output_csv = tmp_path / "report.csv"

    generate_dashboard(results_dir, output_md, output_csv)

    md = output_md.read_text()
    assert judged.model_display_name in md
    assert "0% ⚠" in md  # fail indicator

    with open(output_csv, newline="") as f:
        rows = list(csv.DictReader(f))
    assert rows[0]["overall"] == "0.0"
