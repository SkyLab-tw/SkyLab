import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.features.ai.config import settings as ai_api_settings
from app.models import (
    USAGE_SOURCE_PLATFORM,
    AIAPICredential,
    AIAPIUsage,
    get_datetime_utc,
)
from app.models.ai_api_credential import API_KEY_PREFIX_LENGTH
from app.repositories import user as user_repo
from app.schemas import UserCreate
from tests.utils.user import user_authentication_headers
from tests.utils.utils import random_lower_string


def _unique_email(email: str) -> str:
    """Make email unique per test run so repeated local runs don't collide."""
    local, _, domain = email.partition("@")
    return f"{local}-{uuid.uuid4().hex[:8]}@{domain or 'example.com'}"


def _create_test_user_headers(client: TestClient, db: Session, email: str) -> dict[str, str]:
    email = _unique_email(email)
    password = random_lower_string()
    user_repo.create_user(
        session=db,
        user_create=UserCreate(email=email, password=password),
    )
    db.commit()
    return user_authentication_headers(client=client, email=email, password=password)


def _create_and_approve_ai_api_request(
    *,
    client: TestClient,
    user_headers: dict[str, str],
    superuser_token_headers: dict[str, str],
    purpose: str,
    api_key_name: str,
    duration: str = "30d",
) -> str:
    create_response = client.post(
        f"{settings.API_V1_STR}/ai-api/requests",
        headers=user_headers,
        json={
            "purpose": purpose,
            "api_key_name": api_key_name,
            "duration": duration,
        },
    )
    assert create_response.status_code == 200
    request_id = create_response.json()["id"]

    review_response = client.post(
        f"{settings.API_V1_STR}/ai-api/requests/{request_id}/review",
        headers=superuser_token_headers,
        json={"status": "approved"},
    )
    assert review_response.status_code == 200
    return request_id


def test_ai_api_request_review_flow(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    user_headers = _create_test_user_headers(client, db, "ai-api-user@example.com")
    create_response = client.post(
        f"{settings.API_V1_STR}/ai-api/requests",
        headers=user_headers,
        json={
            "purpose": "Use AI API for course project integration testing.",
            "duration": "30d",
        },
    )
    assert create_response.status_code == 200
    created = create_response.json()
    assert created["status"] == "pending"
    assert created["purpose"] == "Use AI API for course project integration testing."

    my_requests_response = client.get(
        f"{settings.API_V1_STR}/ai-api/requests/my",
        headers=user_headers,
    )
    assert my_requests_response.status_code == 200
    assert my_requests_response.json()["count"] >= 1

    review_response = client.post(
        f"{settings.API_V1_STR}/ai-api/requests/{created['id']}/review",
        headers=superuser_token_headers,
        json={"status": "approved", "review_comment": "Approved for MVP testing."},
    )
    assert review_response.status_code == 200
    reviewed = review_response.json()
    assert reviewed["status"] == "approved"
    assert reviewed["review_comment"] == "Approved for MVP testing."

    credentials_response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials/my",
        headers=user_headers,
    )
    assert credentials_response.status_code == 200
    payload = credentials_response.json()
    assert payload["count"] >= 1
    latest = payload["data"][0]
    assert latest["request_id"] == created["id"]
    assert latest["base_url"] == ai_api_settings.resolved_public_base_url
    assert payload["public_base_url"] == (ai_api_settings.resolved_public_base_url or None)
    # Per-user API keys are generated on approval (prefix "ccai_") rather than
    # echoing the upstream shared key. The list endpoint only ever exposes the
    # prefix; the plaintext is returned once, on owner-initiated rotation.
    assert "api_key" not in latest
    assert latest["api_key_prefix"].startswith("ccai_")
    assert len(latest["api_key_prefix"]) == API_KEY_PREFIX_LENGTH


def test_ai_api_rotate_rejects_expired_credential(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    """輪替沿用舊到期日，過期金鑰輪替出來也不能用，要擋下並請使用者重新申請。"""
    user_headers = _create_test_user_headers(client, db, "ai-api-expired@example.com")
    _create_and_approve_ai_api_request(
        client=client,
        user_headers=user_headers,
        superuser_token_headers=superuser_token_headers,
        purpose="Expired credentials must not be rotated.",
        api_key_name="expired",
    )
    credentials = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials/my",
        headers=user_headers,
    ).json()["data"]
    credential = db.get(AIAPICredential, uuid.UUID(credentials[0]["id"]))
    credential.expires_at = get_datetime_utc() - timedelta(minutes=1)
    db.add(credential)
    db.commit()

    response = client.post(
        f"{settings.API_V1_STR}/ai-api/credentials/{credential.id}/rotate",
        headers=user_headers,
    )
    assert response.status_code == 400
    db.refresh(credential)
    assert credential.revoked_at is None


def test_ai_api_my_usage_and_records_only_include_key_calls(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    email = _unique_email("ai-api-unified-usage@example.com")
    password = random_lower_string()
    user = user_repo.create_user(
        session=db,
        user_create=UserCreate(email=email, password=password),
    )
    db.commit()
    db.refresh(user)
    user_headers = user_authentication_headers(
        client=client,
        email=email,
        password=password,
    )

    _create_and_approve_ai_api_request(
        client=client,
        user_headers=user_headers,
        superuser_token_headers=superuser_token_headers,
        purpose="Track unified AI usage across model and system routes.",
        api_key_name="unified-key",
    )
    credentials_response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials/my",
        headers=user_headers,
    )
    assert credentials_response.status_code == 200
    credential_id = uuid.UUID(credentials_response.json()["data"][0]["id"])

    now = get_datetime_utc()
    db.add(
        AIAPIUsage(
            user_id=user.id,
            credential_id=credential_id,
            model_name="Qwen/Qwen3-14B-FP8",
            call_type="chat_completion",
            input_tokens=100,
            output_tokens=50,
            request_duration_ms=800,
            status="success",
            created_at=now - timedelta(hours=3),
        )
    )
    db.add(
        AIAPIUsage(
            user_id=user.id,
            source=USAGE_SOURCE_PLATFORM,
            call_type="recommend",
            model_name="Qwen/Qwen3-14B-FP8",
            preset="pve-ai",
            input_tokens=30,
            output_tokens=20,
            request_duration_ms=500,
            status="success",
            created_at=now - timedelta(hours=2),
        )
    )
    db.add(
        AIAPIUsage(
            user_id=user.id,
            source=USAGE_SOURCE_PLATFORM,
            call_type="chat",
            model_name="openai/gpt-oss-20B",
            input_tokens=10,
            output_tokens=5,
            status="error",
            error_message="upstream error",
            created_at=now - timedelta(hours=1),
        )
    )
    db.commit()

    stats_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/my",
        headers=user_headers,
        params={
            "start_date": (now - timedelta(days=2)).isoformat(),
            "end_date": now.isoformat(),
        },
    )
    assert stats_response.status_code == 200
    stats = stats_response.json()
    assert stats["total_requests"] == 1
    assert stats["total_input_tokens"] == 100
    assert stats["total_output_tokens"] == 50
    assert stats["by_model"]["Qwen/Qwen3-14B-FP8"] == {
        "requests": 1,
        "input_tokens": 100,
        "output_tokens": 50,
    }
    assert "openai/gpt-oss-20B" not in stats["by_model"]

    records_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/records/my",
        headers=user_headers,
        params={
            "start_date": (now - timedelta(days=2)).isoformat(),
            "end_date": now.isoformat(),
        },
    )
    assert records_response.status_code == 200
    payload = records_response.json()
    assert payload["count"] == 1
    assert len(payload["data"]) == 1
    record = payload["data"][0]
    assert record["route"] == "model"
    assert record["credential_id"] == str(credential_id)
    assert record["api_key_name"] == "unified-key"
    assert record["api_key_prefix"].startswith("ccai_")
    assert record["call_type"] == "chat_completion"
    assert record["preset"] is None
    assert record["input_tokens"] == 100
    assert record["output_tokens"] == 50
    assert record["total_tokens"] == 150
    assert record["request_duration_ms"] == 800

    paged_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/records/my",
        headers=user_headers,
        params={"skip": 0, "limit": 1},
    )
    assert paged_response.status_code == 200
    paged = paged_response.json()
    assert paged["count"] == 1
    assert len(paged["data"]) == 1
    assert paged["data"][0]["route"] == "model"

    # 失敗：目前唯一一筆金鑰呼叫是成功的，篩完是空的；平台功能的失敗呼叫不算進來
    failed_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/records/my",
        headers=user_headers,
        params={"status": "failed"},
    )
    assert failed_response.status_code == 200
    assert failed_response.json() == {"data": [], "count": 0}

    db.add(
        AIAPIUsage(
            user_id=user.id,
            credential_id=credential_id,
            call_type="chat_completion",
            model_name="Qwen/Qwen3-14B-FP8",
            input_tokens=0,
            output_tokens=0,
            status="error",
            error_message="upstream timeout",
            created_at=now - timedelta(minutes=30),
        )
    )
    db.commit()

    failed_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/records/my",
        headers=user_headers,
        params={"status": "failed"},
    )
    failed = failed_response.json()
    assert failed["count"] == 1
    assert [record["status"] for record in failed["data"]] == ["error"]
    assert failed["data"][0]["error_message"] == "upstream timeout"

    success_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/records/my",
        headers=user_headers,
        params={"status": "success"},
    )
    success = success_response.json()
    assert success["count"] == 1
    assert [record["status"] for record in success["data"]] == ["success"]

    all_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/records/my",
        headers=user_headers,
    )
    assert all_response.json()["count"] == 2

    # 不認得的狀態直接擋掉，不當成「全部」
    invalid_response = client.get(
        f"{settings.API_V1_STR}/ai-api/usage/records/my",
        headers=user_headers,
        params={"status": "error"},
    )
    assert invalid_response.status_code == 422


def test_ai_api_requests_require_admin_for_review(
    client: TestClient,
    db: Session,
) -> None:
    user_headers = _create_test_user_headers(
        client,
        db,
        "ai-api-reviewer-check@example.com",
    )
    create_response = client.post(
        f"{settings.API_V1_STR}/ai-api/requests",
        headers=user_headers,
        json={
            "purpose": "Use AI API for another classroom workflow.",
            "duration": "30d",
        },
    )
    assert create_response.status_code == 200
    request_id = create_response.json()["id"]

    review_response = client.post(
        f"{settings.API_V1_STR}/ai-api/requests/{request_id}/review",
        headers=user_headers,
        json={"status": "approved"},
    )
    assert review_response.status_code == 403


def test_ai_api_credentials_list_all_for_admin(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    user_headers_a = _create_test_user_headers(
        client, db, "ai-api-admin-list-a@example.com"
    )
    user_headers_b = _create_test_user_headers(
        client, db, "ai-api-admin-list-b@example.com"
    )

    _create_and_approve_ai_api_request(
        client=client,
        user_headers=user_headers_a,
        superuser_token_headers=superuser_token_headers,
        purpose="Admin list test request for user A.",
        api_key_name="user-a-key",
    )
    _create_and_approve_ai_api_request(
        client=client,
        user_headers=user_headers_b,
        superuser_token_headers=superuser_token_headers,
        purpose="Admin list test request for user B.",
        api_key_name="user-b-key",
    )

    # Rotate one key so we get both active and inactive records.
    my_credentials_response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials/my",
        headers=user_headers_a,
    )
    assert my_credentials_response.status_code == 200
    old_credential_id = my_credentials_response.json()["data"][0]["id"]

    rotate_response = client.post(
        f"{settings.API_V1_STR}/ai-api/credentials/{old_credential_id}/rotate",
        headers=user_headers_a,
    )
    assert rotate_response.status_code == 200

    all_response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials",
        headers=superuser_token_headers,
    )
    assert all_response.status_code == 200
    payload = all_response.json()
    assert payload["count"] >= 3
    assert payload["data"]
    assert any(item["status"] == "inactive" for item in payload["data"])
    assert all("user_email" in item for item in payload["data"])
    assert payload["total_count"] >= payload["count"]
    assert payload["active_count"] + payload["inactive_count"] == payload["total_count"]
    assert all("api_key" not in item for item in payload["data"])
    assert all("user_role" in item for item in payload["data"])

    inactive_response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials?status=inactive",
        headers=superuser_token_headers,
    )
    assert inactive_response.status_code == 200
    inactive_payload = inactive_response.json()
    assert inactive_payload["count"] >= 1
    assert all(item["status"] == "inactive" for item in inactive_payload["data"])

    email_filtered_response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials?user_email=admin-list-a",
        headers=superuser_token_headers,
    )
    assert email_filtered_response.status_code == 200
    email_payload = email_filtered_response.json()
    assert email_payload["count"] >= 1
    assert all(
        "admin-list-a" in (item["user_email"] or "") for item in email_payload["data"]
    )

    key_name_filtered_response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials?query=user-a-key",
        headers=superuser_token_headers,
    )
    assert key_name_filtered_response.status_code == 200
    key_name_payload = key_name_filtered_response.json()
    assert key_name_payload["count"] >= 1
    assert all(item["api_key_name"] == "user-a-key" for item in key_name_payload["data"])


def test_ai_api_credentials_list_all_requires_admin(
    client: TestClient,
    db: Session,
) -> None:
    user_headers = _create_test_user_headers(
        client,
        db,
        "ai-api-admin-list-authz@example.com",
    )

    response = client.get(
        f"{settings.API_V1_STR}/ai-api/credentials",
        headers=user_headers,
    )
    assert response.status_code == 403
