"""對外發布（反向代理 / NAT port 轉發）目標 IP 的白名單檢查。

VM 的 IP 是由 guest agent（VM 內部）回報的，VM 擁有者可以任意偽造。
若不檢查，使用者只要讓 VM 回報 Gateway VM、PVE 節點、資料庫主機等內部
位址，就能把公開網域或外網 port 指向那些主機，把內部服務暴露到外網。

規則：
1. 一律拒絕 loopback / link-local / multicast / unspecified / reserved。
2. 拒絕 SubnetConfig 的 gateway、gateway_vm_ip、platform_ip，
   以及所有 PVE 連線的 host / gateway_ip 和所有 PVE 節點的 host
   （主機名稱會先解析成 IPv4 再比對）。
3. 若已設定 SubnetConfig.cidr（平台配發 VM IP 的網段），目標必須落在其中。
4. 給了 vmid 時：有配發紀錄就必須是配給它的那個 IP；沒有配發紀錄就不可是
   配給別台 VMID 或被預留（班級、快速練習、系統）的 IP。

任一設定查詢失敗都不放行：記 ERROR 後往外拋，不用縮小後的名單繼續檢查。

extra_blocked_subnets 是 VM 出站防火牆規則，不是發布目標黑名單；
管理員可封鎖整個 VM 網段以限制橫向連線，同時允許從 Gateway 發布網站。
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from collections.abc import Iterable

from app.core.i18n import t
from app.exceptions import BadRequestError

logger = logging.getLogger(__name__)


def _parse_ipv4(value: str | None) -> ipaddress.IPv4Address | None:
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    return addr if isinstance(addr, ipaddress.IPv4Address) else None


def _parse_networks(values: Iterable[str]) -> list[ipaddress.IPv4Network]:
    networks: list[ipaddress.IPv4Network] = []
    for raw in values:
        if not raw:
            continue
        try:
            network = ipaddress.ip_network(raw.strip(), strict=False)
        except ValueError:
            logger.debug("忽略無法解析的網段設定: %r", raw)
            continue
        if isinstance(network, ipaddress.IPv4Network):
            networks.append(network)
    return networks


def _resolve_hostname(hostname: str) -> str:
    """把主機名稱解析成 IPv4 字串；解析不到就拋例外，交給呼叫端擋下發布。"""
    return socket.gethostbyname(hostname)


def _blocked_ip_for_host(value: str, *, allow_unresolvable: bool = False) -> str | None:
    """基礎設施的 host 轉成可比對的 IP：IPv4 原樣，主機名稱先解析。

    解析失敗時記 ERROR 並拒絕發布：放行就等於把這台主機排除在黑名單外，
    擁有者只要把 VM 內的 IP 改成它的位址就能把 PVE 管理介面公開出去。

    目標已是平台配發給這台 VMID 的 IP 時（``allow_unresolvable``）例外：
    目標已由配發紀錄證明是自己的位址，這個主機名稱解析不到不代表目標
    可能是基礎設施，所以只記 ERROR 並略過這一台，不擋下發布。
    """
    stripped = value.strip()
    try:
        parsed = ipaddress.ip_address(stripped)
    except ValueError:
        parsed = None
    if parsed is not None:
        return str(parsed)
    try:
        resolved = _resolve_hostname(stripped)
    except Exception:
        if allow_unresolvable:
            logger.exception(
                "無法解析基礎設施主機名稱 %s，目標已是平台配發的 IP，略過此主機的封鎖檢查",
                stripped,
            )
            return None
        logger.exception("無法解析基礎設施主機名稱 %s，拒絕發布", stripped)
        raise BadRequestError(
            t("publish.targetIpInfrastructureUnresolvable", host=stripped)
        ) from None
    if _parse_ipv4(resolved) is None:
        if allow_unresolvable:
            logger.error(
                "基礎設施主機名稱 %s 解析成非 IPv4 的 %r，目標已是平台配發的 IP，"
                "略過此主機的封鎖檢查",
                stripped,
                resolved,
            )
            return None
        logger.error("基礎設施主機名稱 %s 解析成非 IPv4 的 %r，拒絕發布", stripped, resolved)
        raise BadRequestError(
            t("publish.targetIpInfrastructureUnresolvable", host=stripped)
        )
    return resolved


def validate_publish_target_ip(
    ip: str,
    *,
    allowed_cidrs: Iterable[str] = (),
    blocked_ips: Iterable[str] = (),
) -> ipaddress.IPv4Address:
    """純函式：目標 IP 不可對外發布時 raise BadRequestError，否則回傳位址。"""
    addr = _parse_ipv4(ip)
    if addr is None:
        raise BadRequestError(t("publish.targetIpInvalid", ip=repr(ip)))

    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
        or addr == ipaddress.IPv4Address("255.255.255.255")
    ):
        raise BadRequestError(t("publish.targetIpNotPublishable", ip=str(addr)))

    for blocked in blocked_ips:
        blocked_addr = _parse_ipv4(blocked)
        if blocked_addr is not None and addr == blocked_addr:
            raise BadRequestError(
                t("publish.targetIpInfrastructure", ip=str(addr))
            )

    allowed_networks = _parse_networks(allowed_cidrs)
    if allowed_networks and not any(addr in n for n in allowed_networks):
        raise BadRequestError(
            t("publish.targetIpOutsideVmSubnet", ip=str(addr))
        )
    return addr


def _assert_not_held_by_others(session: object, vm_ip: str, *, vmid: int) -> None:
    """沒有配發紀錄的機器（例如手動建的）：目標 IP 不可是平台配給別台或預留的位址。

    只驗「在網段內」的話，這種機器的擁有者可以在 VM 裡把 IP 改成同學的位址，
    把 NAT／網域／VM 間連線指到同學的機器。查詢失敗直接往外拋（不放行）。
    """
    target_addr = _parse_ipv4(vm_ip)
    if target_addr is None:
        return  # 格式錯誤交給 validate_publish_target_ip 回報
    from app.services.network import ip_management_service

    holder = ip_management_service.get_allocation_by_ip(session, str(target_addr))  # type: ignore[arg-type]
    if holder is None:
        return
    if holder.vmid is not None:
        if holder.vmid == vmid:
            return
        raise BadRequestError(
            t(
                "publish.targetIpAllocatedToOtherVm",
                ip=str(target_addr),
                vmid=vmid,
                holder=holder.vmid,
            )
        )
    raise BadRequestError(t("publish.targetIpReserved", ip=str(target_addr)))


def assert_publishable_vm_ip(
    session: object, vm_ip: str, *, vmid: int | None = None
) -> None:
    """依 SubnetConfig 與 PVE 連線／節點設定組出白/黑名單後檢查 ``vm_ip``。

    任何設定查詢失敗都記 ERROR 後往外拋，不用縮小後的名單繼續檢查：
    網段白名單或基礎設施黑名單變空等於放寬檢查。

    給了 ``vmid`` 時另外比對 IP 管理的配發紀錄：``vm_ip`` 是 guest agent 回報、
    VM 擁有者可以在 VM 裡改成同學的位址；平台自己配發給這台機器的 IP 才是
    權威資料，不相符就拒絕發布（只驗「在網段內」擋不住指到別台機器）。
    這台機器沒有配發紀錄時，改成拒絕已配給別台或被預留的位址。

    目標等於這台 VMID 的配發 IP 時，基礎設施主機名稱解析不到只記 ERROR、
    不擋發布：節點名稱存成 host 而後端容器解析不到的情況很常見，目標
    已由配發紀錄證明是自己的位址。沒有配發紀錄的機器維持解析失敗就拒絕。
    """
    allowed_cidrs: list[str] = []
    blocked_ips: list[str] = []
    target_is_own_allocation = False

    if vmid is not None:
        try:
            from app.repositories.resource import (
                get_allocated_ip_address,
            )

            allocated = get_allocated_ip_address(session=session, vmid=vmid)  # type: ignore[arg-type]
        except Exception:
            logger.exception("讀取 VMID=%s 的 IP 配發紀錄失敗，拒絕發布", vmid)
            raise
        if allocated:
            allocated_addr = _parse_ipv4(allocated)
            target_addr = _parse_ipv4(vm_ip)
            if allocated_addr is None or target_addr != allocated_addr:
                raise BadRequestError(
                    t(
                        "publish.targetIpNotAllocatedToVm",
                        ip=str(vm_ip),
                        vmid=vmid,
                        allocated=str(allocated),
                    )
                )
            target_is_own_allocation = True
        else:
            _assert_not_held_by_others(session, vm_ip, vmid=vmid)

    try:
        from app.services.network import ip_management_service

        subnet_config = ip_management_service.get_subnet_config(session)  # type: ignore[arg-type]
    except Exception:
        logger.exception("讀取 SubnetConfig 失敗，拒絕發布")
        raise

    if subnet_config is not None:
        if getattr(subnet_config, "cidr", None):
            allowed_cidrs.append(subnet_config.cidr)
        for attr in ("gateway", "gateway_vm_ip", "platform_ip"):
            value = getattr(subnet_config, attr, None)
            if value:
                blocked_ips.append(value)

    try:
        from sqlmodel import select

        from app.models import ProxmoxConnection, ProxmoxNode

        for conn in session.exec(select(ProxmoxConnection)).all():  # type: ignore[attr-defined]
            for attr in ("host", "gateway_ip"):
                value = getattr(conn, attr, None)
                if value:
                    blocked = _blocked_ip_for_host(
                        value, allow_unresolvable=target_is_own_allocation
                    )
                    if blocked is not None:
                        blocked_ips.append(blocked)
    except BadRequestError:
        raise
    except Exception:
        logger.exception("讀取 PVE 連線清單失敗，拒絕發布")
        raise

    try:
        from sqlmodel import select

        from app.models import ProxmoxNode

        for node in session.exec(select(ProxmoxNode)).all():  # type: ignore[attr-defined]
            value = getattr(node, "host", None)
            if value:
                blocked = _blocked_ip_for_host(
                    value, allow_unresolvable=target_is_own_allocation
                )
                if blocked is not None:
                    blocked_ips.append(blocked)
    except BadRequestError:
        raise
    except Exception:
        logger.exception("讀取 PVE 節點清單失敗，拒絕發布")
        raise

    validate_publish_target_ip(
        vm_ip,
        allowed_cidrs=allowed_cidrs,
        blocked_ips=blocked_ips,
    )


__all__ = [
    "assert_publishable_vm_ip",
    "validate_publish_target_ip",
]
