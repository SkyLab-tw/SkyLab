"""Coverage tests for app.ai.role_contracts invariants."""

import pytest

from app.ai.role_contracts import (
    AdherenceReason,
    AdherenceResult,
    AdherenceVerdict,
    OutputMode,
    RoleContract,
    TurnContext,
)


@pytest.mark.parametrize("field", ["role_id", "contract_version", "fallback_key"])
def test_role_contract_rejects_blank_fields(field: str) -> None:
    values = {
        "role_id": "pve_log",
        "output_mode": OutputMode.MODEL_FREE_TEXT,
        "contract_version": "v1",
        "fallback_key": "key",
    }
    values[field] = "  "
    with pytest.raises(ValueError, match=f"{field} must not be blank"):
        RoleContract(**values)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"phase": " "}, "identity fields"),
        ({"target_revision": -1}, "target_revision"),
        ({"candidate_target_ids": ("a", "a")}, "candidate_target_ids"),
        ({"allowed_actions": ("x", "x")}, "allowed_actions"),
    ],
)
def test_turn_context_validation(kwargs: dict, message: str) -> None:
    base = {"role_id": "r", "phase": "p", "scope_ref": "s"}
    base.update(kwargs)
    with pytest.raises(ValueError, match=message):
        TurnContext(**base)


def test_adherence_result_rejects_negative_usage() -> None:
    with pytest.raises(ValueError, match="token usage"):
        AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE, prompt_tokens=-1)
    with pytest.raises(ValueError, match="elapsed_seconds"):
        AdherenceResult(
            AdherenceVerdict.ALLOW, AdherenceReason.NONE, elapsed_seconds=-0.5
        )



