"""Business logic for Cloudflare-backed domain management."""

from __future__ import annotations

import ipaddress
import re
from datetime import datetime
from typing import Any, cast

from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError, UpstreamServiceError
from app.infrastructure.cloudflare import CloudflareAPIClient
from app.models.cloudflare_config import CloudflareConfig
from app.repositories import cloudflare_config as config_repo
from app.schemas.cloudflare import (
    CloudflareConfigPublic,
    CloudflareConfigUpdate,
    CloudflareConnectionTestResult,
    CloudflareDNSRecordCreate,
    CloudflareDNSRecordPublic,
    CloudflareDNSRecordsPublic,
    CloudflareDNSRecordUpdate,
    CloudflarePageInfoPublic,
    CloudflareZoneCreate,
    CloudflareZonePublic,
    CloudflareZonesPublic,
)

_DEFAULT_PAGE = 1
_DEFAULT_PER_PAGE = 50
_PROXIABLE_RECORD_TYPES = {"A", "AAAA", "CNAME", "HTTPS", "SVCB"}
_PRIORITY_RECORD_TYPES = {"MX", "SRV", "URI"}
_DEFAULT_REVERSE_PROXY_TARGET_TYPES = {"A", "CNAME"}
# 單一 DNS label；反向代理的網域檢查也共用這個規則與 is_valid_hostname
HOSTNAME_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)
# Cloudflare 的 zone id / record id 格式：32 位十六進位
_CLOUDFLARE_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


def _to_public_config(config: CloudflareConfig | None) -> CloudflareConfigPublic:
    if config is None:
        return CloudflareConfigPublic(
            account_id=None,
            is_configured=False,
            has_api_token=False,
            has_default_dns_target=False,
            default_dns_target_type=None,
            default_dns_target_value=None,
            updated_at=None,
            last_verified_at=None,
        )

    has_api_token = bool(config.encrypted_api_token)
    default_dns_target_type = _normalize_record_type(config.default_dns_target_type)
    default_dns_target_value = _normalize_optional_text(config.default_dns_target_value)
    return CloudflareConfigPublic(
        account_id=config.account_id or None,
        is_configured=has_api_token,
        has_api_token=has_api_token,
        has_default_dns_target=bool(default_dns_target_type and default_dns_target_value),
        default_dns_target_type=default_dns_target_type,
        default_dns_target_value=default_dns_target_value,
        updated_at=config.updated_at,
        last_verified_at=config.last_verified_at,
    )


def get_public_config(session: Session) -> CloudflareConfigPublic:
    return _to_public_config(config_repo.get_cloudflare_config(session))


def update_config(
    *,
    session: Session,
    data: CloudflareConfigUpdate,
) -> CloudflareConfigPublic:
    existing = config_repo.get_cloudflare_config(session)
    api_token = _resolve_api_token(existing=existing, submitted_api_token=data.api_token)
    default_dns_target_type, default_dns_target_value = _resolve_default_dns_target(
        existing=existing,
        data=data,
    )
    config = config_repo.upsert_cloudflare_config(
        session,
        account_id=_normalize_optional_text(data.account_id),
        api_token=api_token,
        default_dns_target_type=default_dns_target_type,
        default_dns_target_value=default_dns_target_value,
    )
    return _to_public_config(config)


def _verify_token(
    client: CloudflareAPIClient, config: CloudflareConfig
) -> dict[str, Any]:
    """先當使用者層級 token 驗證；失敗且有 account_id 時再當帳戶層級 token 驗證。

    帳戶層級 token 打 /user/tokens/verify 會回「1000: Invalid API Token」，但 zone／DNS
    操作都正常（2026-11-06 ntub 實測），所以兩種端點都要試過才算驗證失敗。
    """
    account_id = _normalize_optional_text(config.account_id)
    try:
        return client.verify_token()
    except BadRequestError as user_error:
        if not account_id:
            raise
        try:
            return client.verify_account_token(account_id)
        except BadRequestError as account_error:
            raise BadRequestError(
                t(
                    "cloudflare.tokenVerifyFailed",
                    user_error=str(user_error),
                    account_error=str(account_error),
                )
            ) from account_error


def test_connection(session: Session) -> CloudflareConnectionTestResult:
    client, config = _build_client_from_session(session)
    verification = _verify_token(client, config)
    token_status = str(verification.get("status") or "unknown")
    config_repo.mark_cloudflare_config_verified(session, config)
    return CloudflareConnectionTestResult(
        success=True,
        message=t("cloudflare.tokenVerified", status=token_status),
        token_status=token_status,
    )


def list_zones(
    *,
    session: Session,
    page: int = _DEFAULT_PAGE,
    per_page: int = _DEFAULT_PER_PAGE,
    search: str | None = None,
    status: str | None = None,
) -> CloudflareZonesPublic:
    client, _ = _build_client_from_session(session)
    payload = client.list_zones(
        page=page,
        per_page=per_page,
        search=_normalize_optional_text(search),
        status=_normalize_optional_text(status),
    )
    return CloudflareZonesPublic(
        items=[_to_zone_public(item) for item in _extract_result_list(payload)],
        page_info=_to_page_info(payload),
    )


def get_zone(*, session: Session, zone_id: str) -> CloudflareZonePublic:
    client, _ = _build_client_from_session(session)
    return _to_zone_public(client.get_zone(_require_identifier(zone_id, "zone_id")))


def create_zone(
    *,
    session: Session,
    data: CloudflareZoneCreate,
) -> CloudflareZonePublic:
    client, config = _build_client_from_session(session)
    account_id = _normalize_optional_text(data.account_id) or _normalize_optional_text(
        config.account_id
    )
    if not account_id:
        raise BadRequestError(t("cloudflare.zoneRequiresAccountId"))

    zone = client.create_zone(
        name=data.name.strip(),
        account_id=account_id,
        jump_start=data.jump_start,
    )
    return _to_zone_public(zone)


def list_dns_records(
    *,
    session: Session,
    zone_id: str,
    page: int = _DEFAULT_PAGE,
    per_page: int = _DEFAULT_PER_PAGE,
    search: str | None = None,
    record_type: str | None = None,
    proxied: bool | None = None,
) -> CloudflareDNSRecordsPublic:
    clean_zone_id = _require_identifier(zone_id, "zone_id")
    client, _ = _build_client_from_session(session)
    payload = client.list_dns_records(
        zone_id=clean_zone_id,
        page=page,
        per_page=per_page,
        search=_normalize_optional_text(search),
        record_type=_normalize_record_type(record_type),
        proxied=proxied,
    )
    return CloudflareDNSRecordsPublic(
        items=[_to_dns_record_public(clean_zone_id, item) for item in _extract_result_list(payload)],
        page_info=_to_page_info(payload),
    )


def create_dns_record(
    *,
    session: Session,
    zone_id: str,
    data: CloudflareDNSRecordCreate,
) -> CloudflareDNSRecordPublic:
    clean_zone_id = _require_identifier(zone_id, "zone_id")
    client, _ = _build_client_from_session(session)
    record = client.create_dns_record(
        zone_id=clean_zone_id,
        record=_build_record_payload(data),
    )
    return _to_dns_record_public(clean_zone_id, record)


def update_dns_record(
    *,
    session: Session,
    zone_id: str,
    record_id: str,
    data: CloudflareDNSRecordUpdate,
) -> CloudflareDNSRecordPublic:
    clean_zone_id = _require_identifier(zone_id, "zone_id")
    clean_record_id = _require_identifier(record_id, "record_id")
    client, _ = _build_client_from_session(session)
    record = client.update_dns_record(
        zone_id=clean_zone_id,
        record_id=clean_record_id,
        record=_build_record_payload(data, is_update=True),
    )
    return _to_dns_record_public(clean_zone_id, record)


def delete_dns_record(*, session: Session, zone_id: str, record_id: str) -> None:
    client, _ = _build_client_from_session(session)
    client.delete_dns_record(
        zone_id=_require_identifier(zone_id, "zone_id"),
        record_id=_require_identifier(record_id, "record_id"),
    )


def upsert_reverse_proxy_dns_record(
    *,
    session: Session,
    zone_id: str,
    domain: str,
    vmid: int,
) -> CloudflareDNSRecordPublic:
    """建立網域的反向代理 DNS 紀錄（指向預設 DNS 目標）；同名同型別的紀錄就地更新。"""
    return _upsert_default_target_record(
        session=session,
        zone_id=zone_id,
        domain=domain,
        proxied=True,
        comment=f"SkyLab reverse proxy vmid={vmid}",
        reject_other_types=False,
    )


def upsert_platform_dns_record(
    *,
    session: Session,
    zone_id: str,
    domain: str,
    proxied: bool,
    managed_record_id: str = "",
) -> CloudflareDNSRecordPublic:
    """把主系統（平台入口）的網域指到預設 DNS 目標（Gateway）；同名同型別的紀錄就地更新。

    ``proxied`` 由管理員在平台入口選：DNS only 時 Gateway 直接看到使用者 IP、
    上傳不受 Cloudflare 的大小限制、長連線不經 Cloudflare；經代理（橘色雲）時
    換得 Cloudflare 的防護與隱藏 Gateway IP，Gateway 改從 CF-Connecting-IP 還原
    使用者 IP（見 ``nginx_gateway_service.build_platform_servers``）。
    同名但型別不同的位址紀錄（例如舊入口的 AAAA 或 CNAME）會讓一部分使用者
    繼續連到舊位址，所以直接擋下，請管理員自己決定怎麼處理。
    例外是 ``managed_record_id``（SkyLab 先前建的那筆）：預設 DNS 目標換了型別
    （例如 A 改成 CNAME）時，先刪掉自己的舊紀錄再建新的。
    """
    return _upsert_default_target_record(
        session=session,
        zone_id=zone_id,
        domain=domain,
        proxied=proxied,
        comment="SkyLab platform entry",
        reject_other_types=True,
        managed_record_id=managed_record_id,
    )


def find_dns_record(
    *,
    session: Session,
    zone_id: str,
    domain: str,
    record_id: str,
) -> CloudflareDNSRecordPublic | None:
    """在網域的紀錄裡找指定 id 的那筆；被刪掉了就回 ``None``。"""
    clean_domain = _require_text(domain, "domain").lower()
    records = list_dns_records(
        session=session,
        zone_id=zone_id,
        page=1,
        per_page=100,
        search=clean_domain,
    ).items
    return next((record for record in records if record.id == record_id), None)


def get_default_dns_target(session: Session) -> tuple[str, str]:
    """反向代理與平台入口共用的 DNS 目標（型別、內容）；沒設定就 raise。"""
    config = config_repo.get_cloudflare_config(session)
    if config is None:
        raise BadRequestError(t("cloudflare.providerNotConfigured"))
    return _get_default_dns_target(config)


_ADDRESS_RECORD_TYPES = frozenset({"A", "AAAA", "CNAME"})


def _upsert_default_target_record(
    *,
    session: Session,
    zone_id: str,
    domain: str,
    proxied: bool,
    comment: str,
    reject_other_types: bool,
    managed_record_id: str = "",
) -> CloudflareDNSRecordPublic:
    clean_zone_id = _require_identifier(zone_id, "zone_id")
    clean_domain = _require_text(domain, "domain").lower()
    client, config = _build_client_from_session(session)
    target_type, target_value = _get_default_dns_target(config)
    record_payload = CloudflareDNSRecordCreate(
        type=target_type,
        name=clean_domain,
        content=target_value,
        ttl=1,
        proxied=proxied,
        comment=comment,
    )
    payload = _build_record_payload(record_payload)

    existing_records = [
        record
        for record in list_dns_records(
            session=session,
            zone_id=clean_zone_id,
            page=1,
            per_page=200,
            search=clean_domain,
            record_type=None if reject_other_types else target_type,
            proxied=None,
        ).items
        if record.name.lower() == clean_domain
    ]
    if reject_other_types:
        others = [
            record
            for record in existing_records
            if record.type.upper() in _ADDRESS_RECORD_TYPES and record.type.upper() != target_type
        ]
        other = next(
            (record for record in others if not managed_record_id or record.id != managed_record_id),
            None,
        )
        if other is not None:
            raise BadRequestError(
                t(
                    "cloudflare.dnsRecordTypeConflict",
                    domain=clean_domain,
                    record_type=other.type,
                    target_type=target_type,
                )
            )
        # 剩下的都是自己先前建的舊型別紀錄：Cloudflare 不允許 CNAME 與 A 同名並存
        for stale in others:
            client.delete_dns_record(zone_id=clean_zone_id, record_id=stale.id)
    matched_record = next(
        (record for record in existing_records if record.type == target_type),
        None,
    )

    if matched_record is not None:
        record = client.update_dns_record(
            zone_id=clean_zone_id,
            record_id=matched_record.id,
            record=payload,
        )
        return _to_dns_record_public(clean_zone_id, record)

    record = client.create_dns_record(zone_id=clean_zone_id, record=payload)
    return _to_dns_record_public(clean_zone_id, record)


def delete_reverse_proxy_dns_record(
    *,
    session: Session,
    zone_id: str,
    record_id: str,
) -> None:
    try:
        delete_dns_record(session=session, zone_id=zone_id, record_id=record_id)
    except NotFoundError:
        return


def _resolve_api_token(
    *,
    existing: CloudflareConfig | None,
    submitted_api_token: str | None,
) -> str:
    token = _normalize_optional_text(submitted_api_token)
    if token:
        return token
    if existing is not None and existing.encrypted_api_token:
        return config_repo.get_decrypted_api_token(existing)
    raise BadRequestError(t("cloudflare.initialSetupRequiresApiToken"))


def _resolve_default_dns_target(
    *,
    existing: CloudflareConfig | None,
    data: CloudflareConfigUpdate,
) -> tuple[str | None, str | None]:
    fields_set = set(getattr(data, "model_fields_set", set()))
    target_fields_provided = bool(
        {"default_dns_target_type", "default_dns_target_value"} & fields_set
    )
    if not target_fields_provided:
        if existing is None:
            return None, None
        return (
            _normalize_record_type(existing.default_dns_target_type),
            _normalize_optional_text(existing.default_dns_target_value),
        )

    target_type = _normalize_record_type(data.default_dns_target_type)
    target_value = _normalize_optional_text(data.default_dns_target_value)
    if not target_type and not target_value:
        return None, None
    if not target_type or not target_value:
        raise BadRequestError(t("cloudflare.defaultDnsTargetRequiresTypeAndContent"))

    if target_type not in _DEFAULT_REVERSE_PROXY_TARGET_TYPES:
        raise BadRequestError(t("cloudflare.defaultDnsTargetTypeUnsupported"))

    if target_type == "A":
        try:
            return target_type, str(ipaddress.IPv4Address(target_value))
        except ipaddress.AddressValueError as exc:
            raise BadRequestError(t("cloudflare.defaultDnsTargetInvalidIpv4")) from exc

    normalized_target_value = target_value.rstrip(".").lower()
    if not is_valid_hostname(normalized_target_value):
        raise BadRequestError(t("cloudflare.defaultDnsTargetInvalidDomain"))
    return target_type, normalized_target_value


def _build_client_from_session(session: Session) -> tuple[CloudflareAPIClient, CloudflareConfig]:
    config = config_repo.get_cloudflare_config(session)
    if config is None or not config.encrypted_api_token:
        raise BadRequestError(t("cloudflare.providerNotConfigured"))
    return CloudflareAPIClient(api_token=config_repo.get_decrypted_api_token(config)), config


def _get_default_dns_target(config: CloudflareConfig) -> tuple[str, str]:
    target_type = _normalize_record_type(config.default_dns_target_type)
    target_value = _normalize_optional_text(config.default_dns_target_value)
    if not target_type or not target_value:
        raise BadRequestError(t("cloudflare.defaultDnsTargetNotConfigured"))
    return target_type, target_value


def _extract_result_list(payload: dict[str, Any]) -> list[dict[str, Any]]:
    result = payload.get("result")
    if not isinstance(result, list):
        raise UpstreamServiceError(t("cloudflare.apiListFormatInvalid"))
    return [cast(dict[str, Any], item) for item in result if isinstance(item, dict)]


def _to_page_info(payload: dict[str, Any]) -> CloudflarePageInfoPublic:
    result = payload.get("result")
    result_info = payload.get("result_info")
    if isinstance(result_info, dict):
        return CloudflarePageInfoPublic(
            page=int(result_info.get("page") or _DEFAULT_PAGE),
            per_page=int(result_info.get("per_page") or _DEFAULT_PER_PAGE),
            count=int(result_info.get("count") or (len(result) if isinstance(result, list) else 0)),
            total_count=int(result_info.get("total_count") or 0),
            total_pages=int(result_info.get("total_pages") or 1),
        )

    result_count = len(result) if isinstance(result, list) else 0
    return CloudflarePageInfoPublic(
        page=_DEFAULT_PAGE,
        per_page=result_count or _DEFAULT_PER_PAGE,
        count=result_count,
        total_count=result_count,
        total_pages=1,
    )


def _to_zone_public(item: dict[str, Any]) -> CloudflareZonePublic:
    return CloudflareZonePublic(
        id=str(item.get("id") or ""),
        name=str(item.get("name") or ""),
        status=str(item.get("status") or "unknown"),
        paused=bool(item.get("paused") or False),
        type=_string_or_none(item.get("type")),
        development_mode=_int_or_none(item.get("development_mode")),
        name_servers=_string_list(item.get("name_servers")),
        original_name_servers=_string_list(item.get("original_name_servers")),
        created_on=_datetime_or_none(item.get("created_on")),
        modified_on=_datetime_or_none(item.get("modified_on")),
        activated_on=_datetime_or_none(item.get("activated_on")),
    )


def _to_dns_record_public(
    zone_id: str,
    item: dict[str, Any],
) -> CloudflareDNSRecordPublic:
    return CloudflareDNSRecordPublic(
        id=str(item.get("id") or ""),
        zone_id=_string_or_none(item.get("zone_id")) or zone_id,
        type=str(item.get("type") or ""),
        name=str(item.get("name") or ""),
        content=str(item.get("content") or ""),
        ttl=int(item.get("ttl") or 1),
        proxied=_bool_or_none(item.get("proxied")),
        proxiable=_bool_or_none(item.get("proxiable")),
        comment=_string_or_none(item.get("comment")),
        priority=_int_or_none(item.get("priority")),
        tags=_string_list(item.get("tags")),
        created_on=_datetime_or_none(item.get("created_on")),
        modified_on=_datetime_or_none(item.get("modified_on")),
    )


def _build_record_payload(
    data: CloudflareDNSRecordCreate | CloudflareDNSRecordUpdate,
    *,
    is_update: bool = False,
) -> dict[str, object]:
    record_type = _normalize_record_type(data.type)
    if not record_type:
        raise BadRequestError(t("cloudflare.dnsRecordTypeRequired"))

    name = data.name.strip()
    content = data.content.strip()
    if not name:
        raise BadRequestError(t("cloudflare.dnsRecordNameRequired"))
    if not content:
        raise BadRequestError(t("cloudflare.dnsRecordContentRequired"))

    payload: dict[str, object] = {
        "type": record_type,
        "name": name,
        "content": content,
        "ttl": data.ttl,
    }

    comment = _normalize_optional_text(data.comment)
    if comment:
        payload["comment"] = comment
    elif is_update and "comment" in data.model_fields_set:
        # PATCH 省略欄位＝保留舊值；明確送空字串才會清掉 Cloudflare 上的註解
        payload["comment"] = ""

    if record_type in _PROXIABLE_RECORD_TYPES and data.proxied is not None:
        payload["proxied"] = data.proxied

    if record_type in _PRIORITY_RECORD_TYPES and data.priority is not None:
        payload["priority"] = data.priority

    return payload


def _normalize_record_type(record_type: str | None) -> str | None:
    value = _normalize_optional_text(record_type)
    return value.upper() if value else None


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def is_valid_hostname(value: str) -> bool:
    """完整網域名稱：至少兩段、總長 ≤ 255、每段都符合 DNS label 規則。"""
    if not value or len(value) > 255 or "." not in value:
        return False
    labels = value.split(".")
    return all(HOSTNAME_LABEL_PATTERN.fullmatch(label) for label in labels)


def _require_identifier(value: str, field_name: str) -> str:
    """Cloudflare 的 zone / record id：32 位十六進位，一律正規化成小寫。

    這些值會直接拼進 Cloudflare API 的路徑，以前只檢查非空字串，
    前端亂傳（或帶上 ``../``）就會打到非預期的端點；先擋格式再送出。
    """
    identifier = value.strip().lower()
    if not identifier:
        raise BadRequestError(t("cloudflare.identifierRequired", field=field_name))
    if not _CLOUDFLARE_ID_PATTERN.fullmatch(identifier):
        raise BadRequestError(
            t("cloudflare.identifierInvalidFormat", field=field_name)
        )
    return identifier


def _require_text(value: str, field_name: str) -> str:
    """非空白字串（網域這類不是 id 的參數用）。"""
    text_value = value.strip()
    if not text_value:
        raise BadRequestError(t("cloudflare.identifierRequired", field=field_name))
    return text_value


def _string_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _int_or_none(value: object) -> int | None:
    return int(value) if isinstance(value, int | float) else None


def _bool_or_none(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _datetime_or_none(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None

    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


__all__ = [
    "get_public_config",
    "update_config",
    "test_connection",
    "list_zones",
    "get_zone",
    "create_zone",
    "list_dns_records",
    "create_dns_record",
    "update_dns_record",
    "delete_dns_record",
    "upsert_reverse_proxy_dns_record",
    "delete_reverse_proxy_dns_record",
    "is_valid_hostname",
]
