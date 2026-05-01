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
