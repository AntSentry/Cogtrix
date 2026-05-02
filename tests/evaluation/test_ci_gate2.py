"""Tests for Gate 2 CI smoke runner."""

from __future__ import annotations

from tests.evaluation.ci_gate2 import run_gate2_smoke, score_result
from tests.evaluation.runner import EvalResult, EvalScenario, ModelConfig


def _scenario() -> EvalScenario:
    return EvalScenario(
        id="procurement_po_approval_basic",
        domain="procurement",
        title="PO approval",
        description="Create a PO from a supplier quote.",
        user_prompt="Create a PO.",
        system_prompt="You are Cogtrix.",
        tools_required=["create_po"],
        expected_outcome="PO created.",
        success_criteria=["contains:PO created"],
    )


def _model() -> ModelConfig:
    return ModelConfig(
        id="mock",
        provider="anthropic",
        display_name="Mock",
        tier="smoke",
        smoke=True,
        env_key="MOCK_API_KEY",
        model_id="mock-model",
    )


def _result(passed: bool = True) -> EvalResult:
    return EvalResult(
        scenario_id="procurement_po_approval_basic",
        model_id="mock",
        model_display_name="Mock",
        passed=passed,
        tool_calls_made=["create_po"],
        tool_calls_required=["create_po"],
        turns_used=2,
        elapsed_seconds=0.1,
        final_response="PO created.",
    )


def test_score_result_uses_dict_payload(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_score_scenario(payload, judge_model="claude-sonnet-4-6"):
        captured["payload"] = payload
        captured["judge_model"] = judge_model
        return 0.75

    monkeypatch.setattr("tests.evaluation.ci_gate2.score_scenario", fake_score_scenario)

    assert score_result(_scenario(), _result(), judge_model="custom-judge") == 0.75
    assert captured["judge_model"] == "custom-judge"
    assert captured["payload"]["scenario"]["id"] == "procurement_po_approval_basic"
    assert captured["payload"]["scenario"]["tools_required"] == ["create_po"]


def test_run_gate2_smoke_logs_scores_and_failure(monkeypatch) -> None:
    monkeypatch.setenv("MOCK_API_KEY", "value")

    logs: list[str] = []
    monkeypatch.setattr(
        "tests.evaluation.ci_gate2.run_scenario", lambda scenario, model: _result(False)
    )
    monkeypatch.setattr(
        "tests.evaluation.ci_gate2.score_result",
        lambda scenario, result, judge_model="claude-sonnet-4-6": 0.25,
    )

    exit_code = run_gate2_smoke(
        scenarios=[_scenario()],
        models=[_model()],
        emit=logs.append,
    )

    assert exit_code == 1
    assert logs
    assert "score=0.25" in logs[0]
    assert "passed=False" in logs[0]
