"""scripts/class-event/provision-class.py 的回歸測試。

只用假的 Api 替身與標準庫替身，不連後端、資料庫或 PVE；驗證的是
START_DATE 留白、Turnstile 登入、映像自然排序、既有環境規格比對、
同名班級防呆，以及輪詢對暫時性錯誤的容忍。
"""

from __future__ import annotations

import copy
import http.client
import importlib.util
import io
import sys
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parents[3] / "scripts/class-event/provision-class.py"
)
_spec = importlib.util.spec_from_file_location("provision_class", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
sys.modules["provision_class"] = mod  # dataclass 需要模組已註冊在 sys.modules
_spec.loader.exec_module(mod)


class Seq:
    """同一個端點多次呼叫時依序回傳的結果（單次回傳本身是 list 時不用包）。"""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)


class FakeApi:
    """依 (method, path) 回傳預設結果；Seq 會依序消耗，例外會直接拋出。"""

    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], object] = {}
        self.calls: list[tuple[str, str, object, object, object]] = []

    def add(self, method: str, path: str, outcome: object) -> FakeApi:
        self.handlers[(method, path)] = outcome
        return self

    def call(self, method, path, *, token=None, body=None, form=None):
        self.calls.append((method, path, token, body, form))
        if (method, path) not in self.handlers:
            raise AssertionError(f"未預期的呼叫 {method} {path}")
        outcome = self.handlers[(method, path)]
        if isinstance(outcome, Seq):
            if not outcome.outcomes:
                raise AssertionError(f"呼叫 {method} {path} 超過預設結果數量")
            outcome = outcome.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome(method, path, token=token, body=body, form=form)
        return outcome

    def called(self, method: str, path: str) -> bool:
        return any(call[:2] == (method, path) for call in self.calls)


def _make_cfg(**overrides):
    values = {
        "api_url": "http://test/api/v1",
        "admin_email": "admin@example.com",
        "admin_password": "pw",
        "admin_token": None,
        "admin_totp_secret": None,
        "teacher_email": "teacher@example.com",
        "teacher_password": "pw",
        "teacher_token": None,
        "student_emails": ["student001@example.com", "student002@example.com"],
        "class_name": "測試班級",
        "class_term": "課程活動",
        "start_date": date(2026, 9, 7),
        "end_date": date(2026, 11, 7),
        "lxc_image": None,
        "lxc_cpu": 1,
        "lxc_memory_mb": 512,
        "lxc_disk_gb": 8,
        "provision_timeout": timedelta(minutes=90),
        "boot_timeout": timedelta(minutes=10),
        "dry_run": False,
    }
    values.update(overrides)
    return mod.Config(**values)


# ─── 設定：START_DATE ─────────────────────────────────────────────────────────


def _base_env(monkeypatch, *, dry_run="true", start_date=None, **extra):
    for name in (
        "DRY_RUN",
        "START_DATE",
        "END_DATE",
        "SKYLAB_API_URL",
        "SKYLAB_ADMIN_EMAIL",
        "SKYLAB_ADMIN_PASSWORD",
        "SKYLAB_ADMIN_TOKEN",
        "SKYLAB_ADMIN_TOTP_SECRET",
        "TEACHER_EMAIL",
        "TEACHER_PASSWORD",
        "TEACHER_TOKEN",
        "STUDENT_COUNT",
        "STUDENT_EMAIL_PATTERN",
        "CLASS_NAME",
        "CLASS_TERM",
        "LXC_IMAGE",
        "LXC_CPU",
        "LXC_MEMORY_MB",
        "LXC_DISK_GB",
        "PROVISION_TIMEOUT_MINUTES",
        "BOOT_TIMEOUT_MINUTES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DRY_RUN", dry_run)
    if start_date is not None:
        monkeypatch.setenv("START_DATE", start_date)
    monkeypatch.setenv("SKYLAB_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("SKYLAB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("TEACHER_EMAIL", "teacher@example.com")
    monkeypatch.setenv("TEACHER_PASSWORD", "pw")
    monkeypatch.setenv("STUDENT_COUNT", "2")
    monkeypatch.setenv("STUDENT_EMAIL_PATTERN", "student{n:03d}@example.com")
    monkeypatch.setenv("CLASS_NAME", "測試班級")
    for key, value in extra.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


def test_load_config_dry_run_may_use_today_when_start_date_blank(monkeypatch):
    _base_env(monkeypatch, dry_run="true")
    cfg = mod.load_config()
    today = datetime.now(ZoneInfo(mod.TIMEZONE)).date()
    assert cfg.start_date == today
    assert cfg.end_date == mod.add_months(today, 2)


def test_load_config_non_dry_run_rejects_blank_start_date(monkeypatch):
    _base_env(monkeypatch, dry_run="false")
    with pytest.raises(mod.ScriptError, match="START_DATE"):
        mod.load_config()


def test_load_config_non_dry_run_accepts_explicit_start_date(monkeypatch):
    _base_env(monkeypatch, dry_run="false", start_date="2026-09-07")
    cfg = mod.load_config()
    assert cfg.start_date == date(2026, 9, 7)


def test_load_config_admin_token_needs_no_admin_password(monkeypatch):
    _base_env(
        monkeypatch,
        dry_run="false",
        start_date="2026-09-07",
        SKYLAB_ADMIN_TOKEN="preset-admin-token",
        SKYLAB_ADMIN_PASSWORD=None,
    )
    cfg = mod.load_config()
    assert cfg.admin_token == "preset-admin-token"
    assert cfg.admin_password is None


# ─── HTTP：讀取回應時的逾時與斷線 ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("timed out"),
        ConnectionResetError(104, "Connection reset by peer"),
        http.client.RemoteDisconnected("Remote end closed connection"),
        http.client.BadStatusLine("bad status line"),
    ],
)
def test_api_call_converts_read_phase_errors_to_script_error(monkeypatch, exc):
    def raise_exc(request, timeout=None):
        raise exc

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_exc)
    with pytest.raises(mod.ScriptError, match="連線中斷"):
        mod.Api("http://test/api/v1").call("GET", "/foo")


def test_api_call_keeps_http_error_as_api_error(monkeypatch):
    def raise_http(request, timeout=None):
        raise urllib.error.HTTPError(
            "http://test/api/v1/foo",
            400,
            "Bad Request",
            None,
            io.BytesIO(b'{"detail": "bad"}'),
        )

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_http)
    with pytest.raises(mod.ApiError) as caught:
        mod.Api("http://test/api/v1").call("GET", "/foo")
    assert caught.value.status == 400


class _BrokenBody:
    """HTTPError 的回應本體：read() 直接拋出指定的讀取錯誤。"""

    def __init__(self, error):
        self._error = error

    def read(self, *args, **kwargs):
        raise self._error


@pytest.mark.parametrize(
    "read_error",
    [
        http.client.IncompleteRead(b"partial", expected=10),
        TimeoutError("timed out"),
    ],
)
def test_api_call_http_error_body_read_interrupted_keeps_status(
    monkeypatch, read_error
):
    def raise_http(request, timeout=None):
        raise urllib.error.HTTPError(
            "http://test/api/v1/foo",
            503,
            "Service Unavailable",
            None,
            _BrokenBody(read_error),
        )

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_http)
    with pytest.raises(mod.ApiError) as caught:
        mod.Api("http://test/api/v1").call("GET", "/foo")
    assert caught.value.status == 503
    assert "錯誤內文讀取中斷" in caught.value.detail


def test_api_call_keeps_url_error_as_script_error(monkeypatch):
    def raise_url(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(mod.urllib.request, "urlopen", raise_url)
    with pytest.raises(mod.ScriptError, match="連不到"):
        mod.Api("http://test/api/v1").call("GET", "/foo")


class _FakeResponse:
    """urlopen 的成功回應替身：回傳固定本體，不連網路。"""

    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, *args, **kwargs):
        return self._body


def test_api_call_parses_json_success_body(monkeypatch):
    monkeypatch.setattr(
        mod.urllib.request,
        "urlopen",
        lambda request, timeout=None: _FakeResponse(b'{"ok": true}'),
    )
    assert mod.Api("http://test/api/v1").call("GET", "/foo") == {"ok": True}


def test_api_call_converts_non_json_success_body_to_script_error(monkeypatch):
    monkeypatch.setattr(
        mod.urllib.request,
        "urlopen",
        lambda request, timeout=None: _FakeResponse(b"<html>Bad Gateway</html>"),
    )
    with pytest.raises(mod.ScriptError, match="不是有效的 JSON"):
        mod.Api("http://test/api/v1").call("GET", "/foo")


# ─── 登入與 Turnstile ─────────────────────────────────────────────────────────


def test_login_converts_turnstile_400_to_clear_message():
    api = FakeApi().add(
        "POST",
        "/login/access-token",
        mod.ApiError(
            "POST", "/login/access-token", 400, "請先完成「我不是機器人」驗證"
        ),
    )
    with pytest.raises(mod.ScriptError, match="Turnstile"):
        mod.login(api, "admin@example.com", "pw")


def test_login_keeps_other_400_as_api_error():
    api = FakeApi().add(
        "POST",
        "/login/access-token",
        mod.ApiError("POST", "/login/access-token", 400, "帳號或密碼錯誤"),
    )
    with pytest.raises(mod.ApiError):
        mod.login(api, "admin@example.com", "wrong")


def test_resolve_token_uses_preset_without_calling_api():
    api = FakeApi()
    assert (
        mod.resolve_token(
            api,
            email="admin@example.com",
            password=None,
            preset="preset-token",
            preset_env_name="SKYLAB_ADMIN_TOKEN",
        )
        == "preset-token"
    )
    assert api.calls == []


def test_resolve_token_stops_when_turnstile_is_enabled():
    api = FakeApi().add("GET", "/login/methods", {"turnstile_site_key": "0xkey"})
    with pytest.raises(mod.ScriptError, match="Turnstile"):
        mod.resolve_token(
            api,
            email="admin@example.com",
            password="pw",
            preset_env_name="SKYLAB_ADMIN_TOKEN",
        )
    assert not api.called("POST", "/login/access-token")


def test_resolve_token_logs_in_when_turnstile_is_disabled():
    api = (
        FakeApi()
        .add("GET", "/login/methods", {"turnstile_site_key": None})
        .add("POST", "/login/access-token", {"access_token": "tok-1"})
    )
    assert mod.resolve_token(api, email="admin@example.com", password="pw") == "tok-1"


# ─── LXC 映像自然排序 ─────────────────────────────────────────────────────────


def test_natural_key_orders_version_numbers_numerically():
    names = [
        "debian-12-standard_12.7-1",
        "ubuntu-25.04",
        "debian-9-standard_9.0-1",
        "debian-12-standard_12.12-1",
        "ubuntu-24.04",
    ]
    assert sorted(names, key=mod._natural_key) == [
        "debian-9-standard_9.0-1",
        "debian-12-standard_12.7-1",
        "debian-12-standard_12.12-1",
        "ubuntu-24.04",
        "ubuntu-25.04",
    ]


def _image_api(*volids):
    return FakeApi().add(
        "GET",
        "/lxc/templates",
        [{"volid": volid} for volid in volids],
    )


def test_resolve_lxc_image_keyword_picks_newest_debian_version():
    api = _image_api(
        "local:vztmpl/debian-12-standard_12.7-1",
        "local:vztmpl/debian-12-standard_12.12-1",
    )
    assert mod.resolve_lxc_image(api, "tok", "debian-12") == (
        "local:vztmpl/debian-12-standard_12.12-1"
    )


def test_resolve_lxc_image_auto_prefers_newest_ubuntu():
    api = _image_api(
        "local:vztmpl/debian-12-standard_12.12-1",
        "local:vztmpl/ubuntu-24.04-standard_24.04-1",
        "local:vztmpl/ubuntu-25.04-standard_25.04-1",
    )
    assert mod.resolve_lxc_image(api, "tok", None) == (
        "local:vztmpl/ubuntu-25.04-standard_25.04-1"
    )


# ─── 課程環境：既有規格比對 ────────────────────────────────────────────────────


def _existing_environment(body, *, status="published", **node_fields):
    nodes = copy.deepcopy(body["nodes"])
    for node in nodes:
        node.update(node_fields)
    return {
        "id": "env-1",
        "name": body["name"],
        "status": status,
        "version": 1,
        "version_id": "v1",
        "nodes": nodes,
    }


def test_ensure_environment_reuses_matching_published_environment():
    cfg = _make_cfg()
    body = mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    api = FakeApi().add("GET", "/course-environments", [_existing_environment(body)])
    assert mod.ensure_environment(api, "tok", cfg, body) == "v1"
    assert not api.called("POST", "/course-environments")
    assert not api.called("PUT", "/course-environments/env-1")


def test_ensure_environment_refuses_published_environment_with_different_spec():
    cfg = _make_cfg(lxc_memory_mb=512)
    body = mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    api = FakeApi().add(
        "GET",
        "/course-environments",
        [_existing_environment(body, memory_mb=2048)],
    )
    with pytest.raises(mod.ScriptError, match="memory_mb"):
        mod.ensure_environment(api, "tok", cfg, body)
    assert not api.called("PUT", "/course-environments/env-1")


def test_ensure_environment_published_mismatch_tells_operator_to_rename():
    cfg = _make_cfg(lxc_memory_mb=512)
    body = mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    api = FakeApi().add(
        "GET",
        "/course-environments",
        [_existing_environment(body, memory_mb=2048)],
    )
    with pytest.raises(mod.ScriptError) as caught:
        mod.ensure_environment(api, "tok", cfg, body)
    message = str(caught.value)
    assert cfg.environment_name in message
    assert "改名" in message
    assert "在網頁上建立新的課程環境" not in message


def test_ensure_environment_refuses_multiple_same_name_environments():
    cfg = _make_cfg()
    body = mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    api = FakeApi().add(
        "GET",
        "/course-environments",
        [_existing_environment(body), _existing_environment(body)],
    )
    with pytest.raises(mod.ScriptError) as caught:
        mod.ensure_environment(api, "tok", cfg, body)
    message = str(caught.value)
    assert cfg.environment_name in message
    assert "改名" in message
    assert "只剩一個" in message


def test_ensure_environment_creates_new_when_old_environment_renamed():
    cfg = _make_cfg(lxc_memory_mb=512)
    body = mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    renamed = _existing_environment(body, memory_mb=2048)
    renamed["name"] = "舊名稱（已改名）"
    api = (
        FakeApi()
        .add("GET", "/course-environments", [renamed])
        .add(
            "POST",
            "/course-environments",
            {
                "id": "env-2",
                "name": body["name"],
                "status": "draft",
                "version_id": "v9",
            },
        )
        .add(
            "POST",
            "/course-environments/env-2/publish",
            {
                "id": "env-2",
                "name": body["name"],
                "status": "published",
                "version_id": "v9",
            },
        )
    )
    assert mod.ensure_environment(api, "tok", cfg, body) == "v9"
    post_call = next(
        call
        for call in api.calls
        if call[0] == "POST" and call[1] == "/course-environments"
    )
    assert all(node["memory_mb"] == 512 for node in post_call[3]["nodes"])
    assert api.called("POST", "/course-environments/env-2/publish")


def test_ensure_environment_updates_draft_environment_with_new_spec():
    cfg = _make_cfg(lxc_memory_mb=512)
    body = mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    api = (
        FakeApi()
        .add(
            "GET",
            "/course-environments",
            [_existing_environment(body, status="draft", memory_mb=2048)],
        )
        .add(
            "PUT",
            "/course-environments/env-1",
            {
                "id": "env-1",
                "name": body["name"],
                "status": "draft",
                "version_id": "v1",
            },
        )
        .add(
            "POST",
            "/course-environments/env-1/publish",
            {
                "id": "env-1",
                "name": body["name"],
                "status": "published",
                "version_id": "v2",
            },
        )
    )
    assert mod.ensure_environment(api, "tok", cfg, body) == "v2"
    put_call = next(call for call in api.calls if call[0] == "PUT")
    assert all(node["memory_mb"] == 512 for node in put_call[3]["nodes"])


def test_ensure_environment_creates_and_publishes_when_missing():
    cfg = _make_cfg()
    body = mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    api = (
        FakeApi()
        .add("GET", "/course-environments", [])
        .add(
            "POST",
            "/course-environments",
            {
                "id": "env-1",
                "name": body["name"],
                "status": "draft",
                "version_id": "v1",
            },
        )
        .add(
            "POST",
            "/course-environments/env-1/publish",
            {
                "id": "env-1",
                "name": body["name"],
                "status": "published",
                "version_id": "v1",
            },
        )
    )
    assert mod.ensure_environment(api, "tok", cfg, body) == "v1"


# ─── 班級：同名不同開始日防呆 ─────────────────────────────────────────────────


def _class_detail(cfg, *, status="planning", **overrides):
    detail = {
        "id": "cls-1",
        "name": cfg.class_name,
        "term": cfg.class_term,
        "start_date": cfg.start_date.isoformat(),
        "end_date": cfg.end_date.isoformat(),
        "status": status,
        "students": [{"email": email} for email in cfg.student_emails],
    }
    detail.update(overrides)
    return detail


def test_ensure_class_reuses_exact_name_and_start_date():
    cfg = _make_cfg()
    api = (
        FakeApi()
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-1",
                    "name": cfg.class_name,
                    "start_date": "2026-09-07",
                    "status": "planning",
                }
            ],
        )
        .add("GET", "/teaching-classes/cls-1", _class_detail(cfg))
    )
    assert mod.ensure_class(api, "tok", cfg)["id"] == "cls-1"
    assert not api.called("POST", "/teaching-classes")


def test_ensure_class_refuses_same_name_with_different_start_date():
    cfg = _make_cfg()
    api = FakeApi().add(
        "GET",
        "/teaching-classes",
        [
            {
                "id": "cls-1",
                "name": cfg.class_name,
                "start_date": "2026-09-06",
                "status": "planning",
            }
        ],
    )
    with pytest.raises(mod.ScriptError, match="2026-09-06"):
        mod.ensure_class(api, "tok", cfg)
    assert not api.called("POST", "/teaching-classes")


def test_ensure_class_ignores_archived_same_name_class():
    cfg = _make_cfg()
    api = (
        FakeApi()
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-old",
                    "name": cfg.class_name,
                    "start_date": "2026-09-06",
                    "status": "archived",
                }
            ],
        )
        .add(
            "POST",
            "/teaching-classes",
            {"id": "cls-new", "name": cfg.class_name, "status": "planning"},
        )
    )
    assert mod.ensure_class(api, "tok", cfg)["id"] == "cls-new"


# ─── 輪詢：暫時性錯誤容忍 ─────────────────────────────────────────────────────


def test_wait_until_provisioned_retries_transient_errors(monkeypatch):
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    cfg = _make_cfg()
    api = FakeApi().add(
        "POST",
        "/teaching-classes/cls-1/reconcile",
        Seq(
            [
                mod.ApiError("POST", "/teaching-classes/cls-1/reconcile", 503, "busy"),
                mod.ScriptError(
                    "POST /teaching-classes/cls-1/reconcile 連線中斷：reset"
                ),
                {"status": "active", "ready_machines": 2, "total_machines": 2},
            ]
        ),
    )
    result = mod.wait_until_provisioned(api, "tok", cfg, "cls-1")
    assert result["status"] == "active"


def test_wait_until_provisioned_does_not_retry_4xx(monkeypatch):
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    cfg = _make_cfg()
    api = FakeApi().add(
        "POST",
        "/teaching-classes/cls-1/reconcile",
        mod.ApiError("POST", "/teaching-classes/cls-1/reconcile", 404, "Not Found"),
    )
    with pytest.raises(mod.ApiError):
        mod.wait_until_provisioned(api, "tok", cfg, "cls-1")
    assert len(api.calls) == 1


def test_wait_until_provisioned_times_out_after_deadline(monkeypatch):
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    cfg = _make_cfg(provision_timeout=timedelta(0))
    api = FakeApi().add(
        "POST",
        "/teaching-classes/cls-1/reconcile",
        mod.ApiError("POST", "/teaching-classes/cls-1/reconcile", 503, "busy"),
    )
    with pytest.raises(mod.ScriptError, match="等待建機逾時"):
        mod.wait_until_provisioned(api, "tok", cfg, "cls-1")


def test_verify_power_retries_transient_usage_errors(monkeypatch):
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    today = datetime.now(ZoneInfo(mod.TIMEZONE)).date()
    cfg = _make_cfg(start_date=today, end_date=mod.add_months(today, 2))
    item = {
        "id": "cls-1",
        "students": [{"machines": [{"vmid": 101}, {"vmid": 102}]}],
        "instructor_machine": None,
    }
    api = FakeApi().add(
        "GET",
        "/teaching-classes/cls-1/resource-usage",
        Seq(
            [
                mod.ApiError(
                    "GET", "/teaching-classes/cls-1/resource-usage", 503, "busy"
                ),
                {
                    "items": [
                        {"vmid": 101, "status": "running"},
                        {"vmid": 102, "status": "running"},
                    ]
                },
            ]
        ),
    )
    assert mod.verify_power(api, "tok", cfg, item) is True


# ─── 沿用既有班級時比對結束日與名單 ────────────────────────────────────


def test_ensure_class_refuses_active_class_with_different_end_date():
    cfg = _make_cfg()
    api = (
        FakeApi()
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-1",
                    "name": cfg.class_name,
                    "start_date": "2026-09-07",
                    "status": "active",
                }
            ],
        )
        .add(
            "GET",
            "/teaching-classes/cls-1",
            _class_detail(cfg, status="active", end_date="2026-10-07"),
        )
    )
    with pytest.raises(mod.ScriptError, match="結束日"):
        mod.ensure_class(api, "tok", cfg)
    assert not api.called("POST", "/teaching-classes")


def test_ensure_class_refuses_active_class_missing_student():
    cfg = _make_cfg()
    api = (
        FakeApi()
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-1",
                    "name": cfg.class_name,
                    "start_date": "2026-09-07",
                    "status": "active",
                }
            ],
        )
        .add(
            "GET",
            "/teaching-classes/cls-1",
            _class_detail(
                cfg,
                status="active",
                students=[{"email": cfg.student_emails[0]}],
            ),
        )
    )
    with pytest.raises(mod.ScriptError, match="名單缺少"):
        mod.ensure_class(api, "tok", cfg)


def test_ensure_class_planning_patches_end_date_and_term():
    cfg = _make_cfg()
    api = (
        FakeApi()
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-1",
                    "name": cfg.class_name,
                    "start_date": "2026-09-07",
                    "status": "planning",
                }
            ],
        )
        .add(
            "GET",
            "/teaching-classes/cls-1",
            _class_detail(cfg, status="planning", end_date="2026-10-07", term="舊學期"),
        )
        .add("PATCH", "/teaching-classes/cls-1", _class_detail(cfg))
    )
    result = mod.ensure_class(api, "tok", cfg)
    assert result["end_date"] == cfg.end_date.isoformat()
    patch_call = next(call for call in api.calls if call[0] == "PATCH")
    assert patch_call[3] == {
        "end_date": cfg.end_date.isoformat(),
        "term": cfg.class_term,
    }


def test_ensure_class_planning_refuses_extra_student():
    cfg = _make_cfg()
    api = (
        FakeApi()
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-1",
                    "name": cfg.class_name,
                    "start_date": "2026-09-07",
                    "status": "planning",
                }
            ],
        )
        .add(
            "GET",
            "/teaching-classes/cls-1",
            _class_detail(
                cfg,
                status="planning",
                students=[{"email": email} for email in cfg.student_emails]
                + [{"email": "extra@example.com"}],
            ),
        )
    )
    with pytest.raises(mod.ScriptError, match="多出"):
        mod.ensure_class(api, "tok", cfg)


def test_ensure_class_planning_allows_missing_student_for_prepare():
    cfg = _make_cfg()
    api = (
        FakeApi()
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-1",
                    "name": cfg.class_name,
                    "start_date": "2026-09-07",
                    "status": "planning",
                }
            ],
        )
        .add(
            "GET",
            "/teaching-classes/cls-1",
            _class_detail(
                cfg,
                status="planning",
                students=[{"email": cfg.student_emails[0]}],
            ),
        )
    )
    # 缺的學生留給 prepare_and_submit 補加，不在此處擋下
    assert mod.ensure_class(api, "tok", cfg)["id"] == "cls-1"
    assert not api.called("PATCH", "/teaching-classes/cls-1")


# ─── 建立班級與課程環境的請求對照後端 schema ─────────────────────────────


def test_ensure_class_create_body_validates_against_class_create():
    cfg = _make_cfg()
    captured = {}

    def create(method, path, *, token=None, body=None, form=None):
        captured["body"] = body
        return {"id": "cls-new", "name": cfg.class_name, "status": "planning"}

    api = (
        FakeApi()
        .add("GET", "/teaching-classes", [])
        .add("POST", "/teaching-classes", create)
    )
    assert mod.ensure_class(api, "tok", cfg)["id"] == "cls-new"

    from app.schemas.teaching_class import ClassCreate

    parsed = ClassCreate.model_validate(captured["body"])
    assert parsed.slots[0].weekday == cfg.weekday
    assert str(parsed.slots[0].start_time) == "00:00:00"
    assert str(parsed.slots[0].end_time) == "23:59:00"
    # 舊欄位已被後端忽略，送了也不會生效
    assert "weekday" not in captured["body"]
    assert "start_time" not in captured["body"]
    assert "end_time" not in captured["body"]


def test_environment_body_validates_against_environment_create():
    from app.schemas.course_environment import EnvironmentCreate

    cfg = _make_cfg()
    parsed = EnvironmentCreate.model_validate(
        mod.environment_body(cfg, "local:vztmpl/ubuntu-24.04-standard_24.04-1")
    )
    assert [node.node_key for node in parsed.nodes] == list(mod.NODE_KEYS)
    assert all(node.custom_unprivileged for node in parsed.nodes)


# ─── 加入學生時不可漏掉 unavailable／invalid_email ─────────────────────


def _prepare_api(student_result):
    return (
        FakeApi()
        .add("POST", "/teaching-classes/cls-1/students", student_result)
        .add("PUT", "/teaching-classes/cls-1/instructor-machine", {})
        .add(
            "GET",
            "/teaching-classes/cls-1/capacity-preview",
            {
                "ready": True,
                "machine_count": 4,
                "cpu_cores": 4,
                "memory_mb": 2048,
                "disk_gb": 32,
                "available_ips": 10,
            },
        )
        .add(
            "POST",
            "/teaching-classes/cls-1/provision",
            {"id": "cls-1", "status": "provisioning"},
        )
    )


def test_prepare_and_submit_rejects_unavailable_student():
    cfg = _make_cfg()
    api = _prepare_api(
        {
            "added": 1,
            "not_found": [],
            "invalid_role": [],
            "invalid_email": [],
            "unavailable": [{"email": "student002@example.com", "reason": "inactive"}],
            "class": {"member_count": 1},
        }
    )
    with pytest.raises(mod.ScriptError) as caught:
        mod.prepare_and_submit(
            api, "tok", cfg, {"id": "cls-1", "course_version_id": "v1"}, "v1"
        )
    assert "student002@example.com" in str(caught.value)
    assert "inactive" in str(caught.value)
    # 停用帳號重跑 seed 解決不了，要到使用者管理處理，不要誤導操作者。
    assert "停用、待審或角色不符的帳號請到使用者管理處理" in str(caught.value)
    assert "其餘請到使用者管理" not in str(caught.value)
    assert "seed-accounts.py" not in str(caught.value)
    assert not api.called("PUT", "/teaching-classes/cls-1/instructor-machine")
    assert not api.called("POST", "/teaching-classes/cls-1/provision")


def test_prepare_and_submit_not_found_points_to_seed_accounts():
    cfg = _make_cfg()
    api = _prepare_api(
        {
            "added": 1,
            "not_found": ["student002@example.com"],
            "invalid_role": [],
            "invalid_email": [],
            "unavailable": [],
            "class": {"member_count": 1},
        }
    )
    with pytest.raises(mod.ScriptError) as caught:
        mod.prepare_and_submit(
            api, "tok", cfg, {"id": "cls-1", "course_version_id": "v1"}, "v1"
        )
    assert "student002@example.com" in str(caught.value)
    assert "seed-accounts.py" in str(caught.value)
    assert "使用者管理" not in str(caught.value)
    assert not api.called("POST", "/teaching-classes/cls-1/provision")


def test_prepare_and_submit_invalid_role_points_to_user_management():
    cfg = _make_cfg()
    api = _prepare_api(
        {
            "added": 1,
            "not_found": [],
            "invalid_role": ["student002@example.com"],
            "invalid_email": [],
            "unavailable": [],
            "class": {"member_count": 1},
        }
    )
    with pytest.raises(mod.ScriptError) as caught:
        mod.prepare_and_submit(
            api, "tok", cfg, {"id": "cls-1", "course_version_id": "v1"}, "v1"
        )
    assert "student002@example.com" in str(caught.value)
    assert "停用、待審或角色不符的帳號請到使用者管理處理" in str(caught.value)
    assert "其餘請到使用者管理" not in str(caught.value)
    assert "seed-accounts.py" not in str(caught.value)
    assert not api.called("POST", "/teaching-classes/cls-1/provision")


def test_prepare_and_submit_rejects_invalid_email():
    cfg = _make_cfg()
    api = _prepare_api(
        {
            "added": 1,
            "not_found": [],
            "invalid_role": [],
            "invalid_email": ["not-an-email"],
            "unavailable": [],
            "class": {"member_count": 1},
        }
    )
    with pytest.raises(mod.ScriptError) as caught:
        mod.prepare_and_submit(
            api, "tok", cfg, {"id": "cls-1", "course_version_id": "v1"}, "v1"
        )
    message = str(caught.value)
    assert "not-an-email" in message
    assert "STUDENT_EMAIL_PATTERN" in message
    assert "使用者管理" not in message
    assert "seed-accounts.py" not in message
    assert not api.called("POST", "/teaching-classes/cls-1/provision")


def test_prepare_and_submit_invalid_email_and_unavailable_show_separate_hints():
    cfg = _make_cfg()
    api = _prepare_api(
        {
            "added": 0,
            "not_found": [],
            "invalid_role": [],
            "invalid_email": ["not-an-email"],
            "unavailable": [{"email": "student002@example.com", "reason": "inactive"}],
            "class": {"member_count": 0},
        }
    )
    with pytest.raises(mod.ScriptError) as caught:
        mod.prepare_and_submit(
            api, "tok", cfg, {"id": "cls-1", "course_version_id": "v1"}, "v1"
        )
    message = str(caught.value)
    assert "STUDENT_EMAIL_PATTERN" in message
    assert "停用、待審或角色不符的帳號請到使用者管理處理" in message
    assert "seed-accounts.py" not in message
    assert not api.called("POST", "/teaching-classes/cls-1/provision")


def test_prepare_and_submit_rejects_member_count_mismatch():
    cfg = _make_cfg()
    api = _prepare_api(
        {
            "added": 2,
            "not_found": [],
            "invalid_role": [],
            "invalid_email": [],
            "unavailable": [],
            "class": {"member_count": 1},
        }
    )
    with pytest.raises(mod.ScriptError, match="人數對不上"):
        mod.prepare_and_submit(
            api, "tok", cfg, {"id": "cls-1", "course_version_id": "v1"}, "v1"
        )
    assert not api.called("POST", "/teaching-classes/cls-1/provision")


def test_prepare_and_submit_submits_when_all_students_added():
    cfg = _make_cfg()
    api = _prepare_api(
        {
            "added": 2,
            "not_found": [],
            "invalid_role": [],
            "invalid_email": [],
            "unavailable": [],
            "class": {"member_count": 2},
        }
    )
    result = mod.prepare_and_submit(
        api, "tok", cfg, {"id": "cls-1", "course_version_id": "v1"}, "v1"
    )
    assert result["status"] == "provisioning"
    assert api.called("POST", "/teaching-classes/cls-1/provision")


# ─── partial_failed 但工作還在跑時不可提早離開等待 ─────────────────────


def test_wait_until_provisioned_keeps_waiting_while_partial_failed_jobs_in_flight(
    monkeypatch,
):
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    cfg = _make_cfg()
    api = FakeApi().add(
        "POST",
        "/teaching-classes/cls-1/reconcile",
        Seq(
            [
                {
                    "status": "partial_failed",
                    "ready_machines": 2,
                    "total_machines": 4,
                    "provision_jobs": [{"status": "running", "failed_count": 1}],
                },
                {"status": "active", "ready_machines": 4, "total_machines": 4},
            ]
        ),
    )
    assert mod.wait_until_provisioned(api, "tok", cfg, "cls-1")["status"] == "active"
    assert len(api.calls) == 2


@pytest.mark.parametrize("job_status", ["approved", "pending", "running"])
def test_wait_until_provisioned_treats_each_building_job_status_as_in_flight(
    monkeypatch, job_status
):
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    cfg = _make_cfg()
    api = FakeApi().add(
        "POST",
        "/teaching-classes/cls-1/reconcile",
        Seq(
            [
                {
                    "status": "partial_failed",
                    "ready_machines": 1,
                    "total_machines": 4,
                    "provision_jobs": [{"status": job_status}],
                },
                {"status": "active", "ready_machines": 4, "total_machines": 4},
            ]
        ),
    )
    assert mod.wait_until_provisioned(api, "tok", cfg, "cls-1")["status"] == "active"


def test_wait_until_provisioned_returns_partial_failed_once_jobs_finished(monkeypatch):
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    cfg = _make_cfg()
    api = FakeApi().add(
        "POST",
        "/teaching-classes/cls-1/reconcile",
        {
            "status": "partial_failed",
            "ready_machines": 3,
            "total_machines": 4,
            "provision_jobs": [{"status": "completed"}, {"status": "failed"}],
        },
    )
    assert (
        mod.wait_until_provisioned(api, "tok", cfg, "cls-1")["status"]
        == "partial_failed"
    )
    assert len(api.calls) == 1


# ─── partial_failed 重跑要真的呼叫 retry-failed ─────────────────────────


def _run_past_cfg():
    today = datetime.now(ZoneInfo(mod.TIMEZONE)).date()
    start = today - timedelta(days=30)
    return _make_cfg(
        start_date=start,
        end_date=start + timedelta(days=7),
        admin_token="admin-tok",
        teacher_token="teacher-tok",
        admin_password=None,
        teacher_password=None,
    )


def _run_api(cfg, *, retry_outcome, reconcile_outcome, final_detail):
    return (
        FakeApi()
        .add(
            "GET",
            "/lxc/templates",
            [{"volid": "local:vztmpl/ubuntu-24.04-standard_24.04-1"}],
        )
        .add("GET", "/course-environments", [])
        .add(
            "POST",
            "/course-environments",
            {
                "id": "env-1",
                "name": cfg.environment_name,
                "status": "draft",
                "version_id": "v1",
            },
        )
        .add(
            "POST",
            "/course-environments/env-1/publish",
            {
                "id": "env-1",
                "name": cfg.environment_name,
                "status": "published",
                "version_id": "v1",
            },
        )
        .add(
            "GET",
            "/teaching-classes",
            [
                {
                    "id": "cls-1",
                    "name": cfg.class_name,
                    "start_date": cfg.start_date.isoformat(),
                    "status": "partial_failed",
                }
            ],
        )
        .add(
            "GET",
            "/teaching-classes/cls-1",
            Seq([_class_detail(cfg, status="partial_failed"), final_detail]),
        )
        .add("POST", "/teaching-classes/cls-1/retry-failed", retry_outcome)
        .add("POST", "/batch-provision/class/cls-1/review", {})
        .add("POST", "/teaching-classes/cls-1/reconcile", reconcile_outcome)
    )


def test_run_retries_failed_machines_and_approves(monkeypatch):
    cfg = _run_past_cfg()
    api = _run_api(
        cfg,
        retry_outcome={"id": "cls-1", "status": "pending_review"},
        reconcile_outcome={
            "id": "cls-1",
            "status": "active",
            "ready_machines": 4,
            "total_machines": 4,
        },
        final_detail=_class_detail(
            cfg, status="active", ready_machines=4, total_machines=4
        ),
    )
    monkeypatch.setattr(mod, "Api", lambda base_url: api)

    assert mod.run(cfg) == 0
    assert api.called("POST", "/teaching-classes/cls-1/retry-failed")
    review_call = next(
        call for call in api.calls if call[1] == "/batch-provision/class/cls-1/review"
    )
    assert review_call[2] == "admin-tok"


def test_run_reports_failure_when_retry_is_refused(monkeypatch):
    cfg = _run_past_cfg()
    api = _run_api(
        cfg,
        retry_outcome=mod.ApiError(
            "POST", "/teaching-classes/cls-1/retry-failed", 400, "still building"
        ),
        reconcile_outcome={
            "id": "cls-1",
            "status": "partial_failed",
            "ready_machines": 2,
            "total_machines": 4,
            "provision_jobs": [],
        },
        final_detail=_class_detail(
            cfg, status="partial_failed", ready_machines=2, total_machines=4
        ),
    )
    monkeypatch.setattr(mod, "Api", lambda base_url: api)

    assert mod.run(cfg) == 1
    assert api.called("POST", "/teaching-classes/cls-1/retry-failed")
    assert not api.called("POST", "/batch-provision/class/cls-1/review")
