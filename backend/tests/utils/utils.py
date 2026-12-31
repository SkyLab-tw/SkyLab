import random
import string

from fastapi.testclient import TestClient

from app.core.config import settings


def random_lower_string() -> str:
    return "".join(random.choices(string.ascii_lowercase, k=32))


def random_password() -> str:
    """符合帳號密碼複雜度（大寫、小寫、數字、符號）的隨機密碼，給走 API 設密碼的測試用。"""
    return f"Aa1!{random_lower_string()}"


def random_email() -> str:
    # 保留網域：_cleanup_test_data 只認 @example.* 的帳號，隨機網域的
    # 帳號在開啟資料庫清理後仍會留在測試庫裡。
    return f"{random_lower_string()}@example.com"


def get_superuser_token_headers(client: TestClient) -> dict[str, str]:
    login_data = {
        "username": settings.FIRST_SUPERUSER,
        "password": settings.FIRST_SUPERUSER_PASSWORD,
    }
    r = client.post(f"{settings.API_V1_STR}/login/access-token", data=login_data)
    tokens = r.json()
    a_token = tokens["access_token"]
    return {"Authorization": f"Bearer {a_token}"}
