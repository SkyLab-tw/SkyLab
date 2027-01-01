from fastapi.testclient import TestClient

from app.core.config import settings


def test_private_user_creation_endpoint_is_not_mounted(client: TestClient) -> None:
    """免登入建帳端點不可掛上：任何人都能建立已啟用帳號繞過註冊審核。"""
    r = client.post(
        f"{settings.API_V1_STR}/private/users/",
        json={
            "email": "pollo@listo.com",
            "password": "password123",
            "full_name": "Pollo Listo",
        },
    )

    assert r.status_code == 404
