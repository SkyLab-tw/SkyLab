"""Schema 驗證訊息要跟著請求語言走，不可寫死單一語言。

每個觸發情境在三個語系下都要擋下，而且錯誤訊息要等於該語系目錄裡
對應鍵的翻譯；缺翻譯時 ``translate`` 會原樣回傳鍵，斷言就失敗。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.core.i18n import translate
from app.core.request_context import RequestContext, set_request_context
from app.schemas.ai_api import AIAPIRequestCreate
from app.schemas.course_environment import (
    MAX_DRAFT_BYTES,
    EnvironmentDraftIn,
)
from app.schemas.firewall import ConnectionCreate, PublishedServiceCreate
from app.schemas.gateway import GatewayInstallOptions
from app.schemas.ip_management import SubnetConfigCreate
from app.schemas.push import PushSubscriptionCreate
from app.schemas.resource import (
    BatchActionRequest,
    DirectSpecUpdateRequest,
    LXCCreateRequest,
    VMCreateRequest,
)
from app.schemas.resource_settings import (
    AuthorizedKeyRemoveRequest,
    AuthorizedKeyRequest,
    BootOptionsUpdate,
    PasswordResetRequest,
    ResourceShareCreate,
)
from app.schemas.spec_change_request import (
    SpecChangeRequestCreate,
    SpecChangeRequestReview,
)
from app.schemas.template import TemplateCloneRequest, VMTemplateUpdate
from app.schemas.vm_request import MAX_EXPIRY_DAYS, VMRequestCreate

LANGUAGES = ("zh-TW", "en", "ja")

# 本次新增的鍵：三個語系都要有翻譯，否則會原樣顯示鍵名
NEW_KEYS = [
    "spec_change.no_expiry_only_expiry",
    "spec_change.no_expiry_with_expiry_date",
    "spec_change.expiry_fields_only_expiry",
    "spec_change.gpus_only_gpu",
    "spec_change.gpu_list_required",
    "spec_change.gpu_with_other_fields",
    "firewall.domain_and_external_port_exclusive",
    "firewall.domain_tcp_only",
    "firewall.port_forward_protocols",
    "firewall.domain_required",
    "firewall.external_port_required",
    "gateway.install_listen_port_mismatch",
    "gateway.install_forward_range",
    "gateway.install_listen_port_in_forward_range",
    "gateway.install_snat_invalid",
    "gateway.install_monitoring_source_invalid",
    "push.endpoint_invalid",
    "push.endpoint_invalid_characters",
    "push.endpoint_requires_https",
    "push.endpoint_no_credentials",
    "push.endpoint_host_not_allowed",
    "push.endpoint_port_443",
    "push.endpoint_unknown_service",
    "push.endpoint_ambiguous",
    "resource.direct_spec_disk_size_deprecated",
    "resource.direct_spec_requires_field",
    "resource.batch_invalid_action",
    "resource_settings.invalidBootDeviceKey",
    "resource_settings.cdromMutuallyExclusive",
    "resource_settings.passwordNoWhitespace",
    "resource_settings.singlePublicKeyOnly",
    "resource_settings.invalidOpenSshPublicKey",
    "resource_settings.publicKeyNotEmpty",
    "resource_settings.invalidEmailAddress",
    "course_env.draft_too_large",
    "vm_request.expiry_must_be_future",
    "vm_request.expiry_too_far",
]


@pytest.mark.parametrize("lang", LANGUAGES)
@pytest.mark.parametrize("key", NEW_KEYS)
def test_new_validation_keys_exist_in_all_languages(lang: str, key: str) -> None:
    assert translate(key, lang) != key


def _assert_message(
    lang: str, key: str, trigger: Callable[[], object], **params: object
) -> None:
    set_request_context(RequestContext(language=lang))
    try:
        with pytest.raises(ValidationError) as excinfo:
            trigger()
        expected = translate(key, lang, **params)
        assert expected != key
        assert expected in str(excinfo.value)
    finally:
        set_request_context(RequestContext())


REASON = "Need a better spec for the course lab"


def _spec_create(**fields: object) -> SpecChangeRequestCreate:
    return SpecChangeRequestCreate(vmid=150, reason=REASON, **fields)


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_no_expiry_only_for_expiry(lang: str) -> None:
    _assert_message(
        lang,
        "spec_change.no_expiry_only_expiry",
        lambda: _spec_create(
            change_type="cpu", requested_cpu=2, requested_no_expiry=True
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_no_expiry_cannot_carry_expiry_date(lang: str) -> None:
    _assert_message(
        lang,
        "spec_change.no_expiry_with_expiry_date",
        lambda: _spec_create(
            change_type="expiry",
            requested_no_expiry=True,
            requested_expiry_date=date(2027, 1, 31),
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_expiry_cannot_carry_spec_fields(lang: str) -> None:
    _assert_message(
        lang,
        "spec_change.expiry_with_spec_fields",
        lambda: _spec_create(
            change_type="expiry",
            requested_expiry_date=date(2027, 1, 31),
            requested_cpu=2,
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_expiry_fields_only_for_expiry(lang: str) -> None:
    _assert_message(
        lang,
        "spec_change.expiry_fields_only_expiry",
        lambda: _spec_create(
            change_type="cpu", requested_cpu=2, requested_expiry_date=date(2027, 1, 31)
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_gpus_only_for_gpu(lang: str) -> None:
    _assert_message(
        lang,
        "spec_change.gpus_only_gpu",
        lambda: _spec_create(
            change_type="combined",
            requested_cpu=2,
            requested_gpus=[{"mapping_id": "rtx4090"}],
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_gpu_requires_list(lang: str) -> None:
    _assert_message(
        lang, "spec_change.gpu_list_required", lambda: _spec_create(change_type="gpu")
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_gpu_cannot_carry_other_fields(lang: str) -> None:
    _assert_message(
        lang,
        "spec_change.gpu_with_other_fields",
        lambda: _spec_create(change_type="gpu", requested_gpus=[], requested_cpu=2),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_spec_change_review_decision_only(lang: str) -> None:
    _assert_message(
        lang,
        "spec_change.decision_only",
        lambda: SpecChangeRequestReview(status="pending"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_firewall_domain_and_external_port_exclusive(lang: str) -> None:
    _assert_message(
        lang,
        "firewall.domain_and_external_port_exclusive",
        lambda: ConnectionCreate(
            source_vmid=1,
            target_vmid=2,
            ports=[
                {
                    "port": 80,
                    "protocol": "tcp",
                    "domain": "example.com",
                    "external_port": 8080,
                }
            ],
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_firewall_domain_requires_tcp(lang: str) -> None:
    _assert_message(
        lang,
        "firewall.domain_tcp_only",
        lambda: PublishedServiceCreate(
            port=80, protocol="udp", mode="domain", domain="example.com"
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_firewall_port_forward_requires_tcp_or_udp(lang: str) -> None:
    _assert_message(
        lang,
        "firewall.port_forward_protocols",
        lambda: PublishedServiceCreate(
            port=80, protocol="icmp", mode="port_forward", external_port=8080
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_firewall_domain_required(lang: str) -> None:
    _assert_message(
        lang,
        "firewall.domain_required",
        lambda: PublishedServiceCreate(port=80, mode="domain"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_firewall_external_port_required(lang: str) -> None:
    _assert_message(
        lang,
        "firewall.external_port_required",
        lambda: PublishedServiceCreate(port=80, mode="port_forward"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_gateway_listen_port_must_match_settings(lang: str) -> None:
    _assert_message(
        lang,
        "gateway.install_listen_port_mismatch",
        lambda: GatewayInstallOptions(listen_port=1),
        port=51821,
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_gateway_forward_range_order(lang: str) -> None:
    _assert_message(
        lang,
        "gateway.install_forward_range",
        lambda: GatewayInstallOptions(forward_port_start=40000, forward_port_end=30000),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_gateway_listen_port_outside_forward_range(
    lang: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "WIREGUARD_ENDPOINT_PORT", 51821)
    _assert_message(
        lang,
        "gateway.install_listen_port_in_forward_range",
        lambda: GatewayInstallOptions(
            listen_port=51821, forward_port_start=50000, forward_port_end=52000
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_gateway_snat_must_be_ipv4(lang: str) -> None:
    set_request_context(RequestContext(language=lang))
    try:
        with pytest.raises(ValidationError) as excinfo:
            GatewayInstallOptions(snat_address="999.1.1.1")
        assert translate("gateway.install_snat_invalid", lang).split(":")[0] in str(
            excinfo.value
        )
    finally:
        set_request_context(RequestContext())


@pytest.mark.parametrize("lang", LANGUAGES)
def test_gateway_monitoring_source_must_be_ip_or_cidr(lang: str) -> None:
    set_request_context(RequestContext(language=lang))
    try:
        with pytest.raises(ValidationError) as excinfo:
            GatewayInstallOptions(monitoring_allow_from=["not-an-ip"])
        assert translate("gateway.install_monitoring_source_invalid", lang).split(":")[
            0
        ] in str(excinfo.value)
    finally:
        set_request_context(RequestContext())


def _push(endpoint: str) -> PushSubscriptionCreate:
    return PushSubscriptionCreate(endpoint=endpoint, keys={"p256dh": "k", "auth": "a"})


@pytest.mark.parametrize(
    ("endpoint", "key"),
    [
        ("https://fcm.googleapis.com/x\\y", "push.endpoint_invalid_characters"),
        ("http://fcm.googleapis.com/x", "push.endpoint_requires_https"),
        ("https://user@fcm.googleapis.com/x", "push.endpoint_no_credentials"),
        ("https://localhost/x", "push.endpoint_host_not_allowed"),
        ("https://fcm.googleapis.com:8443/x", "push.endpoint_port_443"),
        ("https://evil.example.com/x", "push.endpoint_unknown_service"),
        ("https://a%zz.push.apple.com/x", "push.endpoint_ambiguous"),
        ("https://fcm.googleapis.com:99999/x", "push.endpoint_invalid"),
    ],
)
@pytest.mark.parametrize("lang", LANGUAGES)
def test_push_endpoint_messages_are_translated(
    lang: str, endpoint: str, key: str
) -> None:
    _assert_message(lang, key, lambda: _push(endpoint))


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_direct_spec_disk_size_deprecated(lang: str) -> None:
    _assert_message(
        lang,
        "resource.direct_spec_disk_size_deprecated",
        lambda: DirectSpecUpdateRequest(disk_size="+10G"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_direct_spec_requires_a_field(lang: str) -> None:
    _assert_message(
        lang, "resource.direct_spec_requires_field", lambda: DirectSpecUpdateRequest()
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_batch_invalid_action(lang: str) -> None:
    _assert_message(
        lang,
        "resource.batch_invalid_action",
        lambda: BatchActionRequest(vmids=[100], action="explode"),
        action="explode",
        valid="delete, reboot, reset, shutdown, start, stop",
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_boot_device_key(lang: str) -> None:
    _assert_message(
        lang,
        "resource_settings.invalidBootDeviceKey",
        lambda: BootOptionsUpdate(boot_order=["floppy0"]),
        device="floppy0",
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_nothing_to_update(lang: str) -> None:
    _assert_message(
        lang, "resource_settings.nothingToUpdate", lambda: BootOptionsUpdate()
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_cdrom_exclusive(lang: str) -> None:
    _assert_message(
        lang,
        "resource_settings.cdromMutuallyExclusive",
        lambda: BootOptionsUpdate(cdrom_iso="local:iso/a.iso", eject_cdrom=True),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_password_no_whitespace(lang: str) -> None:
    _assert_message(
        lang,
        "resource_settings.passwordNoWhitespace",
        lambda: PasswordResetRequest(password="Secret 123"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_single_public_key(lang: str) -> None:
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    _assert_message(
        lang,
        "resource_settings.singlePublicKeyOnly",
        lambda: AuthorizedKeyRequest(public_key=f"{key}\n{key}"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_invalid_ssh_key(lang: str) -> None:
    _assert_message(
        lang,
        "resource_settings.invalidOpenSshPublicKey",
        lambda: AuthorizedKeyRequest(public_key="not-a-key " + "A" * 30),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_public_key_not_empty(lang: str) -> None:
    _assert_message(
        lang,
        "resource_settings.publicKeyNotEmpty",
        lambda: AuthorizedKeyRemoveRequest(public_key="   "),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_resource_settings_invalid_email(lang: str) -> None:
    _assert_message(
        lang,
        "resource_settings.invalidEmailAddress",
        lambda: ResourceShareCreate(email="not-an-email"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_password_control_characters_are_translated(lang: str) -> None:
    _assert_message(
        lang,
        "validation.no_control_characters",
        lambda: PasswordResetRequest(password="Abcd1234\x00x"),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_template_field_cannot_be_null(lang: str) -> None:
    _assert_message(
        lang,
        "template.fieldCannotBeNull",
        lambda: VMTemplateUpdate.model_validate({"name": None}),
        field="name",
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_hostname_messages_are_translated(lang: str) -> None:
    _assert_message(
        lang, "clone.invalidHostname", lambda: TemplateCloneRequest(hostname="bad host")
    )
    _assert_message(
        lang,
        "clone.invalidHostname",
        lambda: LXCCreateRequest(
            hostname="bad host",
            ostemplate="local:vztmpl/x.tar",
            password="Secret123",
            environment_type="Custom",
        ),
    )
    _assert_message(
        lang,
        "clone.invalidHostname",
        lambda: VMCreateRequest(
            hostname="bad host",
            template_id=100,
            username="alice",
            password="Secret123",
            environment_type="Custom",
        ),
    )
    _assert_message(
        lang,
        "clone.invalidHostname",
        lambda: VMRequestCreate(
            reason="for the course lab", resource_type="qemu", hostname="bad host"
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_course_environment_draft_too_large(lang: str) -> None:
    _assert_message(
        lang,
        "course_env.draft_too_large",
        lambda: EnvironmentDraftIn(
            configuration={"blob": "x" * MAX_DRAFT_BYTES}, editor={}
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_vm_request_expiry_must_be_future(lang: str) -> None:
    today = datetime.now(timezone.utc).date()
    _assert_message(
        lang,
        "vm_request.expiry_must_be_future",
        lambda: VMRequestCreate(
            reason="for the course lab",
            resource_type="qemu",
            hostname="lab",
            expiry_date=today,
        ),
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_vm_request_expiry_too_far(lang: str) -> None:
    today = datetime.now(timezone.utc).date()
    _assert_message(
        lang,
        "vm_request.expiry_too_far",
        lambda: VMRequestCreate(
            reason="for the course lab",
            resource_type="qemu",
            hostname="lab",
            expiry_date=today + timedelta(days=MAX_EXPIRY_DAYS + 1),
        ),
        days=MAX_EXPIRY_DAYS,
    )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_already_translated_schemas_stay_translated(lang: str) -> None:
    # ip_management 與 ai_api 上一輪已走 t()，這裡固定它們的行為不要退回原文
    set_request_context(RequestContext(language=lang))
    try:
        with pytest.raises(ValidationError) as excinfo:
            SubnetConfigCreate(
                cidr="not-a-network",
                gateway="10.0.0.1",
                bridge_name="vmbr1",
                gateway_vm_ip="10.0.0.2",
            )
        assert translate("ip.invalid_cidr", lang).split(":")[0] in str(excinfo.value)
        with pytest.raises(ValidationError) as excinfo:
            AIAPIRequestCreate(purpose="purpose\x00text123")
        assert translate("validation.no_control_characters", lang) in str(excinfo.value)
    finally:
        set_request_context(RequestContext())
