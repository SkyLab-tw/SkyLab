"""Coverage tests for app.ai.monitoring best-effort helpers."""

from types import SimpleNamespace
from typing import Any

import pytest

from app.ai import monitoring


def test_observation_swallows_metric_and_log_failures(monkeypatch) -> None:
    def broken_labels(**_kwargs):
        raise RuntimeError("metrics down")

    def broken_info(*_args, **_kwargs):
        raise RuntimeError("logger down")

    monkeypatch.setattr(
        monitoring.core_metrics,
        "AI_WORKFLOWS",
        SimpleNamespace(labels=broken_labels),
    )
    errors: list[str] = []
    monkeypatch.setattr(
        monitoring,
        "logger",
        SimpleNamespace(
            info=broken_info,
            exception=lambda message, *args: errors.append(message % args),
        ),
    )

    with monitoring.AIWorkflowObservation(route="/x", model="m") as observation:
        observation.outcome = "success"
    assert observation.outcome == "success"
    assert errors == ["Failed to record AI workflow metric: route=/x"]


def test_token_count_and_duration_fallbacks() -> None:
    assert monitoring._token_count({"prompt_tokens": "bad"}, "prompt_tokens") == 0
    assert monitoring._duration_ms(None) is None
    assert monitoring._duration_ms({}) is None
    assert monitoring._duration_ms({"elapsed_seconds": None}) is None
    assert monitoring._duration_ms({"elapsed_seconds": "oops"}) is None
    assert monitoring._duration_ms({"elapsed_seconds": 1.5}) == 1500


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (
            {"prompt_tokens": "x", "completion_tokens": "x", "total_tokens": "x"},
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        ),
        (
            {"prompt_tokens": 10, "completion_tokens": "x", "total_tokens": 15},
            {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 15},
        ),
        (
            {"prompt_tokens": "bad", "completion_tokens": 5, "total_tokens": 15},
            {"prompt_tokens": 0, "completion_tokens": 5, "total_tokens": 15},
        ),
        (
            {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": "bad"},
            {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
        ),
        (
            {
                "prompt_tokens": [1],
                "completion_tokens": {"a": 1},
                "total_tokens": "12.5",
            },
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        ),
    ],
)
def test_usage_metrics_tolerates_non_numeric_token_counts(
    usage: dict[str, Any], expected: dict[str, int]
) -> None:
    metrics = monitoring.usage_metrics({"model": "served-model", "usage": usage}, 0.5)
    assert metrics["prompt_tokens"] == expected["prompt_tokens"]
    assert metrics["completion_tokens"] == expected["completion_tokens"]
    assert metrics["total_tokens"] == expected["total_tokens"]
    assert metrics["usage_reported"] is False
    assert metrics["response_model"] == "served-model"
