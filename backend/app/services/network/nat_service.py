"""NAT 端口轉發服務 — 透過 Gateway 主機上的 nginx stream 模組管理 TCP/UDP 轉發規則。

設計原則：
- DB 為 source of truth，儲存所有 external_port → vm_ip:internal_port 映射
- 每次新增 / 刪除後，從 DB 完整重建 ``/etc/nginx/skylab/stream.conf``、驗證並 reload
- 該檔案由 SkyLab 完整持有（nginx.conf 以 include 載入），不與手動設定混放
- Gateway 尚未設定時同步會失敗，呼叫端負責回滾 DB（見 apply_nat_rule）
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import BadRequestError, ProxmoxError
from app.schemas.firewall import PORT_FORWARD_PROTOCOLS
from app.services.network.publish_target_policy import assert_publishable_vm_ip

if TYPE_CHECKING:
    from app.models.nat_rule import NatRule

logger = logging.getLogger(__name__)

# PVE 保留 port（禁止被分配為外網入口）
RESERVED_PORTS: frozenset[int] = frozenset(
    [
        22,    # SSH
        80,    # HTTP
        443,   # HTTPS
        3128,  # Spice Proxy
        4007,  # PVE cluster
        4008,  # PVE cluster
        5900, 5901, 5902, 5903, 5904, 5905,  # VNC
        6789,  # Ceph MON
        6800, 6801, 6802, 6803,              # Ceph OSD
        8006,  # PVE Web UI
        8007,  # PVE SPICE proxy
        111,   # rpcbind
        53,    # DNS
        68,    # DHCP client
        51820,  # NetBird（Gateway 上可能已在監聽，見 website/guides/wireguard-desktop-architecture.md）
    ]
)

# Gateway 上 nginx stub_status 的 port（與 gateway/install.sh 的 NGINX_STATUS_PORT 一致）
GATEWAY_NGINX_STATUS_PORT = 9180


def _gateway_host_ports(session: object) -> frozenset[tuple[int, str]]:
    """Gateway 主機本身已佔用的 (port, protocol)。

    轉發規則會寫成 stream.conf 的 ``listen <port>``：若撞到 Gateway 自己的
    listener，``nginx -t`` 在測試模式會忽略 EADDRINUSE、``systemctl reload``
    也只是送訊號，結果 reload 靜默失敗、之後所有人的轉發／網域異動都不會生效。
    """
    from app.core.config import settings

    ports: set[tuple[int, str]] = {
        (settings.WIREGUARD_ENDPOINT_PORT, "udp"),
        (settings.GATEWAY_NODE_EXPORTER_PORT, "tcp"),
        (settings.GATEWAY_NGINX_EXPORTER_PORT, "tcp"),
        (GATEWAY_NGINX_STATUS_PORT, "tcp"),
    }
    if getattr(session, "get", None) is not None:
        from app.repositories import gateway_config as gw_repo

        config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
        ssh_port = getattr(config, "ssh_port", None)
        if isinstance(ssh_port, int) and ssh_port > 0:
            ports.add((ssh_port, "tcp"))
    return frozenset(ports)


# ─── 檢查 port 可用性 ──────────────────────────────────────────────────────────


def ensure_forward_protocol(protocol: str) -> None:
    """Port 轉發只支援 TCP／UDP，其他協定一律拒絕。

    nginx 的 stream 只有 TCP 與 UDP 兩種 listen。放行別的協定名稱（例如 sctp）
    的話，下面的衝突檢查是拿 (port, 協定) 比對，會認不出它其實占用 TCP port。
    """
    if protocol not in PORT_FORWARD_PROTOCOLS:
        raise BadRequestError(t("nat.protocolNotForwardable", protocol=protocol))


def _forward_port_pool(session: object) -> tuple[int, int] | None:
    """管理員設定的對外 port 配號池；沒設子網配置或 session 沒辦法查時回 ``None``。

    配號池是 Gateway 上 SkyLab 自行管理的範圍：使用者自選的對外 port 只要在
    池子之外，就可能撞到 Gateway 上其他服務（NetBird、DNS、DHCP…）或臨時連線
    占用的 port，寫進 stream.conf 後 nginx 綁不到卻 reload 靜默成功，全平台的
    異動都不生效，所以池子設了就只准用池子裡的 port。
    """
    if not callable(getattr(session, "get", None)):
        return None
    from app.services.network import ip_management_service

    config = ip_management_service.get_subnet_config(session)  # type: ignore[arg-type]
    if config is None:
        return None
    start = getattr(config, "forward_port_start", None)
    end = getattr(config, "forward_port_end", None)
    if not isinstance(start, int) or not isinstance(end, int):
        return None
    return start, end


def check_port_available(
    external_port: int, protocol: str, session: object, *, enforce_pool: bool = True
) -> None:
    """檢查外網 port 是否可用（協定、保留 port、Gateway 自用 port + DB 衝突檢查）。

    ``enforce_pool=False`` 只給沿用同一台機器原本的對外 port 與還原舊服務用：
    那些 port 是配號池限制加進來之前就建立的，編輯內部 port 或還原失敗時
    不該因為配號池才擋下。協定、保留 port、Gateway 自用 port 與已佔用
    的檢查照舊。
    """
    ensure_forward_protocol(protocol)
    if (
        external_port in RESERVED_PORTS
        or (external_port, protocol) in _gateway_host_ports(session)
    ):
        raise BadRequestError(t("nat.reservedPort", port=external_port))
    if enforce_pool:
        pool = _forward_port_pool(session)
        if pool is not None and not pool[0] <= external_port <= pool[1]:
            raise BadRequestError(
                t(
                    "nat.externalPortOutsidePool",
                    port=external_port,
                    start=pool[0],
                    end=pool[1],
                )
            )
    from app.repositories import nat_rule as nat_repo

    if nat_repo.is_external_port_taken(session, external_port, protocol):  # type: ignore[arg-type]
        raise BadRequestError(
            t("nat.externalPortTaken", port=external_port, protocol=protocol)
        )


def allocate_external_port(
    session: object, protocol: str, *, exclude: frozenset[int] = frozenset()
) -> int:
    """從管理員設定的配號池挑一個沒用過的對外 port。

    給「一份規格、逐位學生實體化」的課程發布用：模板上不能寫死對外 port，
    只能在開課時配。這裡只挑號、不寫入；真正的佔用由 apply_nat_rule 的
    唯一約束把關，兩個班同時開課撞號時呼叫端重挑一次即可。``exclude`` 是
    同一輪已經挑出去、還沒寫進 DB 的 port。
    """
    ensure_forward_protocol(protocol)
    from app.repositories import nat_rule as nat_repo
    from app.services.network import ip_management_service

    pool = ip_management_service.get_forward_port_range(
        ip_management_service.get_subnet_config(session)  # type: ignore[arg-type]
    )
    if pool is None:
        raise BadRequestError(t("nat.poolNotConfigured"))
    start, end = pool
    taken = nat_repo.taken_external_ports(session, protocol, start, end)  # type: ignore[arg-type]
    gateway_ports = {
        port for port, proto in _gateway_host_ports(session) if proto == protocol
    }
    for candidate in range(start, end + 1):
        if (
            candidate in RESERVED_PORTS
            or candidate in gateway_ports
            or candidate in taken
            or candidate in exclude
        ):
            continue
        return candidate
    raise BadRequestError(t("nat.poolExhausted", start=start, end=end))


def count_free_external_ports(session: object, protocol: str) -> int | None:
    """配號池裡還能配的對外 port 數；管理員沒設配號池時回 None。

    給開環境前的預檢用：與 ``allocate_external_port`` 排除同一批 port。
    """
    ensure_forward_protocol(protocol)
    from app.repositories import nat_rule as nat_repo
    from app.services.network import ip_management_service

    pool = ip_management_service.get_forward_port_range(
        ip_management_service.get_subnet_config(session)  # type: ignore[arg-type]
    )
    if pool is None:
        return None
    start, end = pool
    taken = nat_repo.taken_external_ports(session, protocol, start, end)  # type: ignore[arg-type]
    gateway_ports = {
        port for port, proto in _gateway_host_ports(session) if proto == protocol
    }
    return sum(
        1
        for candidate in range(start, end + 1)
        if candidate not in RESERVED_PORTS
        and candidate not in gateway_ports
        and candidate not in taken
    )


# ─── nginx 同步（核心） ───────────────────────────────────────────────────────


def _without_unsupported_rules(rules: list) -> list:
    """拿掉協定不是 tcp／udp 的舊規則，逐條記 ERROR。

    以前的版本收得下 sctp 這類協定，寫進 stream.conf 會變成 TCP listener。
    ``build_stream_config`` 遇到它們會拋錯，直接讓它拋的話，DB 裡留著一條就會讓
    全平台的轉發都不能新增、刪除，連這條自己都可能刪不掉；所以同步時不寫進
    Gateway，等擁有者或管理員刪除。
    """
    supported = []
    for rule in rules:
        if rule.protocol in PORT_FORWARD_PROTOCOLS:
            supported.append(rule)
            continue
        logger.error(
            "[NAT] 略過協定不支援的轉發規則（不會寫進 Gateway，請刪除）："
            "vmid=%s external_port=%s internal_port=%s protocol=%s",
            rule.vmid,
            rule.external_port,
            rule.internal_port,
            rule.protocol,
        )
    return supported


# 同一呼叫堆疊裡是否已持有 nginx 設定鎖：_sync_then_delete 拿鎖之後呼叫
# _sync_nginx_stream 時，內層不得再拿第二把鎖（獨立連線之間 pg_advisory_xact_lock
# 不可重入，會互相等待）
_nginx_config_lock_held: ContextVar[bool] = ContextVar(
    "nat_nginx_config_lock_held", default=False
)


@contextmanager
def _nginx_config_write_lock(session: object):
    """序列化「讀規則清單 → 寫到 Gateway」，寫完就釋放鎖。

    鎖用獨立連線（自己的 Session）持有：``pg_advisory_xact_lock`` 到那個
    連線的 commit 才釋放，呼叫端的交易（例如班級建機後面還要逐台同步防火牆）
    不會因為同步完就被提前 commit，鎖也不會跟著呼叫端的長交易一直握著。
    非 PostgreSQL 或測試替身的 session 沒有獨立連線可開，沿用
    ``lock_config_writes`` 在呼叫端 session 上取鎖（非 PostgreSQL 時本來就是 no-op）。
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
                logger.exception("[NAT] 釋放 nginx 設定鎖的獨立交易 commit 失敗")
                try:
                    lock_session.rollback()
                except Exception:
                    logger.exception("[NAT] 釋放 nginx 設定鎖的獨立交易 rollback 失敗")
            finally:
                lock_session.close()


def _sync_nginx_stream(session: object, rules: list | None = None) -> None:
    """從 DB 重建 nginx 的 stream.conf、驗證並 reload。
    Gateway 未設定時拋 ProxmoxError。

    ``rules`` 給刪除流程用：先拿「排除待刪規則後的清單」同步上去，
    同步成功才把 DB 的規則刪掉，避免 DB 刪了、Gateway 上還在轉發。
    """
    from app.infrastructure.ssh import create_key_client
    from app.repositories import gateway_config as gw_repo
    from app.repositories import nat_rule as nat_repo
    from app.repositories.gateway_config import (
        get_decrypted_private_key,
    )
    from app.services.network import nginx_gateway_service as nginx

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        raise ProxmoxError(t("nat.gatewayNotConfiguredSyncFailed"))

    # 先拿鎖再讀清單：避免較慢的同步拿舊清單蓋掉別人剛同步上去的規則；
    # 鎖在寫完就釋放（獨立連線），不跟著呼叫端的交易留到 commit
    with _nginx_config_write_lock(session):
        if rules is None:
            rules = nat_repo.list_rules(session)  # type: ignore[arg-type]
        rules = _without_unsupported_rules(rules)
        private_key_pem = get_decrypted_private_key(config)  # type: ignore[arg-type]

        client = create_key_client(
            config.host,
            config.ssh_port,
            config.ssh_user,
            private_key_pem,
        )
        try:
            nginx.write_validated_config(
                client, nginx.NGINX_STREAM_CONF_PATH, nginx.build_stream_config(rules)
            )
            logger.info(f"[NAT] nginx 已同步 {len(rules)} 條轉發規則並 reload")
        except ProxmoxError:
            raise
        except Exception as e:
            raise ProxmoxError(t("nat.nginxSyncFailed", error=e))
        finally:
            client.close()


# ─── 公開操作 ──────────────────────────────────────────────────────────────────


# nat_rule 上唯一的唯一約束：(ssh_host, external_port, protocol)
_EXTERNAL_PORT_UNIQUE_CONSTRAINT = "uq_nat_rule_host_external_port_protocol"


def _is_external_port_unique_violation(exc: IntegrityError) -> bool:
    """這次 IntegrityError 是不是對外 port 的唯一約束被撞到。

    其他違反（例如 vmid 外鍵）要往外拋原錯誤，不要誤報成「port 已被佔用」；
    檢查 driver 的約束名稱，取不到時退回看錯誤文字裡有沒有約束名稱。
    """
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    if getattr(diag, "constraint_name", None) == _EXTERNAL_PORT_UNIQUE_CONSTRAINT:
        return True
    text = f"{orig} {exc}" if orig is not None else str(exc)
    return _EXTERNAL_PORT_UNIQUE_CONSTRAINT in text


def apply_nat_rule(
    session: object,
    vmid: int,
    vm_ip: str,
    external_port: int,
    internal_port: int,
    protocol: str,
    *,
    enforce_pool: bool = True,
) -> "NatRule":
    """建立 NAT 規則：寫入 DB + 同步 nginx，回傳建好的規則（供呼叫端整批回滾）。"""
    from app.models.nat_rule import NatRule
    from app.repositories import nat_rule as nat_repo

    check_port_available(external_port, protocol, session, enforce_pool=enforce_pool)
    # vm_ip 來自 guest agent 回報，VM 擁有者可偽造：不可讓外網 port 轉到
    # Gateway / PVE 節點等內部主機
    assert_publishable_vm_ip(session, vm_ip, vmid=vmid)
    # nat_rule.vmid 有指向 resources.vmid 的外鍵：沒登記在平台的機器寫入會違反
    # 外鍵，先查 Resource 並回清楚的錯誤，不要等到寫入失敗才被誤報成 port 佔用
    from app.models import Resource

    if getattr(session, "get", lambda *_: None)(Resource, vmid) is None:
        raise BadRequestError(t("nat.vmidNotInResourceList", vmid=vmid))

    rule = NatRule(
        ssh_host="",  # 已改為 Gateway VM 架構，此欄位保留但不再使用
        vmid=vmid,
        vm_ip=vm_ip,
        external_port=external_port,
        internal_port=internal_port,
        protocol=protocol,
    )
    try:
        created = nat_repo.create_rule(session, rule)  # type: ignore[arg-type]
    except IntegrityError as exc:
        # 上面的檢查與寫入之間有時間差：兩個請求同時配到同一個對外 port 時只有
        # 唯一約束擋得住。轉成 BadRequestError 讓呼叫端（課程發布）換號重試，
        # 並先 rollback，否則同一個 session 之後的查詢都會 PendingRollbackError。
        # 不是唯一約束的違反（例如外鍵）往外拋原錯誤，不要誤報成 port 佔用。
        rollback = getattr(session, "rollback", None)
        if rollback is not None:
            rollback()
        if not _is_external_port_unique_violation(exc):
            raise
        raise BadRequestError(
            t("nat.externalPortTaken", port=external_port, protocol=protocol)
        ) from exc
    # 同步與失敗補償要整段在同一把鎖內：create_rule 已 commit，鎖一釋放
    # 正在等鎖的請求就會讀到這條規則並寫進 Gateway，接著 DB 的規則被
    # 刪掉，就變成「DB 查不到、Gateway 仍在轉發」的孤兒 port。內層同步
    # 沿用外層的鎖（ContextVar 已處理），成功時離開 with 就釋放。
    with _nginx_config_write_lock(session):
        try:
            _sync_nginx_stream(session)
        except Exception:
            # 同步失敗時補償刪除剛建立的規則：否則規則留在 DB（實際未生效）
            # 會永久佔住該外網 port，使用者重試會收到「Port 已被佔用」。
            try:
                nat_repo.delete_rule(session, created)  # type: ignore[arg-type]
            except Exception:
                logger.exception(
                    "[NAT] 規則 %s 同步失敗後的回滾刪除也失敗，DB 可能殘留無效規則",
                    created.id,
                )
            raise
    return created


def _sync_then_delete(session: object, doomed: list) -> None:
    """先把「排除這些規則後的清單」同步到 nginx，成功才刪 DB。

    反過來做（先刪 DB 再同步）的話，同步失敗就會留下「DB 查不到、Gateway 仍在
    轉發」的孤兒 port：既撤不掉，那個對外 port 也會被重新配給別人。
    """
    from app.repositories import nat_rule as nat_repo

    if not doomed:
        return
    # 「剩下的清單」也要在鎖內讀，否則會漏掉同時新增、已同步上去的規則；
    # 鎖要涵蓋到 DB 刪除為止（delete_rules commit 之前，別人同步還看得到待刪
    # 規則），所以把整個同步＋刪除包在鎖內，內層 _sync_nginx_stream 沿用同一把
    with _nginx_config_write_lock(session):
        doomed_ids = {r.id for r in doomed}
        remaining = [
            r
            for r in nat_repo.list_rules(session)  # type: ignore[arg-type]
            if r.id not in doomed_ids
        ]
        _sync_nginx_stream(session, remaining)
        nat_repo.delete_rules(session, doomed)  # type: ignore[arg-type]


def sync_to_gateway(session: object) -> None:
    """依 DB 把全部轉發規則重建到 Gateway 的 stream.conf。

    給管理員「重新同步」用：Gateway 重灌或剛從 haproxy 換成 nginx 時，
    stream.conf 是空的，平常只有規則異動才會重建，不手動同步就一直沒有轉發。
    """
    _sync_nginx_stream(session)


def remove_nat_rules(session: object, rules: list) -> None:
    """撤掉指定的幾條 NAT 規則（先同步 nginx，成功才刪 DB）。

    給「同一次建立多個 port、後面失敗」的整批回滾用：只撤這次建的，
    不能用 vmid／內部 port 去刪，否則會連帶刪掉這台機器原本就有的轉發。
    """
    _sync_then_delete(session, rules)


def remove_nat_rules_for_vmid(session: object, vmid: int) -> None:
    """刪除指定 VM 的所有 NAT 規則（VM 刪除時使用）。"""
    from app.repositories import nat_rule as nat_repo

    _sync_then_delete(
        session,
        nat_repo.list_rules_by_vmid(session, vmid),  # type: ignore[arg-type]
    )


def remove_nat_rules_by_internal_port(
    session: object, vmid: int, internal_port: int, protocol: str
) -> None:
    """刪除指定 VM 特定內部 port 的 NAT 規則（刪除連線 edge 時使用）。"""
    from app.repositories import nat_rule as nat_repo

    _sync_then_delete(
        session,
        nat_repo.list_rules_by_vmid_and_port(  # type: ignore[arg-type]
            session, vmid, internal_port, protocol
        ),
    )

