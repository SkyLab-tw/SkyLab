"""Business logic for Cloudflare-backed domain management."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Callable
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
    CloudflareDnsReapplyResult,
    CloudflareDNSRecordCreate,
    CloudflareDNSRecordPublic,
    CloudflareDNSRecordsPublic,
    CloudflareDNSRecordUpdate,
    CloudflarePageInfoPublic,
    CloudflareZoneCreate,
    CloudflareZonePublic,
    CloudflareZonesPublic,
)

logger = logging.getLogger(__name__)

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
    previous_target = (
        (
            _normalize_record_type(existing.default_dns_target_type),
            _normalize_optional_text(existing.default_dns_target_value),
        )
        if existing is not None
        else (None, None)
    )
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
    result = _to_public_config(config)
    # 預設目標改了之後，既有受管紀錄不會自動跟著改：回報仍指向舊目標
    # 的筆數，讓畫面提示管理員重新套用。確認失敗只記錄 ERROR，設定
    # 本身已存好，不因此把存檔回報成失敗。
    if (default_dns_target_type, default_dns_target_value) != previous_target and (
        default_dns_target_type or default_dns_target_value
    ):
        try:
            result.stale_dns_record_count = count_outdated_managed_dns_records(session)
        except Exception:
            logger.exception("確認預設 DNS 目標變更後仍指向舊目標的紀錄失敗")
            result.stale_dns_record_count = None
    return result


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
    if token_status != "active":
        # 停用、過期或狀態缺漏的 Token 不算驗證成功，也不能更新上次驗證時間
        return CloudflareConnectionTestResult(
            success=False,
            message=t("cloudflare.tokenNotActive", status=token_status),
            token_status=token_status,
        )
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
    exact_name: str | None = None,
) -> CloudflareDNSRecordsPublic:
    # search 是管理頁的部分搜尋（name.contains）；exact_name 是完整名稱
    # 查詢（upsert、依名稱找紀錄、衝突檢查），送 name.exact。
    clean_zone_id = _require_identifier(zone_id, "zone_id")
    client, _ = _build_client_from_session(session)
    payload = client.list_dns_records(
        zone_id=clean_zone_id,
        page=page,
        per_page=per_page,
        search=_normalize_optional_text(search),
        record_type=_normalize_record_type(record_type),
        proxied=proxied,
        exact_name=_normalize_optional_text(exact_name),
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
    managed_record_id: str = "",
    on_restored: Callable[[dict[str, str]], None] | None = None,
) -> CloudflareDNSRecordPublic:
    """建立網域的反向代理 DNS 紀錄（指向預設 DNS 目標）；同名同型別的紀錄就地更新。

    ``managed_record_id`` 是 SkyLab 先前為這個網域建的那筆：預設 DNS 目標換了
    型別時，先刪掉自己的舊型別紀錄再建新的，否則 Cloudflare 不允許 CNAME
    與 A 同名並存。建新紀錄失敗時舊紀錄會原樣建回來，建回的舊 id → 新 id
    會經 ``on_restored`` 交回呼叫端更新追蹤。
    """
    return _upsert_default_target_record(
        session=session,
        zone_id=zone_id,
        domain=domain,
        proxied=True,
        comment=f"SkyLab reverse proxy vmid={vmid}",
        reject_other_types=False,
        managed_record_id=managed_record_id,
        on_restored=on_restored,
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
    建新紀錄失敗時舊紀錄會原樣建回來，但建回的是新 id：把受管紀錄的新 id
    寫回 DB，否則 DB 仍記著已刪除的舊 id，下次儲存會把自己建回來的紀錄
    誤當成別人的而擋下。
    """

    def _on_restored(restored: dict[str, str]) -> None:
        new_record_id = restored.get(managed_record_id)
        if not new_record_id:
            return
        from app.repositories import platform_entry as platform_repo

        platform_repo.set_platform_dns_record(
            session,
            zone_id=_require_identifier(zone_id, "zone_id"),
            record_id=new_record_id,
        )

    return _upsert_default_target_record(
        session=session,
        zone_id=zone_id,
        domain=domain,
        proxied=proxied,
        comment="SkyLab platform entry",
        reject_other_types=True,
        managed_record_id=managed_record_id,
        on_restored=_on_restored if managed_record_id else None,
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
        exact_name=clean_domain,
    ).items
    return next((record for record in records if record.id == record_id), None)


def get_default_dns_target(session: Session) -> tuple[str, str]:
    """反向代理與平台入口共用的 DNS 目標（型別、內容）；沒設定就 raise。"""
    config = config_repo.get_cloudflare_config(session)
    if config is None:
        raise BadRequestError(t("cloudflare.providerNotConfigured"))
    return _get_default_dns_target(config)


def _managed_dns_record_refs(session: Session) -> list[tuple[str, str, str]]:
    """所有 SkyLab 受管的 DNS 紀錄：(zone_id, domain, record_id)。"""
    from app.repositories import platform_entry as platform_repo
    from app.repositories import reverse_proxy as rp_repo

    refs: list[tuple[str, str, str]] = []
    for rule in rp_repo.list_rules(session):
        if rule.zone_id and rule.cloudflare_record_id and rule.domain:
            refs.append((rule.zone_id, rule.domain, rule.cloudflare_record_id))
    platform = platform_repo.get_platform_entry_config(session)
    if (
        platform is not None
        and platform.enabled
        and platform.domain
        and platform.dns_zone_id
        and platform.dns_record_id
    ):
        refs.append((platform.dns_zone_id, platform.domain, platform.dns_record_id))
    return refs


def count_outdated_managed_dns_records(session: Session) -> int:
    """受管紀錄裡仍不指向目前預設 DNS 目標的筆數（被刪掉也算）。"""
    config = config_repo.get_cloudflare_config(session)
    if config is None:
        return 0
    target_type, target_value = _get_default_dns_target(config)
    expected_value = target_value.strip().lower().rstrip(".")
    outdated = 0
    for zone_id, domain, record_id in _managed_dns_record_refs(session):
        record = find_dns_record(
            session=session, zone_id=zone_id, domain=domain, record_id=record_id
        )
        if (
            record is None
            or record.type.upper() != target_type
            or record.content.strip().lower().rstrip(".") != expected_value
        ):
            outdated += 1
    return outdated


def reapply_default_dns_target(session: Session) -> CloudflareDnsReapplyResult:
    """把所有受管紀錄重新指向目前的預設 DNS 目標，逐筆彙總成敗。

    單筆失敗只記 ERROR 並計入失敗筆數，不中斷其餘筆；Cloudflare
    沒設定預設目標時照樣 raise（呼叫端不該在這種狀態下套用）。
    """
    get_default_dns_target(session)
    from app.repositories import platform_entry as platform_repo
    from app.repositories import reverse_proxy as rp_repo

    updated_count = 0
    failed_count = 0
    total_count = 0
    for rule in rp_repo.list_rules(session):
        if not (rule.zone_id and rule.cloudflare_record_id and rule.domain):
            continue
        total_count += 1
        previous_record_id = rule.cloudflare_record_id

        def _on_restored(
            restored: dict[str, str], _rule: object = rule, _previous: str = previous_record_id
        ) -> None:
            # 建新紀錄失敗時舊紀錄已原樣建回來，但 id 會變：規則要跟著改成
            # 建回的那一筆，否則 DB 仍記著已刪除的舊 id。
            new_record_id = restored.get(_previous)
            if new_record_id and new_record_id != _rule.cloudflare_record_id:  # type: ignore[attr-defined]
                _rule.cloudflare_record_id = new_record_id  # type: ignore[attr-defined]
                rp_repo.update_rule(session, _rule)  # type: ignore[arg-type]

        try:
            record = upsert_reverse_proxy_dns_record(
                session=session,
                zone_id=rule.zone_id,
                domain=rule.domain,
                vmid=rule.vmid,
                managed_record_id=previous_record_id,
                on_restored=_on_restored,
            )
            # 目標換型別時 upsert 內部已先刪掉受管的舊型別紀錄，這裡不用
            # 再刪；同型別時 upsert 更新的是受管的那一筆，id 也不變。
            if record.id != rule.cloudflare_record_id:
                rule.cloudflare_record_id = record.id
                rp_repo.update_rule(session, rule)
        except Exception:
            failed_count += 1
            logger.exception(
                "重新套用反向代理 %s（vmid=%s）的 DNS 失敗", rule.domain, rule.vmid
            )
            continue
        updated_count += 1

    platform = platform_repo.get_platform_entry_config(session)
    if (
        platform is not None
        and platform.enabled
        and platform.domain
        and platform.dns_zone_id
        and platform.dns_record_id
    ):
        total_count += 1
        previous_record_id = platform.dns_record_id
        try:
            record = upsert_platform_dns_record(
                session=session,
                zone_id=platform.dns_zone_id,
                domain=platform.domain,
                proxied=platform.dns_proxied,
                managed_record_id=previous_record_id,
            )
            if record.id != previous_record_id:
                platform_repo.set_platform_dns_record(
                    session,
                    zone_id=platform.dns_zone_id,
                    record_id=record.id,
                )
        except Exception:
            failed_count += 1
            logger.exception("重新套用平台入口 %s 的 DNS 失敗", platform.domain)
        else:
            updated_count += 1

    return CloudflareDnsReapplyResult(
        total_count=total_count,
        updated_count=updated_count,
        failed_count=failed_count,
    )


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
    on_restored: Callable[[dict[str, str]], None] | None = None,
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

    # 兩種路徑都要看到同名的其他型別紀錄：只查目標型別時，換型別的舊紀錄
    # 會在建新紀錄時擋住（Cloudflare 不允許 CNAME 與 A 同名並存）
    existing_records = [
        record
        for record in list_dns_records(
            session=session,
            zone_id=clean_zone_id,
            page=1,
            per_page=200,
            exact_name=clean_domain,
            record_type=None,
            proxied=None,
        ).items
        if record.name.lower() == clean_domain
    ]
    same_type_records = [
        record for record in existing_records if record.type.upper() == target_type
    ]
    others = [
        record
        for record in existing_records
        if record.type.upper() in _ADDRESS_RECORD_TYPES and record.type.upper() != target_type
    ]
    deleted_stale: list[CloudflareDNSRecordPublic] = []
    if reject_other_types:
        if len(same_type_records) > 1:
            # 同名同型別有多筆（例如多筆 A 做輪詢）時只更新一筆，其餘仍指向舊位址；
            # 和型別衝突一樣請管理員先處理，不要悄悄只改一筆
            raise BadRequestError(
                t(
                    "cloudflare.dnsRecordDuplicate",
                    domain=clean_domain,
                    record_type=target_type,
                )
            )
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
        try:
            for stale in others:
                client.delete_dns_record(zone_id=clean_zone_id, record_id=stale.id)
                deleted_stale.append(stale)
        except Exception:
            _restore_and_notify(
                client,
                zone_id=clean_zone_id,
                deleted=deleted_stale,
                on_restored=on_restored,
            )
            raise
    elif managed_record_id:
        # 反向代理只刪受管的那一筆舊型別紀錄；別人的同名紀錄不動，建新
        # 紀錄被擋下時舊紀錄會原樣建回來
        stale_managed = [record for record in others if record.id == managed_record_id]
        try:
            for stale in stale_managed:
                client.delete_dns_record(zone_id=clean_zone_id, record_id=stale.id)
                deleted_stale.append(stale)
        except Exception:
            _restore_and_notify(
                client,
                zone_id=clean_zone_id,
                deleted=deleted_stale,
                on_restored=on_restored,
            )
            raise
    # 優先更新受管的那一筆：取第一筆可能改到別人的紀錄，留下受管紀錄指向舊位址
    matched_record = next(
        (
            record
            for record in same_type_records
            if managed_record_id and record.id == managed_record_id
        ),
        same_type_records[0] if same_type_records else None,
    )

    try:
        if matched_record is not None:
            record = client.update_dns_record(
                zone_id=clean_zone_id,
                record_id=matched_record.id,
                record=payload,
            )
        else:
            record = client.create_dns_record(zone_id=clean_zone_id, record=payload)
    except Exception:
        # 舊型別紀錄已經刪掉就不能讓網域處於沒有位址紀錄的空窗：
        # 把刪掉的舊紀錄原樣建回來，再把原錯誤拋給呼叫端
        _restore_and_notify(
            client,
            zone_id=clean_zone_id,
            deleted=deleted_stale,
            on_restored=on_restored,
        )
        raise
    return _to_dns_record_public(clean_zone_id, record)


def _restore_and_notify(
    client: CloudflareAPIClient,
    *,
    zone_id: str,
    deleted: list[CloudflareDNSRecordPublic],
    on_restored: Callable[[dict[str, str]], None] | None,
) -> None:
    if not deleted:
        return
    restored = _restore_deleted_dns_records(client, zone_id=zone_id, deleted=deleted)
    if restored and on_restored is not None:
        try:
            on_restored(restored)
        except Exception:
            # 建回後更新追蹤的紀錄識別失敗只記 ERROR，不掩蓋原本的錯誤
            logger.exception("DNS 紀錄建回後更新追蹤的紀錄識別失敗")


def _restore_deleted_dns_records(
    client: CloudflareAPIClient,
    *,
    zone_id: str,
    deleted: list[CloudflareDNSRecordPublic],
) -> dict[str, str]:
    """把剛刪掉的舊紀錄原樣建回來，回傳舊 id → 新 id；建不回來就記 ERROR。

    建回的紀錄在 Cloudflare 是新的 id，呼叫端追蹤的紀錄識別要跟著更新，
    否則 DB 仍記著已刪除的舊 id。建不回來時不把那一筆放進回傳值，也不掩蓋
    原本的錯誤。
    """
    restored: dict[str, str] = {}
    for stale in deleted:
        try:
            created = client.create_dns_record(
                zone_id=zone_id,
                record=_build_record_payload(
                    CloudflareDNSRecordCreate(
                        type=stale.type,
                        name=stale.name,
                        content=stale.content,
                        ttl=stale.ttl,
                        proxied=stale.proxied,
                        comment=stale.comment,
                    )
                ),
            )
        except Exception:
            logger.exception(
                "DNS 紀錄 %s（%s %s）刪除後建回失敗，網域可能沒有位址紀錄",
                stale.id,
                stale.type,
                stale.name,
            )
        else:
            new_record_id = created.get("id") if isinstance(created, dict) else None
            if isinstance(new_record_id, str) and new_record_id:
                restored[stale.id] = new_record_id
    return restored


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
    # CNAME 的內容要是主機名稱，不能是 IP 字面值（例如把類型選成 CNAME
    # 卻填 140.131.1.2）：存進去之後所有發布都會失敗
    try:
        ipaddress.ip_address(normalized_target_value)
    except ValueError:
        pass
    else:
        raise BadRequestError(t("cloudflare.defaultDnsTargetInvalidDomain"))
    if not is_valid_hostname(normalized_target_value) or normalized_target_value.rsplit(
        ".", 1
    )[-1].isdigit():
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
    "count_outdated_managed_dns_records",
    "reapply_default_dns_target",
    "is_valid_hostname",
]
