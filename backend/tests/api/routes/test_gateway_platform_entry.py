"""閘道頁「平台入口」API（/gateway/platform-entry*）：權限與路由接線。

業務規則在 tests/services/test_platform_entry_service.py；這裡只確認管理員才進得來、
錯誤會轉成對應的 HTTP 狀態，以及狀態端點有把後端看到的來源 IP 帶回去。
"""

from datetime import datetime, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.i18n import translate
from app.schemas.gateway import PlatformEntryStatus

API = f"{settings.API_V1_STR}/gateway/platform-entry"


def test_platform_entry_requires_admin(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    assert client.get(API).status_code == 401
    assert client.get(API, headers=normal_user_token_headers).status_code == 403
    assert (
        client.put(API, json={"enabled": False}, headers=normal_user_token_headers).status_code
        == 403
    )
    assert client.get(f"{API}/status", headers=normal_user_token_headers).status_code == 403


def test_platform_entry_get_returns_config_shape(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    r = client.get(API, headers=superuser_token_headers)
    assert r.status_code == 200, r.text
    assert set(r.json()) == {
        "enabled",
        "domain",
        "upstream_host",
        "upstream_port",
        "enable_https",
        "updated_at",
        "gateway_ready",
        "certificate_configured",
        "gateway_host",
        "dns_managed",
        "dns_proxied",
        "dns_cleanup_warning",
    }
    assert r.json()["dns_cleanup_warning"] is None


def test_platform_entry_put_rejects_invalid_domain(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    # 沒設定 Gateway 時後續步驟也會回 400，所以只看狀態碼分不出來：
    # 把連 Gateway 的入口換成一被呼叫就失敗的替身，並比對錯誤訊息，
    # 兩者都成立才證明是不合法網域的驗證在連線之前擋下。
    with patch(
        "app.services.network.gateway_service.gateway_client_or_502",
        side_effect=AssertionError("不合法網域應在連 Gateway 之前被擋下"),
    ):
        r = client.put(
            API,
            json={
                "enabled": True,
                "domain": "not a domain",
                "upstream_host": "10.0.0.5",
            },
            headers=superuser_token_headers,
        )
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == translate(
        "gateway.platformEntryDomainInvalid", "zh-TW", domain="not a domain"
    )


def test_platform_entry_status_passes_observed_client(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    seen: dict[str, object] = {}

    def fake_status(_session: object, **kwargs: object) -> PlatformEntryStatus:
        seen.update(kwargs)
        return PlatformEntryStatus(applied=True, checked_at=datetime.now(timezone.utc))

    with patch(
        "app.services.network.platform_entry_service.get_status", side_effect=fake_status
    ):
        r = client.get(
            f"{API}/status",
            headers={
                **superuser_token_headers,
                "X-Real-IP": "203.0.113.7",
                "X-Forwarded-Proto": "https",
            },
        )
    assert r.status_code == 200, r.text
    assert seen == {"observed_client_ip": "203.0.113.7", "observed_scheme": "https"}


# ─── HTTPS 憑證（/gateway/certificate*）──────────────────────────────────────

CERT_API = f"{settings.API_V1_STR}/gateway/certificate"


def test_certificate_requires_admin(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    assert client.get(CERT_API).status_code == 401
    assert client.get(CERT_API, headers=normal_user_token_headers).status_code == 403
    assert (
        client.put(CERT_API, json={}, headers=normal_user_token_headers).status_code == 403
    )
    assert (
        client.get(f"{CERT_API}/status", headers=normal_user_token_headers).status_code
        == 403
    )


def test_certificate_get_returns_config_shape(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    r = client.get(CERT_API, headers=superuser_token_headers)
    assert r.status_code == 200, r.text
    assert set(r.json()) == {
        "ssl_certificate_path",
        "ssl_certificate_key_path",
        "configured",
        "gateway_ready",
    }


def test_certificate_put_rejects_unsafe_or_half_filled_paths(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    # 憑證路徑非空時，沒設定 Gateway 也會在連線步驟回 400：只看狀態碼
    # 分不出來是哪個驗證擋下。把連 Gateway 的入口換成一被呼叫就失敗的
    # 替身，並逐組比對預期的驗證訊息，證明是不安全路徑／成對檢查
    # 在連線之前擋下。
    cases = (
        (
            {
                "ssl_certificate_path": "/etc/ssl/a.pem; rm -rf /",
                "ssl_certificate_key_path": "/etc/ssl/a.key",
            },
            translate(
                "gateway.certificatePathInvalid",
                "zh-TW",
                path="/etc/ssl/a.pem; rm -rf /",
            ),
        ),
        (
            {
                "ssl_certificate_path": "relative/a.pem",
                "ssl_certificate_key_path": "/etc/ssl/a.key",
            },
            translate(
                "gateway.certificatePathInvalid", "zh-TW", path="relative/a.pem"
            ),
        ),
        (
            {
                "ssl_certificate_path": "/etc/ssl/../shadow",
                "ssl_certificate_key_path": "/etc/ssl/a.key",
            },
            translate(
                "gateway.certificatePathInvalid", "zh-TW", path="/etc/ssl/../shadow"
            ),
        ),
        (
            {"ssl_certificate_path": "/etc/ssl/a.pem", "ssl_certificate_key_path": ""},
            translate("gateway.certificatePathPairRequired", "zh-TW"),
        ),
    )
    for body, expected_detail in cases:
        with patch(
            "app.services.network.gateway_service.gateway_client_or_502",
            side_effect=AssertionError("不安全路徑應在連 Gateway 之前被擋下"),
        ):
            r = client.put(CERT_API, json=body, headers=superuser_token_headers)
        assert r.status_code == 400, (body, r.text)
        assert r.json()["detail"] == expected_detail, body
