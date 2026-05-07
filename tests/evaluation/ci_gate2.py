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
    _KEY_COVERS,
    _KEY_PRIORITY,
    EvalResult,
    EvalScenario,
    ModelConfig,
    _is_auth_or_quota_error,
    load_all_scenarios,
    run_scenario,
    smoke_models,
)
from tests.quality.judge import score_scenario

_DEFAULT_JUDGE_MODEL = "claude-sonnet-4-6"

# Judge score at or above this threshold is treated as pass. Mirrors the 0.5
# cutoff used by tests/evaluation/judge.py:judge_result. The runner's binary
# substring heuristic in EvalResult.passed is too brittle for natural-language
# variation across models (e.g. "VP" vs "Vice President", "$12,500" vs "12500"),
# so we defer to the judge as the authoritative pass/fail signal.
_JUDGE_PASS_THRESHOLD = 0.5


def _eligible_models(
    models: list[ModelConfig],
    active_key: tuple[str, str] | None,
) -> list[ModelConfig]:
    """Filter models to those reachable via the active priority key.

    - OPENROUTER_API_KEY → all models that have openrouter_model_id
    - CEREBRAS_API_KEY   → models whose env_key is CEREBRAS_API_KEY
    - Other native keys  → models whose env_key matches
    - No key             → empty list (all scenarios skipped)
    """
    if active_key is None:
        return []
    key_name, _ = active_key
    covers = _KEY_COVERS.get(key_name, set())
    if "*" in covers:
        # OpenRouter: include any model that has an openrouter_model_id
        return [m for m in models if m.openrouter_model_id]
    return [m for m in models if m.env_key in covers]


def score_result(
    scenario: EvalScenario,
    result: EvalResult,
    judge_model: str = _DEFAULT_JUDGE_MODEL,
) -> float:
    """Score one harness result using the Gate 2 judge."""
    payload: dict[str, Any] = result.to_dict()
    payload["scenario"] = asdict(scenario)
    return score_scenario(payload, judge_model=judge_model)


def _is_transient_error(exc: Exception) -> bool:
    """Return True for timeout, connection, or temporary provider errors."""
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in (
            "timeout",
            "timed out",
            "connection",
            "connect",
            "temporary",
            "503",
            "502",
            "504",
            "429",
            "rate limit",
            "too many requests",
        )
    )


def _try_run_with_key(
    scenario: EvalScenario,
    model: ModelConfig,
    key: tuple[str, str],
    emit: Callable[[str], None],
    max_retries: int = 1,
) -> EvalResult | None:
    """Attempt to run scenario+model with one key. Returns None on auth/quota error.

    Retries once on transient errors (timeout, connection, rate-limit) to
    reduce flakiness from temporary provider issues (see issue #1124).

    Auth/quota errors take two shapes:

    1. The exception bubbles out of ``run_scenario`` (rare — most providers
       error inside ``graph.invoke``).
    2. ``run_scenario`` catches the provider exception and returns an
       ``EvalResult`` with ``error`` populated (the common case for OpenRouter
       402, OpenAI 401, etc.).

    Both cases must trigger fallback to the next priority key.
    """
    for attempt in range(max_retries + 1):
        try:
            result = run_scenario(scenario, model, active_key=key)
        except Exception as exc:
            if _is_auth_or_quota_error(exc):
                emit(f"[gate2] KEY_FAIL {key[0]} for {model.id}: {exc}")
                return None
            if attempt < max_retries and _is_transient_error(exc):
                emit(f"[gate2] RETRY {key[0]} for {model.id} (attempt {attempt + 1}): {exc}")
                continue
            raise

        if result.error and _is_auth_or_quota_error(Exception(result.error)):
            emit(f"[gate2] KEY_FAIL {key[0]} for {model.id}: {result.error}")
            return None
        if result.error and attempt < max_retries and _is_transient_error(Exception(result.error)):
            emit(f"[gate2] RETRY {key[0]} for {model.id} (attempt {attempt + 1}): {result.error}")
            continue
        return result
    # All retries exhausted — return the last result with error annotated.
    if result is not None and result.error:
        result.error = f"[retried {max_retries}x] {result.error}"
    return result


def run_gate2_smoke(
    scenarios: list[EvalScenario] | None = None,
    models: list[ModelConfig] | None = None,
    judge_model: str = _DEFAULT_JUDGE_MODEL,
    emit: Callable[[str], None] = print,
) -> int:
    """Run the Gate 2 smoke subset, trying API keys in priority order.

    Priority: OPENROUTER_API_KEY → CEREBRAS_API_KEY → DEEPSEEK_API_KEY
              → OPENAI_API_KEY → ANTHROPIC_API_KEY.

    The first key that is present AND works (no auth/quota error) is used for
    the entire run. If a key is present but fails (wrong key, no credits), the
    next key in order is tried. Scenarios are never run twice.

    Returns:
        0 — all executed scenarios passed (or all keys were exhausted → advisory skip).
        1 — at least one executed scenario failed.
    """
    smoke_scenarios = (
        scenarios
        if scenarios is not None
        else [s for s in load_all_scenarios() if "smoke" in s.tags or not s.tags]
    )
    all_smoke_models = models if models is not None else smoke_models()

    # Build the candidate key list from environment.
    candidate_keys: list[tuple[str, str]] = []
    for key_name in _KEY_PRIORITY:
        value = os.environ.get(key_name, "")
        if value:
            candidate_keys.append((key_name, value))

    if not candidate_keys:
        emit("[gate2] SKIP — no API key set in priority order: " + ", ".join(_KEY_PRIORITY))
        return 0

    any_failures = False

    for scenario in smoke_scenarios:
        for model in all_smoke_models:
            # Try each candidate key in order until one works.
            result: EvalResult | None = None
            for key in candidate_keys:
                eligible = _eligible_models([model], key)
                if not eligible:
                    emit(
                        f"[gate2] SKIP {scenario.id}__{model.id} (key {key[0]} cannot reach this model)"
                    )
                    continue
                result = _try_run_with_key(scenario, model, key, emit)
                if result is not None:
                    break  # key worked — use it

            if result is None:
                emit(f"[gate2] SKIP {scenario.id}__{model.id} (all keys exhausted or ineligible)")
                continue

            score = score_result(scenario, result, judge_model=judge_model)
            # Pass/fail uses the judge score (heuristic in EvalResult.passed is
            # too brittle for natural-language variation). A run with a non-empty
            # error is always a fail, regardless of score.
            final_passed = result.error is None and score >= _JUDGE_PASS_THRESHOLD
            emit(
                "[gate2] "
                f"{scenario.id}__{model.id} "
                f"passed={final_passed} "
                f"score={score:.2f} "
                f"tools={len(result.tool_calls_made)} "
                f"turns={result.turns_used} "
                f"error={result.error or 'none'}"
            )
            if not final_passed:
                any_failures = True

    return 1 if any_failures else 0


def main() -> int:
    """CLI entry point for the Gate 2 CI smoke runner."""
    return run_gate2_smoke()


if __name__ == "__main__":
    raise SystemExit(main())
