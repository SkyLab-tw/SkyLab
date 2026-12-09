"""後台 AI 額度 API（資料庫測試）：模型每人上限端點、使用者 AI 額度覆寫（A5、A12）。"""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, delete, select

from app.core.config import settings
from app.models import AIModelLimit, AuditLog, QuotaConfig, User, UserRole
from app.services.llm_gateway import model_capacity as capacity_module
from app.services.llm_gateway.model_capacity import model_capacity
from app.services.resource import quota_service
from tests.utils.user import authentication_token_from_email, create_random_user

LIMITS = f"{settings.API_V1_STR}/quotas/ai-model-limits"
GLOBAL = f"{settings.API_V1_STR}/quotas/global"
USERS = f"{settings.API_V1_STR}/users"


@pytest.fixture
def clean_limits(db: Session) -> Generator[None, None, None]:
    db.exec(delete(AIModelLimit))
    db.commit()
    yield
    db.exec(delete(AIModelLimit))
    db.commit()


@pytest.fixture
def capacities(monkeypatch: pytest.MonkeyPatch) -> dict[str, int | None]:
    """gemma 沒設 rpm（容量走後備值 20），free 是 rpm: false 的不限速模型。"""
    table: dict[str, int | None] = {"fable-a": 60, "Fable-B": 30, "free": None}
    monkeypatch.setattr(
        model_capacity, "aliases", ["fable-a", "Fable-B", "gemma", "free"]
    )
    monkeypatch.setattr(model_capacity, "capacities", table)
    monkeypatch.setattr(capacity_module, "FALLBACK_RPM", 20)
    return table


@pytest.fixture
def teacher_headers(client: TestClient, db: Session) -> dict[str, str]:
    email = "ai-api-quota-teacher@example.com"
    headers = authentication_token_from_email(client=client, email=email, db=db)
    user = db.exec(select(User).where(User.email == email)).one()
    user.role = UserRole.teacher
    db.add(user)
    db.commit()
    return headers


def _put(client: TestClient, headers: dict[str, str], body: object):
    return client.put(LIMITS, headers=headers, json=body)


@pytest.mark.parametrize("user_rpm", [0, 3, 1000, None])
def test_put_accepts_valid_values(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    clean_limits: None,
    capacities: dict[str, int | None],
    db: Session,
    user_rpm: int | None,
) -> None:
    response = _put(
        client, superuser_token_headers, [{"model": "fable-a", "user_rpm": user_rpm}]
    )
    assert response.status_code == 200
    row = next(item for item in response.json() if item["model"] == "fable-a")
    assert row == {
        "model": "fable-a",
        "user_rpm": user_rpm,
        "capacity_rpm": 60,
        "online": True,
    }
    # null 存成 NULL（不限），不是刪掉這一列（刪掉＝預設 20）
    assert {r.model: r.user_rpm for r in db.exec(select(AIModelLimit)).all()} == {
        "fable-a": user_rpm
    }


@pytest.mark.parametrize(
    "body",
    [
        [{"model": "fable-a", "user_rpm": -1}],
        [{"model": "fable-a", "user_rpm": 1001}],
        [{"model": "", "user_rpm": 3}],
        [{"model": "fable a", "user_rpm": 3}],
        [{"model": "fable-a", "user_rpm": 3}, {"model": "FABLE-A", "user_rpm": 4}],
    ],
)
def test_put_rejects_invalid_values(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    clean_limits: None,
    db: Session,
    body: list[dict[str, object]],
) -> None:
    response = _put(client, superuser_token_headers, body)
    assert response.status_code == 422
    assert db.exec(select(AIModelLimit)).all() == []


def test_put_replaces_whole_set_and_get_merges_capacity(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    clean_limits: None,
    capacities: dict[str, int | None],
    db: Session,
) -> None:
    first = _put(
        client,
        superuser_token_headers,
        [
            {"model": "Fable-A", "user_rpm": 3},
            {"model": "gemma", "user_rpm": 0},
            {"model": "retired-model", "user_rpm": 5},
        ],
    )
    assert first.status_code == 200
    second = _put(
        client,
        superuser_token_headers,
        [
            {"model": "fable-b", "user_rpm": 4},
            {"model": "retired-model", "user_rpm": 5},
        ],
    )
    assert second.status_code == 200
    assert {row.model: row.user_rpm for row in db.exec(select(AIModelLimit)).all()} == {
        "fable-b": 4,
        "retired-model": 5,
    }

    listing = client.get(LIMITS, headers=superuser_token_headers)
    assert listing.status_code == 200
    assert listing.json() == [
        # 沒有設定的上線模型回生效值 20
        {"model": "Fable-B", "user_rpm": 4, "capacity_rpm": 30, "online": True},
        {"model": "fable-a", "user_rpm": 20, "capacity_rpm": 60, "online": True},
        {"model": "free", "user_rpm": 20, "capacity_rpm": None, "online": True},
        {"model": "gemma", "user_rpm": 20, "capacity_rpm": 20, "online": True},
        {
            "model": "retired-model",
            "user_rpm": 5,
            "capacity_rpm": None,
            "online": False,
        },
    ]


def test_get_without_capacity_table_still_returns_db_settings(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    clean_limits: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_capacity, "aliases", [])
    monkeypatch.setattr(model_capacity, "capacities", {})
    assert (
        _put(client, superuser_token_headers, [{"model": "fable-a", "user_rpm": 3}])
    ).status_code == 200
    listing = client.get(LIMITS, headers=superuser_token_headers).json()
    assert listing == [
        {"model": "fable-a", "user_rpm": 3, "capacity_rpm": None, "online": False}
    ]


def test_put_writes_audit_and_invalidates_cache(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    clean_limits: None,
    capacities: dict[str, int | None],
    db: Session,
) -> None:
    _put(client, superuser_token_headers, [{"model": "fable-a", "user_rpm": 3}])
    quota_service.ai_model_limits_cache.valid = True
    quota_service.ai_model_limits_cache.until = float("inf")
    _put(client, superuser_token_headers, [{"model": "fable-a", "user_rpm": 0}])
    assert quota_service.ai_model_limits_cache.valid is False
    db.expire_all()
    details = [
        row.details
        for row in db.exec(
            select(AuditLog).order_by(AuditLog.created_at.desc())  # type: ignore[attr-defined]
        ).all()
        if "AI model per-user limits" in (row.details or "")
    ]
    assert (
        details[0]
        == "Updated AI model per-user limits: {'fable-a': 3} -> {'fable-a': 0}"
    )


def test_non_admins_are_forbidden(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    teacher_headers: dict[str, str],
) -> None:
    for headers in (normal_user_token_headers, teacher_headers):
        assert client.get(LIMITS, headers=headers).status_code == 403
        assert _put(client, headers, []).status_code == 403
        assert client.get(GLOBAL, headers=headers).status_code == 403
        assert client.put(GLOBAL, headers=headers, json={}).status_code == 403
        assert (
            client.patch(
                f"{USERS}/00000000-0000-0000-0000-000000000000",
                headers=headers,
                json={"ai_rpm_override": 5},
            ).status_code
            == 403
        )


def test_global_ai_fields_roundtrip_with_audit(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    original = client.get(GLOBAL, headers=superuser_token_headers).json()
    value = 26 if original["ai_rpm_student"] == 25 else 25
    try:
        response = client.put(
            GLOBAL, headers=superuser_token_headers, json={"ai_rpm_student": value}
        )
        assert response.status_code == 200
        assert response.json()["ai_rpm_student"] == value
        db.expire_all()
        assert db.get(QuotaConfig, 1).ai_rpm_student == value
        assert (
            client.get(GLOBAL, headers=superuser_token_headers).json()["ai_rpm_student"]
            == value
        )
        latest = db.exec(
            select(AuditLog).order_by(AuditLog.created_at.desc())  # type: ignore[attr-defined]
        ).first()
        assert latest is not None
        assert (
            f"ai_rpm_student: {original['ai_rpm_student']} -> {value}" in latest.details
        )
    finally:
        client.put(
            GLOBAL,
            headers=superuser_token_headers,
            json={"ai_rpm_student": original["ai_rpm_student"]},
        )


def test_user_ai_rpm_override_set_clear_and_validate(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    user = create_random_user(db)
    url = f"{USERS}/{user.id}"
    response = client.patch(
        url, headers=superuser_token_headers, json={"ai_rpm_override": 80}
    )
    assert response.status_code == 200
    assert response.json()["ai_rpm_override"] == 80
    assert (
        client.get(url, headers=superuser_token_headers).json()["ai_rpm_override"] == 80
    )
    listed = client.get(
        f"{USERS}/", headers=superuser_token_headers, params={"limit": 500}
    ).json()["data"]
    assert all("ai_rpm_override" in item for item in listed)
    assert all(
        item["ai_rpm_override"] == 80 for item in listed if item["id"] == str(user.id)
    )
    db.expire_all()
    latest = db.exec(
        select(AuditLog).order_by(AuditLog.created_at.desc())  # type: ignore[attr-defined]
    ).first()
    assert latest is not None and "ai_rpm_override=None->80" in latest.details

    cleared = client.patch(
        url, headers=superuser_token_headers, json={"ai_rpm_override": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["ai_rpm_override"] is None
    db.expire_all()
    assert db.get(User, user.id).ai_rpm_override is None

    for value in (-1, 1001):
        assert (
            client.patch(
                url, headers=superuser_token_headers, json={"ai_rpm_override": value}
            ).status_code
            == 422
        )
    # 0 = 無限
    unlimited = client.patch(
        url, headers=superuser_token_headers, json={"ai_rpm_override": 0}
    )
    assert unlimited.status_code == 200
    assert unlimited.json()["ai_rpm_override"] == 0


def test_user_ai_max_in_progress_override_set_clear_and_validate(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    user = create_random_user(db)
    url = f"{USERS}/{user.id}"
    assert (
        client.get(url, headers=superuser_token_headers).json()[
            "ai_max_in_progress_override"
        ]
        is None
    )
    for value in (10, 0):
        response = client.patch(
            url,
            headers=superuser_token_headers,
            json={"ai_max_in_progress_override": value},
        )
        assert response.status_code == 200
        assert response.json()["ai_max_in_progress_override"] == value
    db.expire_all()
    latest = db.exec(
        select(AuditLog).order_by(AuditLog.created_at.desc())  # type: ignore[attr-defined]
    ).first()
    assert latest is not None and "ai_max_in_progress_override=10->0" in latest.details

    cleared = client.patch(
        url, headers=superuser_token_headers, json={"ai_max_in_progress_override": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["ai_max_in_progress_override"] is None
    assert (
        client.patch(
            url,
            headers=superuser_token_headers,
            json={"ai_max_in_progress_override": -1},
        ).status_code
        == 422
    )
