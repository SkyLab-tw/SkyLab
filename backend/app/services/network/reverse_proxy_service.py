"""反向代理服務 — 透過 Gateway 主機上的 nginx 管理 domain → VM 映射。

設計原則：
- DB 為 source of truth
- 每次新增 / 刪除後，從 DB 完整重建 ``/etc/nginx/skylab/http.conf``、驗證並 reload
- 系統不簽發 HTTPS 憑證：所有 HTTPS 網域（含平台入口）共用管理員放在 Gateway 上
  的那張（``gateway_certificate_service``），還沒設定時先掛自簽憑證
- DNS 紀錄由 Cloudflare 管理（dns_provider 固定為 cloudflare）
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import (
    BadRequestError,
    GatewayTimeoutError,
    NotFoundError,
    ProxmoxError,
    UpstreamServiceError,
)
from app.schemas.cloudflare import CloudflareZonePublic
from app.schemas.reverse_proxy import (
    DomainAvailability,
    ReverseProxySetupContext,
    ReverseProxyZoneOption,
)
from app.services.network.cloudflare_service import (
    HOSTNAME_LABEL_PATTERN,
    is_valid_hostname,
)
from app.services.network.publish_target_policy import assert_publishable_vm_ip

if TYPE_CHECKING:
    from app.models.reverse_proxy_rule import ReverseProxyRule

logger = logging.getLogger(__name__)


# ─── 名稱與網域 ──────────────────────────────────────────────────────────────


def build_runtime_name(vmid: int, domain: str) -> str:
    """nginx http.conf 裡每個網域區塊的識別名（與執行期快照對得上）。"""
    from app.services.network import nginx_gateway_service as nginx

    return nginx.http_server_name(vmid, domain)


# 對外網址的 DNS 紀錄一律經 Cloudflare 代理（橘色雲），Cloudflare 免費憑證只涵蓋
# 主網域與下一層（*.zone）。網址開頭有兩段以上時紀錄建得出來，連線卻會在 Cloudflare
# 握手失敗、使用者看不到原因，所以網址開頭限一段。課程環境的前綴本來就是一段
# （schemas/course_environment.py 的 HOSTNAME_PREFIX_PATTERN）。
def is_multi_level_prefix(hostname_prefix: str) -> bool:
    return "." in hostname_prefix.strip().strip(".")


def build_full_domain(*, zone_name: str, hostname_prefix: str) -> str:
    clean_zone_name = zone_name.strip().lower().rstrip(".")
    if not is_valid_hostname(clean_zone_name):
        raise BadRequestError(t("reverseProxy.zoneNameInvalid"))

    clean_hostname_prefix = hostname_prefix.strip().lower().strip(".")
    if not clean_hostname_prefix:
        return clean_zone_name

    if is_multi_level_prefix(clean_hostname_prefix):
        raise BadRequestError(t("reverseProxy.subdomainMultiLevel"))
    if not HOSTNAME_LABEL_PATTERN.fullmatch(clean_hostname_prefix):
        raise BadRequestError(t("reverseProxy.subdomainInvalid"))

    full_domain = f"{clean_hostname_prefix}.{clean_zone_name}"
    if len(full_domain) > 255:
        raise BadRequestError(t("reverseProxy.domainNameTooLong"))
    return full_domain


def _active_zones(session: object) -> list[CloudflareZonePublic]:
    """Cloudflare 上狀態為 active 的 zone（逐頁讀完）；錯誤交給呼叫端處理。

    Cloudflare 的 ``per_page`` 上限是 50，只讀第一頁會漏掉排在後面的 zone。
    """
    from app.services.network import cloudflare_service

    zones: list[CloudflareZonePublic] = []
    page = 1
    total_pages = 1
    while page <= total_pages:
        result = cloudflare_service.list_zones(  # type: ignore[arg-type]
            session=session,
            page=page,
            per_page=50,
            status="active",
        )
        zones.extend(result.items)
        page_info = getattr(result, "page_info", None)
        total_pages = getattr(page_info, "total_pages", 1) or 1
        if not result.items:
            break
        page += 1
    return zones


def _get_gateway_ready_state(session: object) -> tuple[bool, str | None]:
    from app.repositories import gateway_config as gw_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        return False, t("reverseProxy.gatewayNotConfigured")
    return True, None


def _get_cloudflare_ready_state(
    session: object,
) -> tuple[bool, str | None, list[ReverseProxyZoneOption], str | None, str | None]:
    from app.services.network import cloudflare_service

    config = cloudflare_service.get_public_config(session)  # type: ignore[arg-type]
    if not config.is_configured:
        return False, t("reverseProxy.cloudflareApiTokenNotConfigured"), [], None, None
    if not config.has_default_dns_target:
        return False, t("reverseProxy.cloudflareDefaultDnsTargetNotConfigured"), [], None, None

    try:
        zones = _active_zones(session)
    except Exception as exc:
        return False, str(exc), [], config.default_dns_target_type, config.default_dns_target_value

    options = [ReverseProxyZoneOption(id=zone.id, name=zone.name) for zone in zones]
    if not options:
        return (
            False,
            t("reverseProxy.cloudflareNoActiveZone"),
            [],
            config.default_dns_target_type,
            config.default_dns_target_value,
        )
    return (
        True,
        None,
        options,
        config.default_dns_target_type,
        config.default_dns_target_value,
    )


def get_reverse_proxy_setup_context(session: object) -> ReverseProxySetupContext:
    gateway_ready, gateway_reason = _get_gateway_ready_state(session)
    (
        cloudflare_ready,
        cloudflare_reason,
        zones,
        default_dns_target_type,
        default_dns_target_value,
    ) = _get_cloudflare_ready_state(session)

    reasons = [reason for reason in [gateway_reason, cloudflare_reason] if reason]
    return ReverseProxySetupContext(
        enabled=gateway_ready and cloudflare_ready,
        gateway_ready=gateway_ready,
        cloudflare_ready=cloudflare_ready,
        reasons=reasons,
        zones=zones,
        default_dns_target_type=default_dns_target_type,
        default_dns_target_value=default_dns_target_value,
    )


def ensure_reverse_proxy_ready(session: object) -> None:
    context = get_reverse_proxy_setup_context(session)
    if not context.enabled:
        raise BadRequestError("；".join(context.reasons))


# ─── nginx 同步（核心）────────────────────────────────────────────────────────

# 同一呼叫堆疊裡是否已持有 nginx 設定鎖：_remove_rules 拿鎖之後呼叫
# _sync_nginx 時，內層不得再拿第二把鎖（獨立連線之間 pg_advisory_xact_lock
# 不可重入，會互相等待）
_nginx_config_lock_held: ContextVar[bool] = ContextVar(
    "reverse_proxy_nginx_config_lock_held", default=False
)


@contextmanager
def _nginx_config_write_lock(session: object):
    """序列化「讀規則清單 → 寫到 Gateway」，寫完就釋放鎖。

    鎖用獨立連線（自己的 Session）持有：``pg_advisory_xact_lock`` 到那個
    連線的 commit 才釋放，呼叫端的交易（例如班級建機後面還要逐台同步
    防火牆）不會因為同步完就被提前 commit，鎖也不會跟著呼叫端的長交易
    一直握著。非 PostgreSQL 或測試替身的 session 沒有獨立連線可開，
    沿用 ``lock_config_writes`` 在呼叫端 session 上取鎖（非 PostgreSQL
    時本來就是 no-op）。與 ``nat_service`` 的同名鎖共用同一把 advisory
    lock，stream.conf／http.conf 的寫入互相序列化。
    """
    if _nginx_config_lock_held.get():
        yield
        return
    token = _nginx_config_lock_held.set(True)
    lock_session: Session | None = None
    try:
        from app.services.network import nginx_gateway_service as nginx

        if isinstance(session, Session):
            bind = session.get_bind()
            if bind is not None and getattr(bind.dialect, "name", None) == "postgresql":
                lock_session = Session(bind=getattr(bind, "engine", bind))
                nginx.lock_config_writes(lock_session)
            else:
                nginx.lock_config_writes(session)
        else:
            nginx.lock_config_writes(session)
        yield
    finally:
        _nginx_config_lock_held.reset(token)
        if lock_session is not None:
            try:
                lock_session.commit()
            except Exception:
                logger.exception("[ReverseProxy] 釋放 nginx 設定鎖的獨立交易 commit 失敗")
                try:
                    lock_session.rollback()
                except Exception:
                    logger.exception("[ReverseProxy] 釋放 nginx 設定鎖的獨立交易 rollback 失敗")
            finally:
                lock_session.close()


def _sync_nginx(
    session: object, *, exclude_rule_ids: frozenset | set | None = None
) -> None:
    """從 DB 重建 nginx 的 http.conf、驗證並 reload。

    系統不簽發憑證：所有 HTTPS 站台共用管理員設定在 Gateway 上的那張
    （``gateway_certificate_service``），還沒設定就掛自簽憑證。

    ``exclude_rule_ids`` 用在撤下規則時：先把「排除待刪規則後的清單」同步
    到 Gateway，成功才刪 DB。反過來先刪 DB 再同步的話，同步失敗時重試會
    找不到規則、跳過同步，Gateway 會一直留著已撤下的網域區塊。
    """
    from app.infrastructure.ssh import create_key_client
    from app.repositories import gateway_config as gw_repo
    from app.repositories import reverse_proxy as rp_repo
    from app.repositories.gateway_config import (
        get_decrypted_private_key,
    )
    from app.services.network import gateway_certificate_service, platform_entry_service
    from app.services.network import nginx_gateway_service as nginx

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        raise ProxmoxError(t("reverseProxy.gatewayNotConfiguredSyncFailed"))

    private_key_pem = get_decrypted_private_key(config)  # type: ignore[arg-type]
    logger.info(f"[ReverseProxy] 準備同步 domain 規則到 {config.host}:{config.ssh_port}")

    try:
        client = create_key_client(
            config.host,
            config.ssh_port,
            config.ssh_user,
            private_key_pem,
        )
    except Exception as exc:
        # 連不上 Gateway（逾時、認證失敗、host key 不符）也要回 502，
        # 不能讓 paramiko／socket 的原始例外落到全域 handler 變 500
        raise ProxmoxError(t("reverseProxy.nginxSyncFailed", error=exc)) from exc
    try:
        # 先拿鎖再讀規則清單：避免拿舊清單蓋掉別人剛同步上去的網域；
        # 鎖在寫完就釋放（獨立連線），不跟著呼叫端的交易留到 commit
        with _nginx_config_write_lock(session):
            # config 是拿鎖前載入的，期間別人可能已換掉憑證路徑：refresh 後
            # 後面 load_paths 經 session.get 拿到的才是最新的一列
            refresh = getattr(session, "refresh", None)
            if callable(refresh):
                refresh(config)
            rules = rp_repo.list_rules(session)  # type: ignore[arg-type]
            if exclude_rule_ids:
                rules = [r for r in rules if r.id not in exclude_rule_ids]
            platform = platform_entry_service.load_entry(session)
            certificate = gateway_certificate_service.load_paths(session)
            nginx.write_validated_config(
                client,
                nginx.NGINX_HTTP_CONF_PATH,
                nginx.build_http_config(rules, certificate, platform=platform),
            )
            if certificate is None and (
                any(rule.enable_https for rule in rules)
                or (platform is not None and platform.enable_https)
            ):
                logger.warning("[ReverseProxy] 尚未設定 HTTPS 憑證，HTTPS 網域暫用自簽憑證")
            logger.info(f"[ReverseProxy] nginx 已同步 {len(rules)} 條 domain 規則並 reload")
    except (ProxmoxError, BadRequestError):
        raise
    except Exception as e:
        raise ProxmoxError(t("reverseProxy.nginxSyncFailed", error=e))
    finally:
        client.close()


# ─── 公開操作 ──────────────────────────────────────────────────────────────────


def _find_managed_dns_record(
    session: object, *, zone_id: str, domain: str, vmid: int
) -> tuple[object | None, bool]:
    """依網域與 vmid 反查本系統建立的受管 DNS 紀錄。

    建立回應逾時／斷線時結果不明，規則也可能在未存下 record id 的情況下
    被保留下來；兩種情況都需要用網域加註解
    ``SkyLab reverse proxy vmid=<vmid>`` 反查可能已建立成功的紀錄。

    回傳 ``(record, lookup_ok)``：查到同網域、同型別、註解為
    ``SkyLab reverse proxy vmid=<vmid>`` 的紀錄就回它；查不到回
    ``(None, True)``；反查本身失敗回 ``(None, False)`` 並記 ERROR。
    """
    from app.services.network import cloudflare_service

    expected_comment = f"SkyLab reverse proxy vmid={vmid}"
    try:
        records = cloudflare_service.list_dns_records(  # type: ignore[arg-type]
            session=session,
            zone_id=zone_id,
            page=1,
            per_page=100,
            exact_name=domain,
        ).items
    except Exception as exc:
        logger.error(
            "反查 %s（zone=%s, vmid=%s）的受管 DNS 紀錄失敗，"
            "可能留下孤兒紀錄，請人工檢查：%s",
            domain,
            zone_id,
            vmid,
            exc,
        )
        return None, False
    for record in records:
        if (
            getattr(record, "name", "").lower() == domain.lower()
            and getattr(record, "type", "").upper() in _CONFLICTING_RECORD_TYPES
            and getattr(record, "comment", None) == expected_comment
        ):
            return record, True
    return None, True


def apply_reverse_proxy_rule(
    session: object,
    vmid: int,
    vm_ip: str,
    zone_id: str,
    hostname_prefix: str,
    internal_port: int,
    enable_https: bool = True,
    allow_indexing: bool = False,
) -> "ReverseProxyRule":
    """建立反向代理規則：寫入 DB + 同步 nginx，回傳建好的規則（供呼叫端整批回滾）。"""
    from app.models import Resource
    from app.models.reverse_proxy_rule import ReverseProxyRule
    from app.repositories import reverse_proxy as rp_repo
    from app.services.network import cloudflare_service

    ensure_reverse_proxy_ready(session)
    # vm_ip 來自 guest agent 回報，VM 擁有者可偽造：必須確認它真的是
    # 平台配發的 VM 位址，而不是 Gateway / PVE 節點等內部主機
    assert_publishable_vm_ip(session, vm_ip, vmid=vmid)

    if getattr(session, "get", lambda *_: None)(Resource, vmid) is None:
        raise BadRequestError(t("reverseProxy.vmidNotInResourceList", vmid=vmid))

    zone = cloudflare_service.get_zone(session=session, zone_id=zone_id)  # type: ignore[arg-type]
    domain = build_full_domain(zone_name=zone.name, hostname_prefix=hostname_prefix)

    # 不管是本系統建的還是使用者在 Cloudflare 上自己建的，同名紀錄一律視為衝突
    assert_domain_available(session, domain, zone_id=zone_id)

    # 先寫 DB 再動 DNS：上面的檢查與建立之間有時間差，兩個人同時送同一個
    # 網域時只有 domain 的 UNIQUE 約束擋得住。反過來先建 DNS 的話，慢的那個
    # 會先把對方的紀錄覆蓋掉，才在寫 DB 時失敗。
    rule = ReverseProxyRule(
        vmid=vmid,
        vm_ip=vm_ip,
        domain=domain,
        zone_id=zone_id,
        cloudflare_record_id=None,
        internal_port=internal_port,
        enable_https=enable_https,
        allow_indexing=allow_indexing,
        dns_provider="cloudflare",
    )
    try:
        created = rp_repo.create_rule(session, rule)  # type: ignore[arg-type]
    except IntegrityError as exc:
        rollback = getattr(session, "rollback", None)
        if rollback is not None:
            rollback()
        raise BadRequestError(
            t("reverseProxy.domainAlreadyTaken", domain=domain)
        ) from exc

    try:
        record = cloudflare_service.upsert_reverse_proxy_dns_record(  # type: ignore[arg-type]
            session=session,
            zone_id=zone_id,
            domain=domain,
            vmid=vmid,
        )
    except (GatewayTimeoutError, UpstreamServiceError) as exc:
        # 回應逾時／斷線時 Cloudflare 端可能已經建好紀錄：不能當成
        # 「沒有建立」直接刪掉本地規則，否則留下的孤兒紀錄會讓這個
        # 網域之後每次都以「已被外部使用」被擋下。先反查同名受管
        # 紀錄，查到就沿用它的 id 繼續；確認沒有才收回本地規則。
        found, lookup_ok = _find_managed_dns_record(
            session, zone_id=zone_id, domain=domain, vmid=vmid
        )
        if found is not None:
            record = found
        elif lookup_ok:
            try:
                rp_repo.delete_rule(session, created)  # type: ignore[arg-type]
            except Exception:
                logger.exception(
                    "反向代理規則 %s 建立 DNS 逾時後的回滾刪除也失敗，DB 可能殘留無效規則",
                    created.id,
                )
            raise
        else:
            # 反查也失敗：保留剛建好的規則（帶著 domain／zone／vmid），
            # 讓後續清理還找得到這筆可能留下的孤兒紀錄，不假裝已回滾
            logger.error(
                "反向代理規則 %s（%s, zone=%s, vmid=%s）建立 DNS 逾時且反查失敗，"
                "保留本地規則供後續清理；原始錯誤：%s",
                created.id,
                domain,
                zone_id,
                vmid,
                exc,
            )
            raise
    except Exception:
        # DNS 建不起來就把剛剛佔位的規則收回，否則這個網域會被一條
        # 永遠不會生效的紀錄卡住
        try:
            rp_repo.delete_rule(session, created)  # type: ignore[arg-type]
        except Exception:
            logger.exception(
                "反向代理規則 %s 建立 DNS 失敗後的回滾刪除也失敗，DB 可能殘留無效規則",
                created.id,
            )
        raise

    created.cloudflare_record_id = record.id
    rp_repo.update_rule(session, created)  # type: ignore[arg-type]
    # 同步與失敗補償要整段在同一把鎖內：鎖一釋放，正在等鎖的請求就會
    # 讀到這條規則並寫進 Gateway，接著 DB 的規則被刪掉與 DNS 被清掉，
    # 就變成「DB 查不到、Gateway 仍在轉發」的孤兒網域。建立 DNS 的步驟
    # 在鎖外（上面），內層同步沿用外層的鎖（ContextVar 已處理）。
    with _nginx_config_write_lock(session):
        try:
            _sync_nginx(session)
        except Exception:
            # 同步失敗（Gateway 連不上、nginx -t 不過…）時收回規則與 DNS 紀錄：
            # 否則下一次任何人同步成功，這個網域就會在使用者以為失敗的情況下
            # 上線，重試也會被自己的殘留紀錄擋成「已發布」。
            # DNS 清理失敗不可掩蓋原本的同步錯誤，也不可擋住 DB 回滾：DB 規則
            # 刪掉之後殘留的 DNS 紀錄至少還能從 Cloudflare 頁面手動清。
            try:
                _cleanup_managed_dns_record(session, created)
            except Exception:
                logger.exception(
                    "反向代理規則 %s 同步失敗後的 DNS 清理也失敗，DNS 紀錄可能殘留",
                    created.id,
                )
            try:
                rp_repo.delete_rule(session, created)  # type: ignore[arg-type]
            except Exception:
                logger.exception(
                    "反向代理規則 %s 同步失敗後的回滾刪除也失敗，DB 可能殘留無效規則",
                    created.id,
                )
            raise
    return created


def resolve_zone_for_domain(session: object, domain: str) -> tuple[str, str]:
    """從完整網域反查 Cloudflare Zone，回傳 (zone_id, hostname_prefix)。

    取 zone name 為網域字尾中最長的那個（例如 a.b.example.com 同時符合
    example.com 與 b.example.com 兩個 zone 時，取 b.example.com）。
    """
    clean = domain.strip().lower().rstrip(".")
    if not is_valid_hostname(clean):
        raise BadRequestError(t("reverseProxy.domainInvalid", domain=domain))

    found = find_zone_for_domain(session, clean)
    if found is None:
        raise BadRequestError(
            t("reverseProxy.domainZoneNotFound", domain=clean)
        )
    return found


def find_zone_for_domain(session: object, domain: str) -> tuple[str, str] | None:
    """同 ``resolve_zone_for_domain``，但網域不在任何 active zone 內時回 ``None``。

    Cloudflare 查詢失敗照樣 raise：查不到和不在 zone 內是兩回事。
    """
    clean = domain.strip().lower().rstrip(".")
    best: tuple[str, str] | None = None
    for zone in _active_zones(session):
        zone_name = zone.name.strip().lower().rstrip(".")
        if clean == zone_name or clean.endswith(f".{zone_name}"):
            if best is None or len(zone_name) > len(best[1]):
                best = (zone.id, zone_name)
    if best is None:
        return None

    zone_id, zone_name = best
    prefix = "" if clean == zone_name else clean[: -(len(zone_name) + 1)]
    return zone_id, prefix


_CONFLICTING_RECORD_TYPES = frozenset({"A", "AAAA", "CNAME"})

# SkyLab 只會以預設 DNS 目標建立 A 或 CNAME 紀錄（cloudflare_service 的
# _DEFAULT_REVERSE_PROXY_TARGET_TYPES）；名稱比對退回路徑只認這兩種型別，
# 否則同名的 TXT／MX／AAAA 等外部紀錄也會被誤標成「本系統建立」。
_MANAGED_DNS_RECORD_TYPES = frozenset({"A", "CNAME"})


def check_domain_availability(
    session: object,
    domain: str,
    *,
    zone_id: str | None = None,
    exclude_rule_id: object = None,
) -> DomainAvailability:
    """判斷網域能不能拿來建對外網址：本系統紀錄與 Cloudflare 既有紀錄都要查。

    ``exclude_rule_id`` 用在更新既有規則：那條規則自己的網域與 DNS 紀錄不算衝突。
    ``zone_id`` 已知時略過 zone 反查。
    """
    import uuid as _uuid

    from app.repositories import reverse_proxy as rp_repo
    from app.services.network import cloudflare_service, platform_entry_service

    clean = (domain or "").strip().lower().rstrip(".")
    if not is_valid_hostname(clean):
        return DomainAvailability(
            domain=clean,
            available=False,
            reason="invalid",
            message=t("reverseProxy.domainInvalid", domain=domain),
        )

    exclude_uuid: _uuid.UUID | None = None
    if exclude_rule_id is not None:
        exclude_uuid = (
            exclude_rule_id
            if isinstance(exclude_rule_id, _uuid.UUID)
            else _uuid.UUID(str(exclude_rule_id))
        )

    if rp_repo.is_domain_taken(session, clean, exclude_rule_id=exclude_uuid):  # type: ignore[arg-type]
        return DomainAvailability(
            domain=clean,
            available=False,
            reason="system",
            message=t("reverseProxy.domainAlreadyTaken", domain=clean),
        )

    # 主系統自己的網域（平台入口）不能被 VM 拿去發布
    if platform_entry_service.is_platform_domain(session, clean):
        return DomainAvailability(
            domain=clean,
            available=False,
            reason="system",
            message=t("reverseProxy.domainReservedForPlatform", domain=clean),
        )

    if zone_id is None:
        # 用 find_zone_for_domain 分流：只有回 None 才算「不在任何 zone
        # 內」。Cloudflare 回 4xx（token 失效、限流…）也會丟
        # BadRequestError，經 resolve_zone_for_domain 會被誤報成 no_zone。
        try:
            found = find_zone_for_domain(session, clean)
        except Exception as exc:
            logger.warning("網域 %s 的 zone 反查失敗，無法驗證外部衝突: %s", clean, exc)
            return DomainAvailability(
                domain=clean,
                available=True,
                reason="unverified",
                message=t("reverseProxy.domainConflictUnverified", domain=clean),
            )
        if found is None:
            return DomainAvailability(
                domain=clean,
                available=False,
                reason="no_zone",
                message=t("reverseProxy.domainZoneNotFound", domain=clean),
            )
        zone_id, prefix = found
        # 帶 zone_id 的呼叫端是用 build_full_domain 組的網域，那裡已經擋過多段
        if is_multi_level_prefix(prefix):
            return DomainAvailability(
                domain=clean,
                available=False,
                reason="invalid",
                message=t("reverseProxy.subdomainMultiLevel"),
            )

    excluded_record_id: str | None = None
    if exclude_uuid is not None:
        own_rule = rp_repo.get_rule(session, exclude_uuid)  # type: ignore[arg-type]
        excluded_record_id = own_rule.cloudflare_record_id if own_rule else None

    try:
        records = cloudflare_service.list_dns_records(  # type: ignore[arg-type]
            session=session,
            zone_id=zone_id,
            page=1,
            per_page=100,
            exact_name=clean,
        ).items
    except Exception as exc:
        logger.warning("網域 %s 的 Cloudflare 紀錄查詢失敗，無法驗證外部衝突: %s", clean, exc)
        return DomainAvailability(
            domain=clean,
            available=True,
            reason="unverified",
            message=t("reverseProxy.domainConflictUnverified", domain=clean),
        )

    conflict = next(
        (
            record
            for record in records
            if record.name.lower() == clean
            and record.type.upper() in _CONFLICTING_RECORD_TYPES
            and record.id != excluded_record_id
        ),
        None,
    )
    if conflict is not None:
        return DomainAvailability(
            domain=clean,
            available=False,
            reason="external",
            message=t(
                "reverseProxy.domainInUseExternally",
                domain=clean,
                record_type=conflict.type,
            ),
        )
    return DomainAvailability(domain=clean, available=True)


def assert_domain_available(
    session: object,
    domain: str,
    *,
    zone_id: str | None = None,
    exclude_rule_id: object = None,
) -> None:
    """網域被占用（不論是誰建的）就 raise BadRequestError。

    查不到 Cloudflare（``reason == "unverified"``）在這裡一律當作不可用：
    表單即時提示放行沒關係，真的要建規則時放行卻可能覆蓋掉別人既有的
    DNS 紀錄。請管理員稍後再試，比悄悄蓋掉安全。
    """
    result = check_domain_availability(
        session, domain, zone_id=zone_id, exclude_rule_id=exclude_rule_id
    )
    if result.reason == "unverified":
        raise BadRequestError(
            t("reverseProxy.domainConflictCheckFailed", domain=result.domain or domain)
        )
    if not result.available:
        raise BadRequestError(
            result.message or t("reverseProxy.domainAlreadyTaken", domain=domain)
        )


def annotate_dns_records_with_system_rules(session: object, records: list) -> None:
    """把 Cloudflare DNS 紀錄標上「本系統建立」：對得上反向代理規則的 record id 或網域，
    或是平台入口建的那筆（沒有對應的 VM）。"""
    from app.repositories import reverse_proxy as rp_repo
    from app.services.network import platform_entry_service

    rules = rp_repo.list_rules(session)  # type: ignore[arg-type]
    by_record_id = {r.cloudflare_record_id: r for r in rules if r.cloudflare_record_id}
    # 名稱比對只給還沒存下 record id 的規則當退路：已有 id 的規則要靠 id
    # 對上，否則同名但屬於外部的紀錄（例如管理員手動加的 TXT 驗證紀錄）
    # 會被誤標成本系統建立。
    by_domain = {
        r.domain.lower(): r for r in rules if not r.cloudflare_record_id
    }
    platform_record_id = platform_entry_service.managed_dns_record_id(session)
    for record in records:
        if platform_record_id and record.id == platform_record_id:
            record.managed_by_system = True
            continue
        rule = by_record_id.get(record.id)
        if rule is None and getattr(record, "type", "").upper() in _MANAGED_DNS_RECORD_TYPES:
            rule = by_domain.get(record.name.lower())
        if rule is None:
            continue
        record.managed_by_system = True
        record.managed_vmid = rule.vmid


def apply_reverse_proxy_rule_for_domain(
    session: object,
    *,
    vmid: int,
    vm_ip: str,
    domain: str,
    internal_port: int,
    enable_https: bool = True,
    allow_indexing: bool = False,
) -> "ReverseProxyRule":
    """以完整網域建立反向代理規則（自動反查 Cloudflare Zone）。

    供防火牆拓撲（PortSpec.domain 為完整網域）等呼叫端使用。
    """
    zone_id, hostname_prefix = resolve_zone_for_domain(session, domain)
    return apply_reverse_proxy_rule(
        session,
        vmid=vmid,
        vm_ip=vm_ip,
        zone_id=zone_id,
        hostname_prefix=hostname_prefix,
        internal_port=internal_port,
        enable_https=enable_https,
        allow_indexing=allow_indexing,
    )


def set_rule_indexing(
    session: object, vmid: int, internal_port: int, allow_indexing: bool
) -> "ReverseProxyRule":
    """切換對外網址是否讓搜尋引擎收錄：只改旗標再重建 nginx，網址、DNS 與防火牆不動。

    同一個 vmid 與內部 port 可能掛了多個網域（資料表只對 domain 唯一），
    所以要把這個 port 的所有規則一起改：只取第一筆的話，取到的那筆若已是
    目標值就會直接回報成功，剩下網域的收錄狀態卻沒變。

    Gateway 同步失敗就把所有改過的旗標改回原值再 raise：不能讓 DB 顯示已改、Gateway 卻還是舊設定。
    """
    from app.repositories import reverse_proxy as rp_repo

    rules = [
        r
        for r in rp_repo.list_rules_by_vmid(session, vmid)  # type: ignore[arg-type]
        if r.internal_port == internal_port
    ]
    if not rules:
        raise NotFoundError(
            t("firewall.serviceNotFound", port=internal_port, protocol="tcp")
        )
    if all(r.allow_indexing == allow_indexing for r in rules):
        return rules[0]

    changed: list[tuple[object, bool]] = []
    # 改旗標、同步與失敗還原要整段在同一把鎖內：鎖一釋放，正在等鎖的
    # 請求就會讀到已改的旗標並寫進 Gateway，接著旗標被還原，就變成
    # 「DB 是舊值、Gateway 已是新值」。內層同步沿用外層的鎖。
    with _nginx_config_write_lock(session):
        try:
            for rule in rules:
                if rule.allow_indexing == allow_indexing:
                    continue
                changed.append((rule, rule.allow_indexing))
                rule.allow_indexing = allow_indexing
                rp_repo.update_rule(session, rule)  # type: ignore[arg-type]
            _sync_nginx(session)
        except Exception:
            for rule, previous in changed:
                if rule.allow_indexing != previous:
                    rule.allow_indexing = previous
                    rp_repo.update_rule(session, rule)  # type: ignore[arg-type]
            raise
    return rules[0]


def _cleanup_managed_dns_record(session: object, rule) -> None:
    """刪掉一條規則對應的 Cloudflare DNS 紀錄。

    刪除失敗要往外拋：zone／record id 只存在規則列裡，規則一刪就再也
    找不到這筆紀錄可以重試，殘留的紀錄又會讓同網域之後被判成外部占用。
    呼叫端要在刪 DB 之前呼叫，失敗時規則還在，之後可以重試。

    規則未存下 record id 時（建立回應逾時、反查失敗而保留規則的情況），
    先依網域與 vmid 反查本系統建立的受管紀錄：查到就刪那筆，確認沒有
    才直接回傳；反查失敗要往外拋，讓規則保留下來之後可以重試。註解不符
    的同名外部紀錄不可刪。
    """
    from app.services.network import cloudflare_service

    if not rule.zone_id:
        return

    record_id = rule.cloudflare_record_id
    if not record_id:
        found, lookup_ok = _find_managed_dns_record(
            session, zone_id=rule.zone_id, domain=rule.domain, vmid=rule.vmid
        )
        if not lookup_ok:
            raise UpstreamServiceError()
        if found is None:
            return
        record_id = found.id

    try:
        cloudflare_service.delete_reverse_proxy_dns_record(  # type: ignore[arg-type]
            session=session,
            zone_id=rule.zone_id,
            record_id=record_id,
        )
    except Exception as exc:
        logger.error(
            "清理 Cloudflare DNS record 失敗 (rule=%s, zone=%s, record=%s): %s",
            rule.id,
            rule.zone_id,
            record_id,
            exc,
        )
        raise


def _remove_rules(session: object, rules: list) -> None:
    """撤掉指定的幾條反向代理規則：先同步排除後的 nginx、成功才清 DNS、最後刪 DB。

    任何一步失敗都往外拋並保留 DB 規則：先同步 nginx 的話，同步失敗時
    DNS 與 DB 都還在，重試還是找得到規則；清 DNS 失敗時 nginx 已無該網域，
    但 DB 還在、之後可重試，還原路徑也會再同步一次把網域補回 Gateway。
    """
    from app.repositories import reverse_proxy as rp_repo

    if not rules:
        return
    # 鎖要涵蓋到 DB 刪除為止（delete_rule commit 之前，別人同步還看得到
    # 待刪規則），所以把整個同步＋清理＋刪除包在鎖內，內層 _sync_nginx
    # 沿用同一把鎖
    with _nginx_config_write_lock(session):
        _sync_nginx(session, exclude_rule_ids={r.id for r in rules})
        for rule in rules:
            _cleanup_managed_dns_record(session, rule)
        for rule in rules:
            rp_repo.delete_rule(session, rule)  # type: ignore[arg-type]


def remove_reverse_proxy_rules(session: object, rules: list) -> None:
    """撤掉指定的幾條反向代理規則。

    給「同一次建立多個 port、後面失敗」的整批回滾用：只撤這次建的。
    """
    _remove_rules(session, rules)


def remove_reverse_proxy_rules_for_vmid(session: object, vmid: int) -> None:
    """刪除指定 VM 的所有反向代理規則。"""
    from app.repositories import reverse_proxy as rp_repo

    _remove_rules(session, rp_repo.list_rules_by_vmid(session, vmid))  # type: ignore[arg-type]


def remove_reverse_proxy_rules_by_internal_port(
    session: object, vmid: int, internal_port: int
) -> None:
    """刪除指定 VM 特定內部 port 的反向代理規則。"""
    from app.repositories import reverse_proxy as rp_repo

    rules = [
        r
        for r in rp_repo.list_rules_by_vmid(session, vmid)  # type: ignore[arg-type]
        if r.internal_port == internal_port
    ]
    _remove_rules(session, rules)


def sync_to_gateway(session: object) -> None:
    """手動觸發 nginx 同步。"""
    _sync_nginx(session)
