"""Shared request helpers and adherence evidence for template planning."""

from __future__ import annotations

import json
from typing import Any

from app.ai.role_contracts import TurnContext
from app.ai.template_recommendation.schemas import ChatRequest
from app.ai.utils import ensure_form_context_within_limits

_CLIENT_OPTION_FIELDS = {
    "gpu_options",
    "lxc_os_options",
    "vm_os_options",
    "resource_options_from_client",
}


def chat_form_snapshot(request: ChatRequest) -> dict[str, Any] | None:
    """Client form values are context; option inventories come from the backend."""
    form = request.form_context
    snapshot = (
        form.model_dump(mode="json", exclude=_CLIENT_OPTION_FIELDS) if form else None
    )
    ensure_form_context_within_limits(json.dumps(snapshot or {}, ensure_ascii=False))
    return snapshot


def latest_user_request(request: ChatRequest) -> str:
    return next(
        (
            message.content.strip()
            for message in reversed(request.messages)
            if message.role == "user"
        ),
        "",
    )


def template_adherence_facts(
    *,
    phase: str,
    scope_ref: str,
    evidence: dict[str, Any],
    allowed_actions: tuple[str, ...] = (),
) -> dict[str, Any]:
    context = TurnContext(
        role_id="template_recommendation",
        phase=phase,
        scope_ref=scope_ref,
        allowed_actions=allowed_actions,
    )
    return {"turn_context": context.as_facts(), "evidence": evidence}
