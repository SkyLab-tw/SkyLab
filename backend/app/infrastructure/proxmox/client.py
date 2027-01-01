from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import requests
from proxmoxer import ProxmoxAPI
from proxmoxer.core import ResourceException
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.core.i18n import t
from app.exceptions import ProxmoxError, PveTaskFailedError
from app.infrastructure.proxmox.router import (
    get_nodes_for_ha,
    try_connect,
    update_node_online,
)
from app.infrastructure.proxmox.settings import (
    get_proxmox_settings,
    invalidate_proxmox_settings_cache,
)
from app.infrastructure.proxmox.tls import _tcp_ping

logger = logging.getLogger(__name__)

PROXMOX_TICKET_TTL = 7000
PROXMOX_FAILURE_CACHE_TTL = 15.0
NODE_CONNECTION_MAP_TTL = 60.0
# 等待 PVE 任務時，輪詢狀態連續連不到 API 多久才放棄（任務本身不受影響）
TASK_STATUS_OUTAGE_TOLERANCE_SECONDS = 300.0
# 每個 PVE host 保留的 keep-alive 連線數：要蓋過 FastAPI threadpool（40）＋背景
# 排程同時打同一個 client 的量，否則多出來的連線用完就丟、下次重開 TCP／TLS。
PROXMOX_POOL_MAXSIZE = 64
# 建立連線（TCP SYN）的逾時與重試。連線階段失敗代表請求還沒送到 PVE，換新
# socket 重試是安全的；讀取逾時仍用連線設定的 api_timeout，而且絕不重送。
PROXMOX_CONNECT_TIMEOUT = 5.0
PROXMOX_CONNECT_RETRIES = 2

# 連線池的 key：connection_id；None 代表「預設連線」（含舊版單連線相容）。
_ClientKey = int | None


class _ProxmoxClientState:
    """單一連線的 Proxmox client 快取狀態。"""

    def __init__(self) -> None:
        self.client: ProxmoxAPI | None = None
        self.created_at = 0.0
        self.active_host: str | None = None
        self.failure_until = 0.0
        self.last_error: str | None = None
        self.connecting = False
        self.connection_event: threading.Event | None = None
        # 建立快取 client 時所用設定的指紋；設定變更後指紋不同就重建，
        # 避免其他行程沿用舊主機／帳號／CA 的 client 到 ticket 過期。
        self.settings_fingerprint: tuple[Any, ...] | None = None


_states: dict[_ClientKey, _ProxmoxClientState] = {}
_states_lock = threading.Lock()

# node 名稱 → (connection_id, node host) 的快取映射（TTL 更新）
_node_connection_map: dict[str, tuple[int | None, str]] = {}
_node_connection_map_at = 0.0
_node_connection_map_lock = threading.Lock()

# 每次 invalidate_proxmox_client() 遞增；依連線設定建立的上層快取（例如 LXC
# 範本清單）記下建立時的世代，世代不同就視為過期。
_client_generation = 0


def client_generation() -> int:
    return _client_generation


def _get_state(key: _ClientKey) -> _ProxmoxClientState:
    with _states_lock:
        state = _states.get(key)
        if state is None:
            state = _ProxmoxClientState()
            _states[key] = state
        return state


def _settings_fingerprint(cfg: Any) -> tuple[Any, ...]:
    """決定 client 行為的設定指紋（host、port、帳號、密碼、CA、verify_ssl、逾時）。

    用 getattr 容忍測試替身缺少欄位；connection_id／connection_name 讓
    ``connection_id=None`` 的預設連線被換掉時也判為不同。
    """
    return (
        getattr(cfg, "host", None),
        getattr(cfg, "port", None),
        getattr(cfg, "user", None),
        getattr(cfg, "password", None),
        getattr(cfg, "verify_ssl", None),
        getattr(cfg, "ca_cert", None),
        getattr(cfg, "api_timeout", None),
        getattr(cfg, "connection_id", None),
        getattr(cfg, "connection_name", None),
    )


def _current_settings_fingerprint(connection_id: _ClientKey) -> tuple[Any, ...]:
    return _settings_fingerprint(get_proxmox_settings(connection_id))


def invalidate_proxmox_client() -> None:
    """清除所有連線的 client 快取與節點映射（設定變更後所有連線都可能失效）。"""
    global _node_connection_map_at, _client_generation
    invalidate_proxmox_settings_cache()
    with _states_lock:
        _states.clear()
        _client_generation += 1
    with _node_connection_map_lock:
        _node_connection_map.clear()
        _node_connection_map_at = 0.0


def _refresh_node_connection_map() -> bool:
    """重新讀節點映射；失敗回 False（不清空舊映射），由呼叫端決定是否拋錯。"""
    global _node_connection_map_at
    try:
        from sqlmodel import Session

        from app.core.db import engine
        from app.repositories.proxmox_node import get_all_nodes

        with Session(engine) as session:
            nodes = get_all_nodes(session)
        with _node_connection_map_lock:
            _node_connection_map.clear()
            for node in nodes:
                _node_connection_map[node.name] = (node.connection_id, node.host)
            _node_connection_map_at = time.monotonic()
        return True
    except Exception as exc:
        logger.error("Unable to refresh node-connection map: %s", exc)
        return False


def _node_map_entry(node_name: str) -> tuple[int | None, str] | None:
    now = time.monotonic()
    with _node_connection_map_lock:
        fresh = (now - _node_connection_map_at) < NODE_CONNECTION_MAP_TTL
        if fresh and node_name in _node_connection_map:
            return _node_connection_map[node_name]
    refreshed = _refresh_node_connection_map()
    with _node_connection_map_lock:
        if refreshed:
            # 讀到資料庫了：不在映射裡就是真的沒有紀錄，回 None 使用預設連線。
            return _node_connection_map.get(node_name)
        if node_name in _node_connection_map:
            # 刷新失敗但有舊資料：沿用舊值，不把資料庫錯誤誤判成沒有歸屬。
            return _node_connection_map[node_name]
    # 刷新失敗且沒有該節點的舊資料：不能默默退回預設連線。
    raise ProxmoxError(t("proxmox.node_lookup_failed"))


def get_connection_id_for_node(node_name: str) -> int | None:
    """查出節點所屬的連線 id；查不到時回 None（使用預設連線）。"""
    entry = _node_map_entry(node_name)
    return entry[0] if entry is not None else None


def get_node_host(node_name: str) -> str | None:
    """查出節點自身的 host（IP/hostname）；查不到時回 None。

    SSH（pct exec）必須直接連到節點本身，不能靠 API 入口轉發。
    """
    entry = _node_map_entry(node_name)
    return entry[1] if entry is not None else None


def get_nodes_for_connection(connection_id: int | None) -> set[str]:
    """列出屬於指定連線的所有節點名稱；映射不可用時回空集合。

    clone 不可跨連線：placement 以此把 VM 範本克隆限制在範本所屬連線內。
    """
    now = time.monotonic()
    with _node_connection_map_lock:
        fresh = (now - _node_connection_map_at) < NODE_CONNECTION_MAP_TTL
        if fresh and _node_connection_map:
            return {
                name
                for name, (cid, _host) in _node_connection_map.items()
                if cid == connection_id
            }
    refreshed = _refresh_node_connection_map()
    with _node_connection_map_lock:
        if not refreshed and not _node_connection_map:
            # 刷新失敗且沒有任何舊映射：不能回空集合假裝這條連線沒有節點。
            raise ProxmoxError(t("proxmox.node_lookup_failed"))
        return {
            name
            for name, (cid, _host) in _node_connection_map.items()
            if cid == connection_id
        }


def _drop_cached_client(connection_id: _ClientKey, client: ProxmoxAPI) -> None:
    """快取中的 client 仍是 ``client`` 時丟掉它，下次呼叫重新做 HA 探測。"""
    state = _get_state(connection_id)
    with _states_lock:
        if state.client is not client:
            return
        logger.warning(
            "Proxmox host %s is unreachable; dropping cached client for "
            "connection %s so the next call re-probes HA nodes",
            state.active_host,
            connection_id,
        )
        state.client = None
        state.created_at = 0.0
        state.active_host = None
        state.settings_fingerprint = None


def _configure_session(session: requests.Session) -> None:
    """放大 HTTPS 連線池，並只對「連線建立失敗」換新 socket 重試。

    部署環境看到單一條連線的 SYN 整整 30 秒沒回應，前一刻同一台的 TCP 探測
    卻是通的；換 source port 重連通常就過，不必等滿 timeout 再整個換節點。
    ``read=False`` 保留 requests 的預設：讀取階段的錯誤原樣拋出、不重送。
    """
    retries = Retry(
        total=PROXMOX_CONNECT_RETRIES,
        connect=PROXMOX_CONNECT_RETRIES,
        read=False,
        status=0,
        other=0,
        redirect=False,
    )
    session.mount(
        "https://",
        HTTPAdapter(pool_maxsize=PROXMOX_POOL_MAXSIZE, max_retries=retries),
    )


def _watch_connection_errors(
    connection_id: _ClientKey, client: ProxmoxAPI, api_timeout: float
) -> None:
    """入口節點連不上時讓快取的 client 失效，而不是沿用到 ticket 過期。

    client 會快取 ``PROXMOX_TICKET_TTL``（近兩小時）；沒有這層的話入口節點
    一斷，同連線的每個請求都要等滿 API timeout，即使叢集其他節點都正常。
    只看連線層錯誤（含 ConnectTimeout、TLS 握手失敗）；讀取逾時代表連得上
    只是慢，不換節點。原例外照常拋出，由呼叫端處理。

    呼叫端沒指定 timeout 的請求改用 ``(PROXMOX_CONNECT_TIMEOUT, api_timeout)``，
    連線階段不再沿用整段 api_timeout。
    """
    # proxmoxer 2.x 把所有請求都送進這個 requests.Session
    session = client._store["session"]
    _configure_session(session)
    send = session.request
    timeout = (min(PROXMOX_CONNECT_TIMEOUT, api_timeout), api_timeout)

    def request(*args: Any, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", timeout)
        try:
            response: requests.Response = send(*args, **kwargs)
            return response
        except requests.exceptions.ConnectionError:
            _drop_cached_client(connection_id, client)
            raise

    session.request = request


def _connect_proxmox(connection_id: _ClientKey) -> tuple[ProxmoxAPI, str]:
    """Probe the connection's nodes and return a validated client and active host.

    Network I/O deliberately happens outside the state lock.  Callers are
    coordinated by ``get_proxmox_api`` so only one probe is active at a time
    per connection.
    """
    cfg = get_proxmox_settings(connection_id)
    nodes = get_nodes_for_ha(
        connection_id if connection_id is not None else cfg.connection_id
    )

    if nodes:
        last_error: Exception | None = None
        unreachable: list[str] = []
        for node in nodes:
            # 節點的 port 是同步寫入的值，連線改了 port 還沒同步時就過期；
            # 實際連線 try_connect 一律用 cfg.port，探測也要用同一個，
            # 否則舊 port 已關閉時整條連線會被誤判不可用。
            if not _tcp_ping(node.host, cfg.port):
                unreachable.append(f"{node.name} ({node.host})")
                logger.info(
                    "Skipping unreachable Proxmox node %s (%s)",
                    node.name,
                    node.host,
                )
                update_node_online(node.id, False)
                continue

            try:
                client = try_connect(node.host, cfg)
                update_node_online(node.id, True)
                logger.info(
                    "Connected to Proxmox node %s (%s) via connection %s",
                    node.name,
                    node.host,
                    cfg.connection_name or "default",
                )
                _watch_connection_errors(connection_id, client, cfg.api_timeout)
                return client, node.host
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Failed to connect Proxmox node %s (%s): %s",
                    node.name,
                    node.host,
                    exc,
                )
                update_node_online(node.id, False)

        # 節點全部失敗的原因只組一次：改走連線主機成功時的 WARNING
        # 與失敗時的 ERROR 都用同一份，管理員才看得出是連不到、
        # 還是連得到但登入／TLS 失敗。
        if last_error is not None and unreachable:
            node_failure_detail = (
                "TCP connection failed for "
                + ", ".join(unreachable)
                + f"; last error: {last_error}"
            )
        elif last_error is not None:
            node_failure_detail = str(last_error)
        else:
            node_failure_detail = (
                "TCP connection failed for " + ", ".join(unreachable)
            )

        # 節點位址都連不到時，連線設定的主機（同步就是經它連通的）可能
        # 仍連得到：cfg.host 不在已試過的節點位址裡時再試一次。節點位址
        # 全部是叢集內部網路、SkyLab 連不到的情況靠這條路徑補救。
        fallback_error: Exception | None = None
        fallback_unreachable = False
        if cfg.host not in {node.host for node in nodes}:
            if not _tcp_ping(cfg.host, cfg.port):
                fallback_unreachable = True
            else:
                try:
                    client = try_connect(cfg.host, cfg)
                except Exception as exc:
                    fallback_error = exc
                else:
                    logger.warning(
                        "No Proxmox node address is available for "
                        "connection %s (%s); falling back to configured host %s",
                        cfg.connection_name or cfg.host,
                        node_failure_detail,
                        cfg.host,
                    )
                    _watch_connection_errors(connection_id, client, cfg.api_timeout)
                    return client, cfg.host

        detail = node_failure_detail
        if fallback_error is not None:
            detail = f"{detail}; configured host {cfg.host}: {fallback_error}"
        elif fallback_unreachable:
            detail = f"{detail}; configured host {cfg.host} is unreachable"
        # 節點名稱與內網 IP 只寫日誌，對外只回通用訊息。
        logger.error(
            "All Proxmox nodes are unavailable for connection %s: %s",
            cfg.connection_name or cfg.host,
            detail,
        )
        raise ProxmoxError(t("proxmox.unavailable"))

    logger.info("Using configured Proxmox host %s", cfg.host)
    try:
        client = try_connect(cfg.host, cfg)
    except Exception as exc:
        logger.error("Failed to connect Proxmox host %s: %s", cfg.host, exc)
        raise ProxmoxError(t("proxmox.unavailable")) from exc
    _watch_connection_errors(connection_id, client, cfg.api_timeout)
    return client, cfg.host


def get_proxmox_api(connection_id: _ClientKey = None) -> ProxmoxAPI:
    """取得指定連線的 ProxmoxAPI client（None = 預設連線）。"""
    state = _get_state(connection_id)
    # 先存到區域變數：無鎖快速路徑只讀一次，避免另一執行緒丟掉快取後
    # 再次讀取屬性得到 None。
    cached_client = state.client
    current_fingerprint: tuple[Any, ...] | None = None
    have_current_fingerprint = False
    if cached_client is not None and (
        time.monotonic() - state.created_at
    ) < PROXMOX_TICKET_TTL:
        # 設定快取（30 秒）已吸收成本；指紋不同代表連線設定已變，要重建。
        # 沒有指紋的快取不能直接信任：那代表建立時沒記下當時的設定。
        current_fingerprint = _current_settings_fingerprint(connection_id)
        have_current_fingerprint = True
        if (
            state.settings_fingerprint is not None
            and current_fingerprint == state.settings_fingerprint
        ):
            return cached_client

    while True:
        # 等待者醒來後也要驗指紋；只在有快取 client 時才查設定。
        if state.client is not None and not have_current_fingerprint:
            current_fingerprint = _current_settings_fingerprint(connection_id)
            have_current_fingerprint = True
        with _states_lock:
            now = time.monotonic()
            if (
                state.client is not None
                and (now - state.created_at) < PROXMOX_TICKET_TTL
                and state.settings_fingerprint is not None
                and state.settings_fingerprint == current_fingerprint
            ):
                return state.client
            if now < state.failure_until:
                retry_in = max(state.failure_until - now, 0.0)
                raise ProxmoxError(
                    t("proxmox.unavailable_retry", seconds=f"{retry_in:.1f}")
                )
            if state.connecting:
                connection_event = state.connection_event
                is_probe_owner = False
            else:
                connection_event = threading.Event()
                state.connection_event = connection_event
                state.connecting = True
                is_probe_owner = True

        if is_probe_owner:
            break
        if connection_event is not None:
            connection_event.wait()

    try:
        # 探測前先取指紋：探測期間設定快取若過期而設定已變，探測後再取
        # 會記下新設定的指紋，舊 client 就永遠比對相符。先取的話，設定
        # 在探測途中變了只會讓下次呼叫多重建一次。取不到指紋就視為本次
        # 建立失敗，走與探測失敗相同的處理，不可存下沒有指紋的 client。
        fingerprint = _current_settings_fingerprint(connection_id)
        client, active_host = _connect_proxmox(connection_id)
    except Exception as exc:
        with _states_lock:
            state.client = None
            state.created_at = 0.0
            state.active_host = None
            state.settings_fingerprint = None
            state.failure_until = time.monotonic() + PROXMOX_FAILURE_CACHE_TTL
            state.last_error = str(exc)
            state.connecting = False
            if state.connection_event is not None:
                state.connection_event.set()
        raise

    with _states_lock:
        state.client = client
        state.created_at = time.monotonic()
        state.active_host = active_host
        state.settings_fingerprint = fingerprint
        state.failure_until = 0.0
        state.last_error = None
        state.connecting = False
        if state.connection_event is not None:
            state.connection_event.set()
        return client


def get_proxmox_api_for_node(node_name: str) -> ProxmoxAPI:
    """取得可操作指定節點的 ProxmoxAPI client（依節點歸屬路由連線）。"""
    return get_proxmox_api(get_connection_id_for_node(node_name))


def get_active_host(connection_id: _ClientKey = None) -> str:
    state = _get_state(connection_id)
    if state.active_host:
        # 快取的 active_host 是建立 client 時探測到的節點；連線設定若已
        # 變，呼叫端（例如用新設定認證的票證請求）不能再送到舊主機。
        if (
            state.settings_fingerprint is not None
            and state.settings_fingerprint
            != _current_settings_fingerprint(connection_id)
        ):
            return get_proxmox_settings(connection_id).host
        return state.active_host
    return get_proxmox_settings(connection_id).host


def get_host_for_node(node_name: str) -> str:
    """回傳可存取指定節點的 API 入口 host（該節點所屬連線的 active host）。"""
    return get_active_host(get_connection_id_for_node(node_name))


# PVE 的任務日誌預設只回前 50 行：要拿結尾必須帶 start／limit 分頁讀完。
_TASK_LOG_PAGE_SIZE = 50
_TASK_LOG_MAX_LINES = 100_000


def _task_log_tail(
    proxmox: ProxmoxAPI,
    *,
    node_name: str,
    task_id: str,
    limit: int,
) -> list[str]:
    if limit <= 0:
        return []
    raw_entries: list[Any] = []
    try:
        log_resource = proxmox.nodes(node_name).tasks(task_id).log
        start = 0
        while start < _TASK_LOG_MAX_LINES:
            page = log_resource.get(start=start, limit=_TASK_LOG_PAGE_SIZE) or []
            if not page:
                break
            raw_entries.extend(page)
            if len(page) < _TASK_LOG_PAGE_SIZE:
                break
            start += len(page)
    except Exception as exc:
        logger.warning("Failed to fetch task log for %s on %s: %s", task_id, node_name, exc)
        return []

    lines: list[str] = []
    for entry in raw_entries[-limit:]:
        if isinstance(entry, dict):
            text = (
                entry.get("t")
                or entry.get("msg")
                or entry.get("message")
                or entry.get("line")
                or ""
            )
        else:
            text = entry
        rendered = str(text or "").strip()
        if rendered:
            lines.append(rendered)
    return lines


def _is_transient_resource_exception(exc: ResourceException) -> bool:
    """入口節點轉發失敗（595-599）與閘道暫時錯誤（502/503/504）只是問不到進度。"""
    status_code = getattr(exc, "status_code", None)
    return isinstance(status_code, int) and (
        595 <= status_code <= 599 or status_code in {502, 503, 504}
    )


def basic_blocking_task_status(
    node_name: str,
    task_id: str,
    check_interval: int | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    task_log_tail_lines: int = 8,
    timeout_seconds: float | None = None,
    wait_callback: Callable[[], float | None] | None = None,
) -> dict:
    """阻塞等待 PVE 任務完成。

    ``timeout_seconds`` 有值時，超過即拋 ``TimeoutError``（任務在 PVE 端
    繼續跑，不會被取消）— 供 best-effort 場景（如挖礦存證快照）設上限。
    """
    if check_interval is None:
        check_interval = get_proxmox_settings(
            get_connection_id_for_node(node_name)
        ).task_check_interval

    proxmox = get_proxmox_api_for_node(node_name)
    logger.info("Waiting for task %s on node %s", task_id, node_name)
    deadline = (
        time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    )

    outage_started: float | None = None
    renewal_interval: float | None = None

    def sleep_before_next_poll() -> None:
        delay = check_interval
        if renewal_interval is not None:
            # Do not let the next poll happen after the lease expires.  The
            # callback returns a safe fraction of its TTL (or None for callers
            # that do not need renewal).
            delay = min(delay, max(0.001, renewal_interval))
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"PVE task {task_id} on {node_name} did not finish within "
                    f"{timeout_seconds:.0f}s"
                )
            delay = min(delay, remaining)
        time.sleep(delay)

    def handle_transient_poll_failure(exc: Exception) -> None:
        nonlocal outage_started, proxmox
        now = time.monotonic()
        if outage_started is None:
            outage_started = now
        unreachable_for = now - outage_started
        if unreachable_for >= TASK_STATUS_OUTAGE_TOLERANCE_SECONDS:
            error_msg = (
                f"Lost contact with PVE for {unreachable_for:.0f}s while "
                f"waiting for task {task_id} on {node_name}; the task may "
                f"still be running on PVE"
            )
            logger.error("%s: %s", error_msg, exc)
            raise ProxmoxError(error_msg) from exc
        logger.warning(
            "Polling task %s on %s failed (%s); retrying, unreachable for %.0fs",
            task_id,
            node_name,
            exc,
            unreachable_for,
        )
        sleep_before_next_poll()
        # 入口節點斷線時 _watch_connection_errors 已丟掉快取的 client；
        # 一直拿舊 client 重試就切不到同叢集其他 HA 節點，只能等滿容忍時間。
        try:
            proxmox = get_proxmox_api_for_node(node_name)
        except Exception as reconnect_exc:
            logger.warning(
                "Re-acquiring Proxmox client for %s failed (%s); keep retrying",
                node_name,
                reconnect_exc,
            )

    while True:
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError(
                f"PVE task {task_id} on {node_name} did not finish within "
                f"{timeout_seconds:.0f}s"
            )
        renewal_interval = None
        if wait_callback is not None:
            # Renew before every status request.  A renewal failure must
            # propagate: continuing with an expired or taken-over lease would
            # fence no further PVE writes safely.
            renewal_interval = wait_callback()
        try:
            data = proxmox.nodes(node_name).tasks(task_id).status.get()
        except ResourceException as exc:
            # 入口節點轉發到任務所在節點失敗時 PVE 回 595-599／502-504，
            # 任務在 PVE 端照跑，不能當成任務失敗；其他 HTTP 錯誤照舊往上拋。
            if not _is_transient_resource_exception(exc):
                raise
            handle_transient_poll_failure(exc)
            continue
        except OSError as exc:
            # 只是問進度時連不到 API（requests 的 timeout／連線錯誤都是 OSError）：
            # 任務在 PVE 端照跑，不能當成任務失敗。連續斷線超過容忍時間才放棄。
            handle_transient_poll_failure(exc)
            continue
        outage_started = None

        status = data.get("status", "")
        exitstatus = data.get("exitstatus")

        logger.debug(
            "Task %s status=%s exitstatus=%s",
            task_id,
            status,
            exitstatus,
        )

        if progress_callback is not None:
            try:
                progress_callback(data)
            except Exception as exc:
                logger.warning(
                    "Task progress callback failed for %s on %s: %s",
                    task_id,
                    node_name,
                    exc,
                )

        if status == "stopped":
            if exitstatus == "OK" or (
                isinstance(exitstatus, str) and exitstatus.startswith("WARNINGS")
            ):
                if exitstatus != "OK":
                    logger.warning(
                        "Task %s completed with warnings: %s",
                        task_id,
                        exitstatus,
                    )
                else:
                    logger.info("Task %s completed successfully", task_id)
                return data

            error_msg = f"Task {task_id} failed with exitstatus: {exitstatus}"
            log_tail = _task_log_tail(
                proxmox,
                node_name=node_name,
                task_id=task_id,
                limit=task_log_tail_lines,
            )
            if log_tail:
                error_msg = f"{error_msg}. Task log tail: {' | '.join(log_tail)}"
            logger.error(error_msg)
            raise PveTaskFailedError(error_msg)

        sleep_before_next_poll()
