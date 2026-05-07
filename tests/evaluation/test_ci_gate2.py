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
        env_key="ANTHROPIC_API_KEY",
        model_id="mock-model",
        openrouter_model_id="anthropic/mock-model",
    )


def _result(passed: bool = True, error: str | None = None) -> EvalResult:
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
        error=error,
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
    # Isolate from real environment keys — only set the one we want.
    from tests.evaluation.runner import _KEY_PRIORITY

    for key in _KEY_PRIORITY:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-value")

    logs: list[str] = []
    monkeypatch.setattr(
        "tests.evaluation.ci_gate2.run_scenario",
        lambda scenario, model, active_key=None: _result(False),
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
    score_lines = [line for line in logs if "score=" in line]
    assert score_lines, f"No score line in logs{logs}"
    assert "score=0.25" in score_lines[0]
    assert "passed=False" in score_lines[0]


def test_run_gate2_smoke_uses_judge_score_for_pass_fail(monkeypatch) -> None:
    """Heuristic ``EvalResult.passed`` is too brittle (e.g. "VP" vs "Vice
    President"). When the judge gives a passing score (>= 0.5), the run is a
    pass even if the runner's substring check disagreed."""
    from tests.evaluation.runner import _KEY_PRIORITY

    for key in _KEY_PRIORITY:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-value")

    logs: list[str] = []
    monkeypatch.setattr(
        "tests.evaluation.ci_gate2.run_scenario",
        lambda scenario, model, active_key=None: _result(passed=False),
    )
    monkeypatch.setattr(
        "tests.evaluation.ci_gate2.score_result",
        lambda scenario, result, judge_model="claude-sonnet-4-6": 1.0,
    )

    exit_code = run_gate2_smoke(
        scenarios=[_scenario()],
        models=[_model()],
        emit=logs.append,
    )

    assert exit_code == 0, f"Judge score 1.0 should pass; logs={logs}"
    score_lines = [line for line in logs if "score=" in line]
    assert score_lines and "passed=True" in score_lines[0]


def test_run_gate2_smoke_falls_back_on_captured_auth_error(monkeypatch) -> None:
    """When ``run_scenario`` catches a 402/credits error and stuffs it into
    ``EvalResult.error``, ``_try_run_with_key`` must still recognize it and
    fall back to the next priority key — otherwise the entire scenario fails
    on the first key when a later key would have worked."""
    from tests.evaluation.runner import _KEY_PRIORITY

    for key in _KEY_PRIORITY:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-broke-value")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-good-value")

    # First call (OpenRouter) returns a 402-credits error in EvalResult.error.
    # Second call (the next eligible key, OpenAI) returns a clean pass.
    call_count = {"n": 0}

    def fake_run_scenario(scenario, model, active_key=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _result(
                passed=False,
                error=(
                    "Error code: 402 - {'error': {'message': "
                    "'This request requires more credits...'}}"
                ),
            )
        return _result(passed=True)

    logs: list[str] = []
    monkeypatch.setattr("tests.evaluation.ci_gate2.run_scenario", fake_run_scenario)
    monkeypatch.setattr(
        "tests.evaluation.ci_gate2.score_result",
        lambda scenario, result, judge_model="claude-sonnet-4-6": 1.0,
    )

    # Use an OpenAI-keyed model so OPENAI_API_KEY is eligible as the second key.
    openai_model = ModelConfig(
        id="gpt-4o",
        provider="openai",
        display_name="GPT-4o",
        tier="A",
        smoke=True,
        env_key="OPENAI_API_KEY",
        model_id="gpt-4o",
        openrouter_model_id="openai/gpt-4o",
    )

    exit_code = run_gate2_smoke(
        scenarios=[_scenario()],
        models=[openai_model],
        emit=logs.append,
    )

    assert (
        call_count["n"] == 2
    ), f"Expected fallback to second key (n=2 calls), got n={call_count['n']}. Logs: {logs}"
    assert exit_code == 0, f"Fallback path should succeed; logs={logs}"
    assert any(
        "KEY_FAIL" in line and "OPENROUTER_API_KEY" in line for line in logs
    ), f"Expected KEY_FAIL log for OpenRouter; logs={logs}"


def test_try_run_with_key_retries_on_transient_error(monkeypatch) -> None:
    """Transient errors (timeout, connection, rate-limit) should trigger one
    retry before giving up — this reduces flakiness from temporary provider
    issues (see issue #1124)."""
    from tests.evaluation.ci_gate2 import _try_run_with_key

    call_count = {"n": 0}

    def fake_run_scenario(scenario, model, active_key=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise TimeoutError("Connection timed out after 30s")
        return _result(passed=True)

    monkeypatch.setattr("tests.evaluation.ci_gate2.run_scenario", fake_run_scenario)

    logs: list[str] = []
    result = _try_run_with_key(
        _scenario(),
        _model(),
        ("ANTHROPIC_API_KEY", "sk-test"),
        emit=logs.append,
    )

    assert call_count["n"] == 2, f"Expected 2 calls (1 retry), got {call_count['n']}"
    assert result is not None
    assert result.passed is True
    assert any("RETRY" in line for line in logs), f"Expected RETRY log; logs={logs}"


def test_try_run_with_key_retries_on_transient_error_in_result(monkeypatch) -> None:
    """When ``run_scenario`` catches a transient error and stuffs it into
    ``EvalResult.error``, the retry logic must recognise it and retry."""
    from tests.evaluation.ci_gate2 import _try_run_with_key

    call_count = {"n": 0}

    def fake_run_scenario(scenario, model, active_key=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _result(
                passed=False,
                error="Rate limit exceeded: 429 Too Many Requests",
            )
        return _result(passed=True)

    monkeypatch.setattr("tests.evaluation.ci_gate2.run_scenario", fake_run_scenario)

    logs: list[str] = []
    result = _try_run_with_key(
        _scenario(),
        _model(),
        ("ANTHROPIC_API_KEY", "sk-test"),
        emit=logs.append,
    )

    assert call_count["n"] == 2, f"Expected 2 calls (1 retry), got {call_count['n']}"
    assert result is not None
    assert result.passed is True
    assert any("RETRY" in line for line in logs), f"Expected RETRY log; logs={logs}"
