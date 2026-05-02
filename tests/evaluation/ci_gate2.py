"""Gate 2 CI helper — run smoke scenarios and log judge scores.

This module mirrors the existing Gate 2 smoke pytest coverage but emits a
score for each scenario after the harness completes. The score is advisory and
does not change the pass/fail gate yet.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from tests.evaluation.runner import (
    EvalResult,
    EvalScenario,
    ModelConfig,
    load_all_scenarios,
    run_scenario,
    smoke_models,
)
from tests.quality.judge import score_scenario

_DEFAULT_JUDGE_MODEL = "claude-sonnet-4-6"


def score_result(
    scenario: EvalScenario,
    result: EvalResult,
    judge_model: str = _DEFAULT_JUDGE_MODEL,
) -> float:
    """Score one harness result using the Gate 2 judge."""
    payload: dict[str, Any] = result.to_dict()
    payload["scenario"] = asdict(scenario)
    return score_scenario(payload, judge_model=judge_model)


def run_gate2_smoke(
    scenarios: list[EvalScenario] | None = None,
    models: list[ModelConfig] | None = None,
    judge_model: str = _DEFAULT_JUDGE_MODEL,
    emit: Callable[[str], None] = print,
) -> int:
    """Run the Gate 2 smoke subset and log the judge score for each result.

    Returns:
        0 when all executed smoke scenarios pass, 1 when any executed smoke
        scenario fails. Scoring failures are logged but do not fail the job.
    """
    smoke_scenarios = (
        scenarios
        if scenarios is not None
        else [s for s in load_all_scenarios() if "smoke" in s.tags or not s.tags]
    )
    smoke_models_list = models if models is not None else smoke_models()

    any_failures = False
    for scenario in smoke_scenarios:
        for model in smoke_models_list:
            if not os.environ.get(model.env_key):
                emit(
                    f"[gate2] SKIP {scenario.id}__{model.id} " f"(missing env key {model.env_key})"
                )
                continue

            result = run_scenario(scenario, model)
            score = score_result(scenario, result, judge_model=judge_model)
            emit(
                "[gate2] "
                f"{scenario.id}__{model.id} "
                f"passed={result.passed} "
                f"score={score:.2f} "
                f"tools={len(result.tool_calls_made)} "
                f"turns={result.turns_used} "
                f"error={result.error or 'none'}"
            )
            if not result.passed:
                any_failures = True

    return 1 if any_failures else 0


def main() -> int:
    """CLI entry point for the Gate 2 CI smoke runner."""
    return run_gate2_smoke()


if __name__ == "__main__":
    raise SystemExit(main())
