"""schema 修正的回歸測試（純 schema，不需要 DB）。"""

import uuid
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.core.i18n import t
from app.exceptions import BadRequestError
from app.models.ai_api_request import AIAPIRequestStatus
from app.models.user_feedback import UserFeedbackCategory
from app.models.vm_request import VMRequestStatus
from app.schemas.ai_api import (
    AIAPICredentialUpdate,
    AIAPIRequestCreate,
    AIAPIRequestReview,
)
from app.schemas.classroom import ClassroomStudent
from app.schemas.ip_management import SubnetConfigCreate
from app.schemas.push import PushSubscriptionCreate
from app.schemas.quota import GlobalQuotaUpdate
from app.schemas.resource import LXCCreateRequest, VMCreateRequest
from app.schemas.setup import SetupAdminResult
from app.schemas.template import (
    TemplateCloneRequest,
    VMTemplateCreate,
    VMTemplateUpdate,
)
from app.schemas.user import UpdatePassword, UserPublic, UserUpdate
from app.schemas.user_feedback import UserFeedbackCreate
from app.schemas.vm_request import VMRequestCreate, VMRequestPublic
from app.services.vm import vm_request_availability_service

# ---- 回應 schema 不重驗信箱格式 ----


@pytest.mark.parametrize("email", ["alice@school.local", "jdoe"])
def test_response_schemas_accept_stored_non_rfc_email(email: str) -> None:
    user = UserPublic(
        id=uuid.uuid4(), email=email, is_active=True, role="student", is_superuser=False
    )
    assert user.email == email
    assert ClassroomStudent(user_id=uuid.uuid4(), email=email).email == email
    result = SetupAdminResult(
        email=email, full_name=None, created=True, default_admin_disabled=False
    )
    assert result.email == email


# ---- 背景建機 schema 至少收得和課程環境節點一樣寬 ----


def test_internal_create_schemas_accept_environment_node_bounds() -> None:
    lxc = LXCCreateRequest(
        hostname="lab",
        ostemplate="local:vztmpl/debian.tar.zst",
        cores=64,
        memory=131072,
        rootfs_size=2000,
        password="secret1",
        environment_type="Custom",
    )
    assert (lxc.cores, lxc.memory, lxc.rootfs_size) == (64, 131072, 2000)

    vm = VMCreateRequest(
        hostname="lab",
        template_id=9000,
        username="student",
        password="secret1",
        cores=48,
        memory=256,
        disk_size=8,
        environment_type="Custom",
    )
    assert (vm.cores, vm.memory, vm.disk_size) == (48, 256, 8)

    with pytest.raises(ValidationError):
        VMCreateRequest(
            hostname="lab",
            template_id=9000,
            username="student",
            password="secret1",
            cores=65,
            environment_type="Custom",
        )


def test_vm_request_create_expiry_date_range() -> None:
    from datetime import date, timedelta

    from app.schemas.vm_request import MAX_EXPIRY_DAYS

    today = datetime.now(timezone.utc).date()
    base = {
        "reason": "for the course lab",
        "resource_type": "qemu",
        "hostname": "lab",
    }
    assert (
        VMRequestCreate(**base, expiry_date=today + timedelta(days=30)).expiry_date
        == today + timedelta(days=30)
    )
    assert (
        VMRequestCreate(
            **base, expiry_date=today + timedelta(days=MAX_EXPIRY_DAYS)
        ).expiry_date
        == today + timedelta(days=MAX_EXPIRY_DAYS)
    )
    with pytest.raises(ValidationError):
        VMRequestCreate(**base, expiry_date=date(9999, 12, 31))
    with pytest.raises(ValidationError):
        VMRequestCreate(
            **base, expiry_date=today + timedelta(days=MAX_EXPIRY_DAYS + 1)
        )
    with pytest.raises(ValidationError):
        VMRequestCreate(**base, expiry_date=today)


def test_vm_request_create_bounds_unchanged() -> None:
    req = VMRequestCreate(
        reason="for the course lab",
        resource_type="qemu",
        hostname="lab",
        cores=64,
        memory=128,
        disk_size=2000,
    )
    assert (req.cores, req.memory, req.disk_size) == (64, 128, 2000)
    with pytest.raises(ValidationError):
        VMRequestCreate(
            reason="for the course lab", resource_type="qemu", hostname="lab", cores=65
        )


# ---- 克隆 hostname 在 schema 就擋掉不合法名稱 ----


@pytest.mark.parametrize(
    "hostname", ["a..b", "lab.", ".lab", "Ubuntu 22.04 Lab", "lab_1", "-lab", "a" * 64]
)
def test_template_clone_rejects_invalid_hostname(hostname: str) -> None:
    with pytest.raises(ValidationError):
        TemplateCloneRequest(hostname=hostname)


@pytest.mark.parametrize("hostname", ["web", "web.lab", "web-01", "開發機", None])
def test_template_clone_accepts_valid_hostname(hostname: str | None) -> None:
    assert TemplateCloneRequest(hostname=hostname).hostname == hostname


# ---- 非標準 IPv4 寫法不能繞過推播 endpoint 的私有位址檢查 ----


def _push(endpoint: str) -> PushSubscriptionCreate:
    return PushSubscriptionCreate(
        endpoint=endpoint, keys={"p256dh": "k", "auth": "a"}
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.1/x",
        "https://2130706433/x",
        "https://0x7f.0.0.1/x",
        "https://0x7f.1/x",
        "https://127.0.0.1./x",
        "https://localhost./x",
        "https://[::ffff:10.0.0.5]/x",
        "https://10.0.0.5/x",
        # 公網 IP 字面值也不是推播服務網域，一樣拒絕
        "https://8.8.8.8/x",
    ],
)
def test_push_endpoint_rejects_private_numeric_hosts(endpoint: str) -> None:
    with pytest.raises(ValidationError):
        _push(endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
    ],
)
def test_push_endpoint_accepts_public_hosts(endpoint: str) -> None:
    assert _push(endpoint).endpoint == endpoint


# ---- 拒絕 /0～/7 這種不合理的超大子網，/8 照收 ----


def _subnet(cidr: str) -> SubnetConfigCreate:
    return SubnetConfigCreate(
        cidr=cidr, gateway="10.0.0.1", bridge_name="vmbr1", gateway_vm_ip="10.0.0.2"
    )


@pytest.mark.parametrize("cidr", ["0.0.0.0/0", "10.0.0.0/7", "10.0.0.0/32"])
def test_subnet_rejects_unreasonable_prefix(cidr: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _subnet(cidr)
    message = exc_info.value.errors()[0]["msg"]
    # locale key 必須解析成文字；缺翻譯時 translate() 會原樣回傳 key
    for key in ("cidr_no_slash32", "cidr_prefix_too_short", "invalid_cidr"):
        assert key not in message
    if cidr.endswith("/32"):
        assert t("ip.cidr_no_slash32") in message
    else:
        # 過大的網段要用專屬、已翻譯的訊息，不能夾帶英文片段
        assert t("ip.cidr_prefix_too_short", min_prefix=8) in message
        assert "prefix must be" not in message


@pytest.mark.parametrize("cidr", ["10.0.0.0/8", "172.16.0.0/16", "192.168.1.0/24"])
def test_subnet_accepts_common_prefix(cidr: str) -> None:
    assert _subnet(cidr).cidr == cidr


# ---- AI API 期限與審核結果只收已知值 ----


@pytest.mark.parametrize("duration", ["1d", "7d", "30d", "90d", "never"])
def test_ai_api_request_accepts_known_durations(duration: str) -> None:
    req = AIAPIRequestCreate(purpose="x" * 10, duration=duration)
    assert req.duration == duration


def test_ai_api_request_defaults_to_never() -> None:
    assert AIAPIRequestCreate(purpose="x" * 10).duration == "never"


@pytest.mark.parametrize("duration", ["1h", "91d", "180d", "30D", "1w", "7 days", ""])
def test_ai_api_request_rejects_unknown_duration(duration: str) -> None:
    with pytest.raises(ValidationError):
        AIAPIRequestCreate(purpose="x" * 10, duration=duration)


def test_ai_api_review_rejects_pending() -> None:
    with pytest.raises(ValidationError):
        AIAPIRequestReview(status="pending")
    for status in (AIAPIRequestStatus.approved, AIAPIRequestStatus.rejected):
        assert AIAPIRequestReview(status=status.value).status == status


# ---- AI API 文字欄位：控制字元與全空白在 schema 就擋下 ----


@pytest.mark.parametrize("char", ["\x00", "\x01", "\x0b", "\x1f", "\x7f"])
def test_ai_api_request_rejects_control_characters_in_purpose(char: str) -> None:
    with pytest.raises(ValidationError):
        AIAPIRequestCreate(purpose=f"課堂專題測試使用{char} abcdef")


@pytest.mark.parametrize("char", ["\x00", "\x01", "\x7f"])
def test_ai_api_request_rejects_control_characters_in_key_name(char: str) -> None:
    with pytest.raises(ValidationError):
        AIAPIRequestCreate(purpose="x" * 10, api_key_name=f"test{char}key")


def test_ai_api_review_rejects_control_characters_in_comment() -> None:
    with pytest.raises(ValidationError):
        AIAPIRequestReview(
            status=AIAPIRequestStatus.approved, review_comment="ok\x00done"
        )


def test_ai_api_credential_update_rejects_control_characters() -> None:
    with pytest.raises(ValidationError):
        AIAPICredentialUpdate(api_key_name="test\x00key")


def test_ai_api_request_rejects_whitespace_only_text() -> None:
    with pytest.raises(ValidationError):
        AIAPIRequestCreate(purpose="          ", api_key_name=" ")
    # 原始長度夠、去掉前後空白後不夠的用途也要擋下
    with pytest.raises(ValidationError):
        AIAPIRequestCreate(purpose="  abcdefg  ")
    with pytest.raises(ValidationError):
        AIAPICredentialUpdate(api_key_name="   ")


def test_ai_api_text_fields_are_stripped() -> None:
    req = AIAPIRequestCreate(
        purpose="  課堂專題測試使用範例說明  ", api_key_name="  test  "
    )
    assert req.purpose == "課堂專題測試使用範例說明"
    assert req.api_key_name == "test"
    assert AIAPICredentialUpdate(api_key_name="  key  ").api_key_name == "key"
    review = AIAPIRequestReview(
        status=AIAPIRequestStatus.approved, review_comment="  ok  "
    )
    assert review.review_comment == "ok"
    assert (
        AIAPIRequestReview(
            status=AIAPIRequestStatus.approved, review_comment="   "
        ).review_comment
        is None
    )
    assert AIAPIRequestReview(status=AIAPIRequestStatus.approved).review_comment is None


def test_ai_api_request_allows_multiline_purpose() -> None:
    # 用途是多行 textarea，換行與 Tab 不是控制字元
    req = AIAPIRequestCreate(purpose="課堂專題\n\t第一行說明")
    assert req.purpose == "課堂專題\n\t第一行說明"


def test_ai_api_review_openapi_only_advertises_decisions() -> None:
    from app.api.routes import ai_api

    app = FastAPI()
    app.include_router(ai_api.router)
    operation = app.openapi()["paths"]["/ai-api/requests/{request_id}/review"]["post"]
    status_schema = operation["requestBody"]["content"]["application/json"]["schema"][
        "properties"
    ]["status"]
    assert status_schema["enum"] == ["approved", "rejected"]


def test_ai_api_openapi_does_not_expose_bulk_reject() -> None:
    from app.api.routes import ai_api

    app = FastAPI()
    app.include_router(ai_api.router)

    assert "/ai-api/requests/bulk-reject" not in app.openapi()["paths"]


# ---- 不合法時區回 400，不是 500 ----


@pytest.mark.parametrize("tz", ["/UTC", "../etc", "zone.tab", "Not/AZone"])
def test_availability_invalid_timezone_is_bad_request(tz: str) -> None:
    with pytest.raises(BadRequestError):
        vm_request_availability_service._resolve_timezone(tz)


# ---- 目前密碼不套新密碼的長度規則 ----


def test_update_password_accepts_short_current_password() -> None:
    body = UpdatePassword(current_password="abc12", new_password="newpassword1")
    assert body.current_password == "abc12"
    with pytest.raises(ValidationError):
        UpdatePassword(current_password="", new_password="newpassword1")
    with pytest.raises(ValidationError):
        UpdatePassword(current_password="abc12", new_password="short")


# ---- 全域配額同時進行數不能超過 PostgreSQL integer 範圍 ----


@pytest.mark.parametrize("value", [-1, 2147483648, 3000000000])
def test_global_quota_rejects_ai_max_in_progress_out_of_range(value: int) -> None:
    with pytest.raises(ValidationError):
        GlobalQuotaUpdate(ai_max_in_progress=value)


@pytest.mark.parametrize("value", [0, 200, 2147483647])
def test_global_quota_accepts_ai_max_in_progress_within_range(value: int) -> None:
    assert GlobalQuotaUpdate(ai_max_in_progress=value).ai_max_in_progress == value


# ---- 回饋內容的長度依還原 CRLF 並去空白後的文字計算 ----


def test_feedback_content_counts_crlf_as_one_line_break() -> None:
    # multipart 會把每個 LF 換成 CRLF；畫面上 1980 字送出後原始字串是 2020 字，
    # 還原後仍應在 2000 字上限內，且存下來的內容用 LF。
    content = ("word\r\n" * 40) + ("x" * 1780)
    assert len(content) == 2020
    feedback = UserFeedbackCreate(category=UserFeedbackCategory.bug, content=content)
    assert feedback.content == ("word\n" * 40) + ("x" * 1780)
    assert len(feedback.content) == 1980


def test_feedback_content_strips_and_normalizes_line_breaks() -> None:
    feedback = UserFeedbackCreate(
        category=UserFeedbackCategory.other, content="  hello\r\nworld  "
    )
    assert feedback.content == "hello\nworld"


@pytest.mark.parametrize(
    "content",
    [
        "a" * 2001,
        "a" * 2001 + "\r\n",
        "   ",
    ],
)
def test_feedback_content_rejects_over_limit_or_blank(content: str) -> None:
    with pytest.raises(ValidationError):
        UserFeedbackCreate(category=UserFeedbackCategory.bug, content=content)


# ---- 使用者同時進行數覆寫不能超過 PostgreSQL integer 範圍 ----


@pytest.mark.parametrize("value", [-1, 2147483648, 9999999999])
def test_user_update_rejects_ai_max_in_progress_override_out_of_range(
    value: int,
) -> None:
    with pytest.raises(ValidationError):
        UserUpdate(ai_max_in_progress_override=value)


@pytest.mark.parametrize("value", [0, 10, 2147483647])
def test_user_update_accepts_ai_max_in_progress_override_within_range(
    value: int,
) -> None:
    assert UserUpdate(ai_max_in_progress_override=value).ai_max_in_progress_override == value


# ---- 範本預設記憶體要和建機規格一樣收在 SPEC_MEMORY 範圍內 ----


@pytest.mark.parametrize("value", [127, 131073, 2147483648, 9999999999])
def test_template_create_rejects_default_memory_out_of_range(value: int) -> None:
    with pytest.raises(ValidationError):
        VMTemplateCreate(source_vmid=9001, name="lab", default_memory=value)


@pytest.mark.parametrize("value", [128, 32768, 131072])
def test_template_create_accepts_default_memory_within_range(value: int) -> None:
    data = VMTemplateCreate(source_vmid=9001, name="lab", default_memory=value)
    assert data.default_memory == value


@pytest.mark.parametrize("value", [127, 131073, 2147483648, 9999999999])
def test_template_update_rejects_default_memory_out_of_range(value: int) -> None:
    with pytest.raises(ValidationError):
        VMTemplateUpdate(default_memory=value)


@pytest.mark.parametrize("value", [128, 32768, 131072])
def test_template_update_accepts_default_memory_within_range(value: int) -> None:
    assert VMTemplateUpdate(default_memory=value).default_memory == value


# ---- 建立申請單的模板相關欄位與 PlacementRequest 上限一致 ----


def _vm_request_payload(**overrides) -> dict:
    payload = {
        "reason": "for the course lab",
        "resource_type": "lxc",
        "hostname": "lab",
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    "field,value",
    [
        ("ostemplate", "x" * 513),
        ("gpu_mapping_id", "x" * 129),
        ("template_id", 0),
        ("template_id", -1),
    ],
)
def test_vm_request_create_rejects_oversized_template_fields(
    field: str, value: object
) -> None:
    with pytest.raises(ValidationError):
        VMRequestCreate(**_vm_request_payload(**{field: value}))


def test_vm_request_create_accepts_template_field_boundaries() -> None:
    request = VMRequestCreate(
        **_vm_request_payload(
            ostemplate="x" * 512,
            gpu_mapping_id="x" * 128,
            template_id=1,
        )
    )
    assert request.ostemplate == "x" * 512
    assert request.gpu_mapping_id == "x" * 128
    assert request.template_id == 1


# ---- VMRequestPublic 不再宣告永遠是 null 的排程與批次欄位 ----


def test_vm_request_public_omits_never_populated_schedule_fields() -> None:
    public = VMRequestPublic(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        reason="for the course lab",
        resource_type="lxc",
        hostname="lab",
        cores=2,
        memory=2048,
        storage="local-lvm",
        environment_type="Custom",
        status=VMRequestStatus.pending,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    dumped = public.model_dump()
    assert not {
        "recurrence_rule",
        "recurrence_duration_minutes",
        "schedule_timezone",
        "next_window_start",
        "next_window_end",
        "batch_job_id",
    } & set(dumped)
