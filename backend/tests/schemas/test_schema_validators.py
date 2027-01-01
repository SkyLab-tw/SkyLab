"""app.schemas 各模組 validator 分支覆蓋測試（resource_settings、ip_management、resource、
course_environment、firewall、push、template、gateway、teaching_class）。"""

import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.core.i18n import translate
from app.schemas.course_environment import (
    MAX_DRAFT_BYTES,
    EnvironmentDraftIn,
    EnvironmentEdgeIn,
    EnvironmentNodeIn,
)
from app.schemas.firewall import PortSpec, PublishedServiceCreate
from app.schemas.gateway import GatewayInstallOptions
from app.schemas.ip_management import SubnetConfigCreate
from app.schemas.proxmox_config import (
    ProxmoxConnectionCreate,
    ProxmoxConnectionUpdateIn,
)
from app.schemas.push import is_allowed_push_endpoint
from app.schemas.resource import (
    BatchActionRequest,
    DirectSpecUpdateRequest,
    RRDDataPoint,
    SessionStatusResponse,
)
from app.schemas.resource_settings import (
    AuthorizedKeyRemoveRequest,
    AuthorizedKeyRequest,
    BootOptionsUpdate,
    PasswordResetRequest,
    ResourceShareCreate,
    ResourceTransferRequest,
)
from app.schemas.teaching_class import ClassPatch, WeekIn
from app.schemas.template import TemplateCloneRequest
from app.schemas.vm_request import VMRequestCreate

# --- resource_settings -------------------------------------------------------


def test_boot_options_without_boot_order_keeps_none() -> None:
    body = BootOptionsUpdate(boot_order=None, eject_cdrom=True)
    assert body.boot_order is None


def test_boot_options_dedupes_and_rejects_bad_keys() -> None:
    body = BootOptionsUpdate(boot_order=[" scsi0 ", "net0", "scsi0"])
    assert body.boot_order == ["scsi0", "net0"]
    with pytest.raises(ValidationError):
        BootOptionsUpdate(boot_order=["floppy0"])


def test_boot_options_needs_something_and_exclusive_cdrom() -> None:
    with pytest.raises(ValidationError):
        BootOptionsUpdate()
    with pytest.raises(ValidationError):
        BootOptionsUpdate(cdrom_iso="local:iso/a.iso", eject_cdrom=True)


def test_password_reset_rejects_whitespace() -> None:
    assert PasswordResetRequest(password="Secret123").password == "Secret123"
    assert PasswordResetRequest(password=None).password is None
    with pytest.raises(ValidationError):
        PasswordResetRequest(password="Secret 123")


@pytest.mark.parametrize(
    "bad_password",
    # NUL 與其他控制字元會讓 SHA-512 crypt 雜湊丟 ValueError、API 回 500，
    # 所以要在 schema 層回 422；空白（Zs）不算 Cc，仍由既有的 whitespace 檢查擋
    ["Abcd1234\x00x", "Abcd1234\x07x", "Abcd1234\x7fx", "Abcd1234\x85x"],
)
def test_password_fields_reject_control_characters(bad_password: str) -> None:
    with pytest.raises(ValidationError):
        PasswordResetRequest(password=bad_password)
    with pytest.raises(ValidationError):
        TemplateCloneRequest(login_password=bad_password)
    with pytest.raises(ValidationError):
        VMRequestCreate(
            reason="for the course lab",
            resource_type="qemu",
            hostname="lab",
            password=bad_password,
        )
    # 沒有控制字元的密碼照常通過，None 也不受影響
    assert PasswordResetRequest(password="Secret123").password == "Secret123"
    assert (
        TemplateCloneRequest(login_password="Secret123").login_password == "Secret123"
    )
    assert (
        VMRequestCreate(
            reason="for the course lab",
            resource_type="qemu",
            hostname="lab",
            password="Secret123",
        ).password
        == "Secret123"
    )


_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


def test_authorized_key_is_normalized() -> None:
    body = AuthorizedKeyRequest(public_key=f"  {_KEY}   user@host  ")
    assert body.public_key == f"{_KEY} user@host"


def test_authorized_key_rejects_multiple_or_invalid_keys() -> None:
    with pytest.raises(ValidationError):
        AuthorizedKeyRequest(public_key=f"{_KEY}\n{_KEY}")
    with pytest.raises(ValidationError):
        AuthorizedKeyRequest(public_key="not-a-key " + "A" * 30)


def test_authorized_key_remove_accepts_lines_add_would_reject() -> None:
    # 刪除端要能刪清單上原樣列出的每一行：選項前綴、ssh-dss、憑證類
    # 都不做金鑰格式檢查，內部空白與首尾空白的處理比照整行比對
    for line in [
        'from="10.0.0.0/8" ssh-ed25519 AAAAkey user@host',
        'command="echo hi" ssh-ed25519 AAAAkey user@host',
        "ssh-dss AAAAkey user@host",
        "ssh-ed25519-cert-v01@openssh.com AAAAkey user@host",
        "restrict  ssh-ed25519 AAAAkey user@host",
        "# hand-maintained note",
    ]:
        body = AuthorizedKeyRemoveRequest(public_key=f"  {line}  ")
        assert body.public_key == line
    # 新增端仍拒絕這些格式，避免把選項前綴誤當金鑰寫進去
    with pytest.raises(ValidationError):
        AuthorizedKeyRequest(
            public_key='from="10.0.0.0/8" ssh-ed25519 AAAAkey user@host'
        )
    with pytest.raises(ValidationError):
        AuthorizedKeyRequest(public_key="ssh-dss AAAAkey user@host")


def test_authorized_key_remove_rejects_empty_and_multiple_lines() -> None:
    for bad in ["", "   ", f"{_KEY}\n{_KEY}", f"{_KEY}\r\n{_KEY}", "x" * 4097]:
        with pytest.raises(ValidationError):
            AuthorizedKeyRemoveRequest(public_key=bad)


# --- ip_management -----------------------------------------------------------


def _subnet(**overrides: Any) -> SubnetConfigCreate:
    data: dict[str, Any] = {
        "cidr": "10.0.0.0/24",
        "gateway": "10.0.0.1",
        "bridge_name": "vmbr1",
        "gateway_vm_ip": "10.0.0.2",
    }
    data.update(overrides)
    return SubnetConfigCreate(**data)


def test_subnet_public_host_normalization() -> None:
    assert _subnet(forward_public_host=None).forward_public_host is None
    assert _subnet(forward_public_host="  ").forward_public_host is None
    assert _subnet(forward_public_host=" lab.example.com ").forward_public_host == (
        "lab.example.com"
    )
    with pytest.raises(ValidationError):
        _subnet(forward_public_host="a" * 256)


def test_subnet_rejects_invalid_cidr_and_ip() -> None:
    with pytest.raises(ValidationError):
        _subnet(cidr="not-a-network")
    with pytest.raises(ValidationError):
        _subnet(gateway="999.1.1.1")


def test_subnet_bridge_name_must_not_be_blank_or_invalid() -> None:
    assert _subnet(bridge_name=" vmbr-1.0 ").bridge_name == "vmbr-1.0"
    assert _subnet(bridge_name="a" * 50).bridge_name == "a" * 50
    for bad in ("", "   ", "a" * 51, "vm br0", "vmbr;rm"):
        with pytest.raises(ValidationError):
            _subnet(bridge_name=bad)


def test_bridge_name_error_message_is_translated() -> None:
    # 三個語系都要有翻譯（缺翻譯時 translate 會原樣回傳 key）
    for lang in ("zh-TW", "en", "ja"):
        assert translate("ip.invalid_bridge_name", lang) != "ip.invalid_bridge_name"


def test_subnet_blocks_none_and_invalid() -> None:
    assert _subnet(extra_blocked_subnets=None).extra_blocked_subnets == []
    blocks = _subnet(
        extra_blocked_subnets="10.1.0.0/16\n10.2.0.5, 10.1.0.0/16"
    ).extra_blocked_subnets
    assert blocks == ["10.1.0.0/16", "10.2.0.5"]
    with pytest.raises(ValidationError):
        _subnet(extra_blocked_subnets=["10.1.0.0/40"])


def test_subnet_block_validator_skips_blank_items() -> None:
    # mode="before" 的正規化已經濾掉空白項目；直接呼叫 after validator 才走得到這個防禦分支
    assert SubnetConfigCreate.validate_blocks(["  ", "10.3.0.1"]) == ["10.3.0.1"]


# --- resource ----------------------------------------------------------------


def test_direct_spec_update_requires_a_field() -> None:
    assert DirectSpecUpdateRequest(cores=2).cores == 2
    with pytest.raises(ValidationError):
        DirectSpecUpdateRequest()


def test_direct_spec_update_rejects_legacy_relative_disk_increment() -> None:
    with pytest.raises(ValidationError, match="requested_disk"):
        DirectSpecUpdateRequest(disk_size="+10G")


def test_batch_action_validates_action() -> None:
    assert BatchActionRequest(vmids=[100], action="start").action == "start"
    with pytest.raises(ValidationError):
        BatchActionRequest(vmids=[100], action="explode")


# --- course_environment ------------------------------------------------------


def _node(**overrides: Any) -> EnvironmentNodeIn:
    data: dict[str, Any] = {
        "node_key": "web",
        "name": "Web",
        "role": "server",
        "resource_type": "qemu",
        "cpu": 1,
        "memory_mb": 1024,
        "disk_gb": 10,
    }
    data.update(overrides)
    return EnvironmentNodeIn(**data)


def test_node_template_source_requires_template_id() -> None:
    with pytest.raises(ValidationError):
        _node(source_type="template")


def test_node_custom_source_requires_image() -> None:
    with pytest.raises(ValidationError):
        _node(source_type="custom", custom_image_ref="  ")


@pytest.mark.parametrize("ref", ["abc", "0"])
def test_node_custom_qemu_requires_positive_vmid(ref: str) -> None:
    with pytest.raises(ValidationError):
        _node(source_type="custom", custom_image_ref=ref)


def test_edge_rejects_same_node() -> None:
    with pytest.raises(ValidationError):
        EnvironmentEdgeIn(source_node_key="a", target_node_key="a")


def test_draft_size_limit() -> None:
    with pytest.raises(ValidationError, match="256 KiB"):
        EnvironmentDraftIn(configuration={"blob": "x" * MAX_DRAFT_BYTES}, editor={})


# --- firewall ----------------------------------------------------------------


def test_protocol_non_string_passes_through_to_type_check() -> None:
    with pytest.raises(ValidationError):
        PortSpec(port=22, protocol=6)


def test_published_service_domain_non_string_kept() -> None:
    body = PublishedServiceCreate(port=22, domain=None)
    assert body.domain is None
    assert body.mode == "firewall_only"


# --- push --------------------------------------------------------------------


def test_push_endpoint_unparseable_by_sender_is_rejected() -> None:
    # urlsplit 接受、urllib3 卻解析失敗：兩邊結果不一致就不能放行
    assert is_allowed_push_endpoint("https://a%zz.push.apple.com/x") is False
    assert is_allowed_push_endpoint("https://fcm.googleapis.com/fcm/send/abc") is True


# --- template ----------------------------------------------------------------


# --- gateway -----------------------------------------------------------------


def test_gateway_monitoring_sources_skip_blank() -> None:
    options = GatewayInstallOptions(
        monitoring_allow_from=["  ", "10.0.0.5/24", "10.0.0.0/24"]
    )
    assert options.monitoring_allow_from == ["10.0.0.0/24"]


def test_gateway_install_listen_port_must_match_backend_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "WIREGUARD_ENDPOINT_PORT", 51822)
    # 預設值跟著後端設定走，明確帶同一個 port 也接受
    assert GatewayInstallOptions().listen_port == 51822
    assert GatewayInstallOptions(listen_port=51822).listen_port == 51822
    # 改成別的 port 會讓用戶端拿到的 endpoint 對不上實際監聽的 port
    with pytest.raises(ValidationError):
        GatewayInstallOptions(listen_port=51821)
    with pytest.raises(ValidationError):
        GatewayInstallOptions(listen_port=39000)


# --- proxmox_config ----------------------------------------------------------


def _connection(**overrides: Any) -> ProxmoxConnectionCreate:
    data: dict[str, Any] = {
        "name": "pve1",
        "host": "10.0.0.10",
        "user": "root@pam",
        "password": "secret",
    }
    data.update(overrides)
    return ProxmoxConnectionCreate(**data)


def test_proxmox_connection_gateway_ip_must_be_ipv4() -> None:
    assert _connection(gateway_ip=" 10.10.0.1 ").gateway_ip == "10.10.0.1"
    assert _connection(gateway_ip="").gateway_ip is None
    assert _connection(gateway_ip=None).gateway_ip is None
    for bad in ("10.10.0.1/24", "gateway.example", "10.10.0.999"):
        with pytest.raises(ValidationError):
            _connection(gateway_ip=bad)
    # 更新用的 schema 同樣檢查；空字串視為清空
    assert ProxmoxConnectionUpdateIn(gateway_ip=" 10.10.0.2 ").gateway_ip == (
        "10.10.0.2"
    )
    assert ProxmoxConnectionUpdateIn(gateway_ip="").gateway_ip is None
    with pytest.raises(ValidationError):
        ProxmoxConnectionUpdateIn(gateway_ip="10.10.0.1/24")


def test_proxmox_connection_update_rejects_empty_password() -> None:
    assert ProxmoxConnectionUpdateIn(password=None).password is None
    assert ProxmoxConnectionUpdateIn(password="new-secret").password == "new-secret"
    with pytest.raises(ValidationError):
        ProxmoxConnectionUpdateIn(password="")


def test_proxmox_connection_default_node_length_matches_table() -> None:
    assert _connection(default_node="node-1").default_node == "node-1"
    with pytest.raises(ValidationError):
        _connection(default_node="n" * 256)
    with pytest.raises(ValidationError):
        ProxmoxConnectionUpdateIn(default_node="n" * 256)


# --- teaching_class ----------------------------------------------------------


def test_class_patch_timezone_none_is_allowed() -> None:
    assert ClassPatch(timezone=None).timezone is None


def test_week_title_is_capped_at_255_chars() -> None:
    # 資料表是 String(255)：超過要在 schema 階段回 422，而不是 flush 時 500
    assert WeekIn(id=uuid.uuid4(), title="x" * 255).title == "x" * 255
    with pytest.raises(ValidationError):
        WeekIn(id=uuid.uuid4(), title="x" * 256)


# --- 共享與轉移的信箱 ------------------------------------------------


def test_share_and_transfer_accept_local_domain_emails() -> None:
    # *.local 是 LDAP 常見網域，EmailStr 會在查找前就拒絕；這裡只要形狀正確
    assert ResourceShareCreate(email="bob@school.local").email == "bob@school.local"
    assert ResourceTransferRequest(email="bob@school.local").email == "bob@school.local"
    assert (
        ResourceShareCreate(email="  alice@example.com  ").email == "alice@example.com"
    )


def test_share_and_transfer_reject_malformed_emails() -> None:
    for bad in [
        "not-an-email",
        "@example.com",
        "alice@",
        "a@b@example.com",
        "a b@example.com",
        "",
    ]:
        with pytest.raises(ValidationError):
            ResourceShareCreate(email=bad)
        with pytest.raises(ValidationError):
            ResourceTransferRequest(email=bad)
    with pytest.raises(ValidationError):
        ResourceShareCreate(email="a" * 252 + "@x.co")


# --- session-status 與 RRD -----------------------------------


def test_session_status_accepts_all_db_auto_stop_reasons() -> None:
    # 資料表 CHECK 允許四種原因，governance 會寫入 ttl_expired 與 idle
    for reason in ["ttl_expired", "idle", "window_grace", "practice_quota"]:
        status = SessionStatusResponse(vmid=100, running=True, auto_stop_reason=reason)
        assert status.auto_stop_reason == reason
    assert SessionStatusResponse(vmid=100, running=True).auto_stop_reason is None
    with pytest.raises(ValidationError):
        SessionStatusResponse(vmid=100, running=True, auto_stop_reason="unknown")


def test_session_status_name_and_resource_type_are_optional() -> None:
    # 學生警告要靠名稱辨識機器；拿不到 PVE 資訊時兩個欄位都應為 None
    status = SessionStatusResponse(vmid=100, running=True)
    assert status.name is None
    assert status.resource_type is None
    for resource_type in ["qemu", "lxc"]:
        status = SessionStatusResponse(
            vmid=100, running=True, name="student-pc-01", resource_type=resource_type
        )
        assert status.name == "student-pc-01"
        assert status.resource_type == resource_type
    with pytest.raises(ValidationError):
        SessionStatusResponse(vmid=100, running=True, resource_type="vm")


def test_rrd_data_point_accepts_fractional_maxcpu() -> None:
    # 核心數在取樣區間內改變時，RRD AVERAGE 彙整值是加權平均（例如 2.6）
    point = RRDDataPoint(time=1_700_000_000, maxcpu=2.6)
    assert point.maxcpu == 2.6
    assert RRDDataPoint(time=1_700_000_000, maxcpu=2).maxcpu == 2.0
    assert RRDDataPoint(time=1_700_000_000).maxcpu is None
