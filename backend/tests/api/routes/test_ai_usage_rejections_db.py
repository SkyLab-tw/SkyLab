"""A27（真實 DB）：排隊被拒的批次一次交易寫入、用量統計歸在 error；401／403／429 不寫入。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, col, func, select

from app.core import metrics
from app.core.config import settings
from app.models import AIAPICredential, AIAPIUsage, get_datetime_utc
from app.services.llm_gateway import ai_usage_export, usage_batch
from tests.api.routes.test_ai_auth_cache import (  # noqa: F401 - pytest fixtures
    SQLCounter,
    _chat,
    model_limits,
    sql,
    upstream,
)
from tests.api.routes.test_ai_proxy_routes import _issue_ai_api_key

CODES = ["queue_timeout", "queue_full", "queue_displaced", "queue_overloaded"]


def _row(user_id: uuid.UUID, credential_id: uuid.UUID, code: str) -> dict[str, Any]:
    now = get_datetime_utc()
    return {
        "user_id": user_id,
        "credential_id": credential_id,
        "model_name": "node-model-a",
        "call_type": "chat_completion",
        "request_id": f"{code}-{uuid.uuid4().hex[:8]}",
        "request_duration_ms": 5,
        "stream": False,
        "status": "cancelled" if code == "queue_cancelled" else "error",
        "error_message": code,
        "started_at": now,
        "completed_at": now,
        "input_tokens": 0,
        "output_tokens": 0,
    }


def _count(db: Session, user_id: uuid.UUID, status: str | None) -> int:
    return ai_usage_export.count_rows(
        session=db,
        start_date=None,
        end_date=get_datetime_utc(),
        source="api_key",
        status=status,
        model_name=None,
        call_type=None,
        user_id=user_id,
    )


def test_a_batch_is_one_insert_and_counts_as_error(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    sql: SQLCounter,  # noqa: F811
) -> None:
    _key, credential_id, _headers = _issue_ai_api_key(
        client=client, db=db, superuser_token_headers=superuser_token_headers
    )
    credential = db.get(AIAPICredential, credential_id)
    assert credential is not None
    user_id = credential.user_id
    rows = [
        _row(user_id, credential_id, CODES[index % 4])
        for index in range(usage_batch.BATCH_SIZE - 1)
    ] + [_row(user_id, credential_id, "queue_cancelled")]
    sql.statements.clear()

    assert usage_batch.insert_rows(rows)

    assert len(sql.usage_inserts()) == 1  # psycopg 合併成一個多列 INSERT
    assert _count(db, user_id, None) == usage_batch.BATCH_SIZE
    assert _count(db, user_id, "error") == usage_batch.BATCH_SIZE - 1
    assert _count(db, user_id, "cancelled") == 1
    codes = db.exec(
        select(AIAPIUsage.error_message, func.count())
        .where(col(AIAPIUsage.user_id) == user_id)
        .where(col(AIAPIUsage.status) == "error")
        .group_by(AIAPIUsage.error_message)
    ).all()
    assert {code for code, _ in codes} == set(CODES)


def _http_count(status: int) -> float:
    return sum(
        sample.value
        for family in metrics.REQUEST_COUNT.collect()
        for sample in family.samples
        if sample.name.endswith("_total")
        and sample.labels.get("status") == str(status)
        and "/ai-proxy/" in sample.labels.get("path", "")
    )


def _total_rows(db: Session) -> int:
    db.expire_all()
    return db.exec(select(func.count()).select_from(AIAPIUsage)).one()


def test_auth_model_and_quota_rejections_write_no_rows(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    upstream: dict[str, Any],  # noqa: F811
    model_limits: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 緩衝寫入要等 1 秒或滿 100 筆才落 DB，單純比列數抓不到經緩衝的入帳；
    # 直接攔住 RejectionBuffer.add，三個拒絕都不能呼叫它。
    buffered: list[dict[str, Any]] = []

    def _record_add(self: usage_batch.RejectionBuffer, row: dict[str, Any]) -> bool:
        buffered.append(row)
        return True

    monkeypatch.setattr(usage_batch.RejectionBuffer, "add", _record_add)

    api_key, _credential_id, _headers = _issue_ai_api_key(
        client=client,
        db=db,
        superuser_token_headers=superuser_token_headers,
        ai_rpm_override=1,  # 200 用掉 1 點；下線的 403 不扣點，之後回 429
    )
    assert _chat(client, api_key, "node-model-a") == 200
    before = _total_rows(db)

    rejections: list[tuple[int, Callable[[], int]]] = [
        (401, lambda: _chat(client, "ccai_" + "x" * 40, "node-model-a")),
        (403, lambda: _chat(client, api_key, "gemma")),
        (429, lambda: _chat(client, api_key, "node-model-a")),
    ]
    for status, call in rejections:
        count = _http_count(status)
        assert call() == status
        assert _http_count(status) == count + 1

    assert buffered == []
    assert _total_rows(db) == before
