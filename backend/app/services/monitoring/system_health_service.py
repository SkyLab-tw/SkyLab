"""平台本身的健康狀態：DB、Redis、arq worker、PVE API 連線、Gateway、AI、排程心跳。

- ``readiness()``：給 ``/utils/health-check/ready``（免登入、只回布林）
- ``collect_system_health()``：給管理員的 ``/monitoring/system-health``
- ``process_system_health_alerts()``：排程 tick，把問題寫成 scope=system 的
  AlertEvent 並寄信給管理員（沿用資源告警的開關、冷卻時間與 Email 設定）
- ``collect_metrics()``：``/metrics`` 抓取前更新依賴元件與佇列 gauge

全部是同步函式（DB／同步 Redis／proxmoxer 都是阻塞 I/O）；async 呼叫端用
``asyncio.to_thread`` 包。每項探測都有逾時，一個元件卡住不會拖垮整份報告。

PVE 這裡只檢查「後端連不連得到 PVE API」——這是 SkyLab 自己的依賴。
節點／VM 的資源用量由 PVE 內建 Metric Server 直接推到 InfluxDB，不經後端。

Gateway 用一條 SSH 指令看 nginx／WireGuard 是否在跑、nginx -t 與憑證效期；
主機資源與 nginx 流量由 Gateway 上的 exporter 交給 Prometheus（見
prometheus_sd_service），這裡只管「服務還在不在、要不要人處理」。

AI 以 runtime key 問 LiteLLM：gateway 活著、DB 連上、各模型背景健康檢查的
結果。推論引擎的佇列／KV cache 等指標由 Prometheus 直接抓 vLLM 的 /metrics。
"""

from __future__ import annotations

import html as html_lib
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, ClassVar, TypeVar

from sqlalchemy import func, text
from sqlmodel import Session, select

from app.core import metrics
from app.core.config import settings
from app.core.db import engine
from app.infrastructure.ai import litellm_runtime
from app.infrastructure.queue.arq_client import QUEUE_NAME
from app.infrastructure.redis.sync_client import get_sync_redis
from app.models import AlertEvent, AlertMetric, AlertScope, TaskRecord, TaskRecordStatus
from app.repositories import governance as governance_repo
from app.services.monitoring import health_policy, heartbeat_service

logger = logging.getLogger(__name__)

T = TypeVar("T")

PROBE_TIMEOUT_SECONDS = 3.0
PVE_PROBE_TIMEOUT_SECONDS = 5.0
# PVE 探測結果快取：管理頁每 30 秒輪詢、告警每分鐘評估，不必每次都打 PVE
PVE_CACHE_SECONDS = 20.0
# Gateway 探測要開 SSH 連線（含金鑰交換），比 PVE API 貴，快取久一點
GATEWAY_PROBE_TIMEOUT_SECONDS = 15.0
GATEWAY_CACHE_SECONDS = 60.0
# LiteLLM 探測：四個 HTTP 請求，/health 讀的是 LiteLLM 背景健康檢查的快取；
# 單一請求的逾時在 litellm_runtime.REQUEST_TIMEOUT_SECONDS
AI_PROBE_TIMEOUT_SECONDS = 15.0
AI_CACHE_SECONDS = 60.0
# 同一個問題要連續出現幾輪評估才開告警：吸收部署時 worker 晚幾秒起來、
# PVE 瞬斷這類抖動
FINDING_CONFIRMATIONS = 2
MIN_ALERT_INTERVAL_SECONDS = 60.0

# arq 的 health check key（arq 預設為「佇列名:health-check」）
_ARQ_HEALTH_KEY = f"{QUEUE_NAME}:health-check"

# Gateway 探測的 SSH 指令讀取逾時：連上之後 Gateway 不回應時，讀取不能無限等
GATEWAY_EXEC_TIMEOUT_SECONDS = 10

# 探測專用的執行緒池：卡住的探測 future 逾時就放棄等待。
# 外部依賴（PVE、Gateway、AI）、DB 與 Redis 各用自己的池：任一類探測
# 卡死佔滿執行緒時，其他類別的檢查仍然有執行緒可用。DB 探測只用一條
# 執行緒並採單一飛行（見 _run_db）：engine.connect() 卡住時逾時停不掉
# 執行中的工作，同一時間只跑一筆探測，後到的呼叫端共用同一筆
# 進行中的 Future 等待，不再另外送出探測把池裡排滿。任務紀錄統計
# 查詢的回傳值不同（見 _task_record_counts），用自己的單一執行緒池與
# 自己的單一飛行（見 _run_task_record_counts），不會佔住 DB 探測
# 的那條執行緒。
_probe_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="health-probe")
_db_probe_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="health-db")
_task_record_counts_pool = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="health-task-counts"
)
_redis_probe_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="health-redis")

_db_probe_lock = threading.Lock()
_db_probe_future: Future[Any] | None = None
_task_record_counts_lock = threading.Lock()
_task_record_counts_future: Future[Any] | None = None


def _run_with_timeout(
    fn: Callable[[], T], timeout: float, *, pool: ThreadPoolExecutor | None = None
) -> T:
    future = (pool or _probe_pool).submit(fn)
    try:
        return future.result(timeout=timeout)
    except FutureTimeout:
        # 還在排隊的直接取消，不要讓放棄等待的探測在池裡越堆越多
        future.cancel()
        raise


def _run_db(fn: Callable[[], T], timeout: float) -> T:
    """DB 探測：同一時間只跑一筆，後到的呼叫端共用同一筆進行中的探測。

    鎖內保存目前的 Future，已經結束或沒有時才送出新的；後到的呼叫端
    對同一個 Future 等待，最多等 ``timeout`` 秒。逾時放棄等待時不可
    呼叫 ``cancel()``，否則會連帶取消共用這筆探測的其他呼叫端。
    用 ``Future.done()`` 判斷，不需要額外的進行中旗標，探測真的
    卡住時（例如等連線池 30 秒）每一輪呼叫端都等滿逾時才回
    timeout，但只佔一條執行緒。
    """
    global _db_probe_future
    with _db_probe_lock:
        future = _db_probe_future
        if future is None or future.done():
            future = _db_probe_pool.submit(fn)
            _db_probe_future = future
    try:
        return future.result(timeout=timeout)
    except FutureTimeout:
        # 共用的 Future 不可取消：取消會影響其他正在等待的呼叫端
        raise


def _run_task_record_counts(fn: Callable[[], T], timeout: float) -> T:
    """任務紀錄統計查詢：自己的單一執行緒池與單一飛行。

    前一筆統計還沒結束時這一輪直接略過（呼叫端把結果當成查不到
    處理），不佔住 DB 探測的執行緒，也不和 ``SELECT 1`` 探測共用
    Future（兩者的回傳值不同）。逾時放棄等待時同樣不可取消
    進行中的查詢，否則後續呼叫會在同一條執行緒上排隊等待。
    """
    global _task_record_counts_future
    with _task_record_counts_lock:
        future = _task_record_counts_future
        if future is not None and not future.done():
            raise FutureTimeout("task record count already in progress")
        future = _task_record_counts_pool.submit(fn)
        _task_record_counts_future = future
    try:
        return future.result(timeout=timeout)
    except FutureTimeout:
        raise


def _run_redis(fn: Callable[[], T], timeout: float) -> T:
    return _run_with_timeout(fn, timeout, pool=_redis_probe_pool)


def _component(
    name: str,
    label: str,
    status: str,
    *,
    latency_ms: float | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "label": label,
        "status": status,
        "latency_ms": round(latency_ms, 1) if latency_ms is not None else None,
        "detail": detail,
    }


def _short_error(exc: BaseException) -> str:
    if isinstance(exc, FutureTimeout | TimeoutError):
        return "timeout"
    return f"{type(exc).__name__}: {exc}"[:200]


# ─── 個別探測 ─────────────────────────────────────────────────────────────


def check_database() -> dict[str, Any]:
    def probe() -> None:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))

    started = time.perf_counter()
    try:
        _run_db(probe, PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return _component("database", "PostgreSQL", "down", detail=_short_error(exc))
    return _component(
        "database", "PostgreSQL", "ok", latency_ms=(time.perf_counter() - started) * 1000
    )


def check_redis() -> dict[str, Any]:
    client = get_sync_redis()
    if client is None:
        return _component("redis", "Redis", "disabled")
    started = time.perf_counter()
    try:
        _run_redis(client.ping, PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return _component("redis", "Redis", "down", detail=_short_error(exc))
    return _component(
        "redis", "Redis", "ok", latency_ms=(time.perf_counter() - started) * 1000
    )


def check_worker(*, redis_ok: bool) -> dict[str, Any]:
    """arq worker 每 60 秒把 health check key 寫進 Redis（TTL 61 秒）。

    key 不在＝worker 沒在跑；Redis 本身掛了就無從判斷（unknown）。
    """
    client = get_sync_redis()
    if client is None:
        return _component("worker", "Worker", "disabled")
    if not redis_ok:
        return _component("worker", "Worker", "unknown", detail="redis unavailable")

    def probe() -> tuple[str | None, int]:
        pipe = client.pipeline(transaction=False)
        pipe.get(_ARQ_HEALTH_KEY)
        pipe.zcard(QUEUE_NAME)
        health, queued = pipe.execute()
        return health, int(queued or 0)

    try:
        health, queued = _run_redis(probe, PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return _component("worker", "Worker", "unknown", detail=_short_error(exc))
    if not health:
        return _component(
            "worker", "Worker", "down", detail=f"no heartbeat; queued={queued}"
        )
    return _component("worker", "Worker", "ok", detail=str(health)[:200])


class _PveCache:
    lock: ClassVar[threading.Lock] = threading.Lock()
    expires_at: ClassVar[float] = 0.0
    components: ClassVar[list[dict[str, Any]]] = []


def _list_pve_connections() -> list[tuple[int, str]]:
    from app.repositories import proxmox_connection as connection_repo

    with Session(engine) as session:
        return [
            (conn.id, conn.name)
            for conn in connection_repo.get_all_connections(session, enabled_only=True)
            if conn.id is not None
        ]


def _probe_pve_connection(connection_id: int) -> None:
    from app.infrastructure.proxmox.client import get_proxmox_api

    get_proxmox_api(connection_id).version.get()


def _probe_pve_connection_timed(connection_id: int) -> float:
    """探測一條 PVE 連線，回傳延遲（毫秒）；失敗時把例外往上拋。"""
    started = time.perf_counter()
    _probe_pve_connection(connection_id)
    return (time.perf_counter() - started) * 1000


def _probe_pve_connections(connections: list[tuple[int, str]]) -> list[dict[str, Any]]:
    """各連線同時探測，每條最多等 ``PVE_PROBE_TIMEOUT_SECONDS``；結果維持連線清單的順序。

    依序探測時幾條連線同時無回應就會疊加各自的逾時，整份檢查被拖過
    前端的逾時上限。用專屬執行緒池而不是共用的 ``_probe_pool``：探測量
    大時不要把 Gateway／AI 探測擠到排隊。逾時放棄等待後不等卡住的
    執行緒（``shutdown(wait=False)``），探測本身仍有逾時保護。
    """
    started_at = time.monotonic()
    pool = ThreadPoolExecutor(
        max_workers=len(connections), thread_name_prefix="health-pve"
    )
    try:
        futures = [
            pool.submit(partial(_probe_pve_connection_timed, connection_id))
            for connection_id, _name in connections
        ]
        components: list[dict[str, Any]] = []
        for (connection_id, name), future in zip(connections, futures, strict=True):
            label = f"Proxmox VE · {name}"
            remaining = PVE_PROBE_TIMEOUT_SECONDS - (time.monotonic() - started_at)
            try:
                latency_ms = future.result(timeout=max(0.0, remaining))
            except Exception as exc:
                future.cancel()
                components.append(
                    _component(f"pve:{connection_id}", label, "down", detail=_short_error(exc))
                )
                continue
            components.append(
                _component(f"pve:{connection_id}", label, "ok", latency_ms=latency_ms)
            )
        return components
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def check_pve(*, use_cache: bool = True) -> list[dict[str, Any]]:
    """每個啟用中的 PVE 連線各回一個元件（name = ``pve:<id>``）。"""
    now = time.monotonic()
    with _PveCache.lock:
        if use_cache and now < _PveCache.expires_at:
            return [dict(c) for c in _PveCache.components]

    try:
        connections = _run_with_timeout(_list_pve_connections, PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.debug("Listing PVE connections failed", exc_info=True)
        return [_component("pve", "Proxmox VE", "unknown", detail=_short_error(exc))]

    if not connections:
        components = [_component("pve", "Proxmox VE", "disabled", detail="not configured")]
    else:
        components = _probe_pve_connections(connections)

    with _PveCache.lock:
        _PveCache.components = [dict(c) for c in components]
        _PveCache.expires_at = time.monotonic() + PVE_CACHE_SECONDS
    return components


def cached_pve_components() -> list[dict[str, Any]]:
    """不觸發探測，只回最近一次結果（/metrics 用，避免 Prometheus 每 15 秒打 PVE）。"""
    with _PveCache.lock:
        return [dict(c) for c in _PveCache.components]


class _GatewayCache:
    lock: ClassVar[threading.Lock] = threading.Lock()
    expires_at: ClassVar[float] = 0.0
    components: ClassVar[list[dict[str, Any]]] = []


def _load_gateway_config() -> Any:
    from app.repositories import gateway_config as gw_repo

    with Session(engine) as session:
        config = gw_repo.get_gateway_config(session)
        if config is None or not config.host or not config.encrypted_private_key:
            return None
        session.expunge(config)
        return config


class _ExecTimeoutClient:
    """SSH client 包裝：沒指定逾時的 ``exec_command`` 一律套上讀取逾時。

    paramiko 預設 ``timeout=None``，連上之後遠端不回應時通道讀取會無限阻塞，
    探測執行緒就永遠卡在池裡（``_run_with_timeout`` 只能放棄等待，停不掉執行緒）。
    有了通道逾時，讀取會丟 ``socket.timeout``，``finally`` 才關得掉連線。
    """

    def __init__(self, client: Any, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    def exec_command(
        self, command: str, *args: Any, timeout: float | None = None, **kwargs: Any
    ) -> Any:
        return self._client.exec_command(
            command,
            *args,
            timeout=self._timeout if timeout is None else timeout,
            **kwargs,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _probe_gateway(config: Any) -> dict[str, Any]:
    from app.repositories.gateway_config import get_decrypted_private_key
    from app.services.network import gateway_service, nginx_gateway_service

    client = gateway_service.make_client(
        config.host,
        config.ssh_port,
        config.ssh_user,
        get_decrypted_private_key(config),
    )
    try:
        return nginx_gateway_service.probe_health(
            _ExecTimeoutClient(client, GATEWAY_EXEC_TIMEOUT_SECONDS),
            wireguard_unit=gateway_service.SERVICE_SYSTEMD_UNITS["wireguard"],
        )
    finally:
        client.close()


def check_gateway(*, use_cache: bool = True) -> list[dict[str, Any]]:
    """Gateway 主機：nginx／WireGuard 服務、nginx -t、憑證效期（name = ``gateway``）。"""
    now = time.monotonic()
    with _GatewayCache.lock:
        if use_cache and now < _GatewayCache.expires_at:
            return [dict(c) for c in _GatewayCache.components]

    label = "Gateway"
    try:
        config = _run_with_timeout(_load_gateway_config, PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.debug("Loading gateway config failed", exc_info=True)
        return [_component("gateway", label, "unknown", detail=_short_error(exc))]

    if config is None:
        component = _component("gateway", label, "disabled", detail="not configured")
    else:
        label = f"Gateway · {config.host}"
        started = time.perf_counter()
        try:
            probe = _run_with_timeout(
                partial(_probe_gateway, config), GATEWAY_PROBE_TIMEOUT_SECONDS
            )
        except Exception as exc:
            component = _component(
                "gateway", label, "down", detail=f"SSH 失敗：{_short_error(exc)}"
            )
            component["alert_message"] = f"{label} 無法以 SSH 連線：{_short_error(exc)}"
        else:
            status, detail, alert_message = health_policy.gateway_status(
                probe, now=datetime.now(timezone.utc)
            )
            component = _component(
                "gateway",
                label,
                status,
                latency_ms=(time.perf_counter() - started) * 1000,
                detail=detail,
            )
            if alert_message:
                component["alert_message"] = alert_message

    with _GatewayCache.lock:
        _GatewayCache.components = [dict(component)]
        _GatewayCache.expires_at = time.monotonic() + GATEWAY_CACHE_SECONDS
    return [component]


def cached_gateway_components() -> list[dict[str, Any]]:
    with _GatewayCache.lock:
        return [dict(c) for c in _GatewayCache.components]


def reset_gateway_cache() -> None:
    """測試用。"""
    with _GatewayCache.lock:
        _GatewayCache.components = []
        _GatewayCache.expires_at = 0.0


class _AiCache:
    lock: ClassVar[threading.Lock] = threading.Lock()
    expires_at: ClassVar[float] = 0.0
    components: ClassVar[list[dict[str, Any]]] = []


# HTTP 探測在 infrastructure；留成模組全域名稱，check_ai 經由它呼叫、測試也靠它 monkeypatch
_probe_ai = litellm_runtime.probe


def check_ai(*, use_cache: bool = True) -> list[dict[str, Any]]:
    """AI Gateway（LiteLLM）與各模型（name = ``ai_gateway``／``ai_model:<alias>``）。

    沒設定 LITELLM_RUNTIME_API_KEY 時視為未啟用（與 AI 監控頁的 runtime 快照一致）。
    """
    now = time.monotonic()
    with _AiCache.lock:
        if use_cache and now < _AiCache.expires_at:
            return [dict(c) for c in _AiCache.components]

    from app.features.ai.config import settings as ai_settings
    from app.services.monitoring import ai_metrics

    api_key = (ai_settings.litellm_runtime_api_key or "").strip()
    base_url = ai_settings.litellm_runtime_base_url.strip().rstrip("/")
    if not api_key or not base_url:
        components = [
            _component(
                health_policy.AI_GATEWAY_COMPONENT,
                health_policy.AI_GATEWAY_LABEL,
                "disabled",
                detail="not configured",
            )
        ]
    else:
        started = time.perf_counter()
        try:
            probe = _run_with_timeout(partial(_probe_ai, base_url, api_key), AI_PROBE_TIMEOUT_SECONDS)
        except Exception as exc:
            probe = {"reachable": False, "error": _short_error(exc)}
        latency_ms = (time.perf_counter() - started) * 1000
        ai_metrics.remember_models(probe.get("models") or [])
        components = []
        for item in health_policy.ai_components(probe):
            component = _component(
                item["name"],
                item["label"],
                item["status"],
                latency_ms=latency_ms
                if item["name"] == health_policy.AI_GATEWAY_COMPONENT and probe.get("reachable")
                else None,
                detail=item.get("detail"),
            )
            if item.get("alert_message"):
                component["alert_message"] = item["alert_message"]
            components.append(component)

    with _AiCache.lock:
        _AiCache.components = [dict(c) for c in components]
        _AiCache.expires_at = time.monotonic() + AI_CACHE_SECONDS
    return components


def cached_ai_components() -> list[dict[str, Any]]:
    with _AiCache.lock:
        return [dict(c) for c in _AiCache.components]


def reset_ai_cache() -> None:
    """測試用。"""
    with _AiCache.lock:
        _AiCache.components = []
        _AiCache.expires_at = 0.0


# ─── 彙總 ─────────────────────────────────────────────────────────────────


def _heartbeat_view(now: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    snap = heartbeat_service.snapshot()
    intervals = {
        loop["loop"]: loop.get("interval_seconds") for loop in snap.loops
    }
    loops = []
    for loop in snap.loops:
        loops.append({**loop, "status": health_policy.loop_status(loop, now=now)})
    tasks = []
    for task in snap.tasks:
        interval = intervals.get(task.get("loop"))
        tasks.append(
            {
                **task,
                "interval_seconds": interval,
                "status": health_policy.task_status(task, interval_seconds=interval, now=now),
            }
        )
    loops.sort(key=lambda item: str(item.get("loop")))
    tasks.sort(key=lambda item: (str(item.get("loop")), str(item.get("task"))))
    return loops, tasks, snap.source


def readiness() -> dict[str, Any]:
    """Readiness：只看核心依賴（DB、Redis），任一掛掉就是 not ready。"""
    database = check_database()
    redis = check_redis()
    checks = {
        "database": database["status"] == "ok",
        "redis": None if redis["status"] == "disabled" else redis["status"] == "ok",
    }
    ready = checks["database"] and checks["redis"] is not False
    return {"status": "ok" if ready else "fail", "checks": checks}


def collect_components() -> list[dict[str, Any]]:
    database = check_database()
    redis = check_redis()
    worker = check_worker(redis_ok=redis["status"] == "ok")
    return [
        database,
        redis,
        worker,
        *check_pve(),
        *check_gateway(),
        *check_ai(),
    ]


def collect_system_health() -> dict[str, Any]:
    now = time.time()
    components = collect_components()
    loops, tasks, source = _heartbeat_view(now)
    return {
        "status": health_policy.overall_status(components, loops, tasks),
        "generated_at": datetime.now(timezone.utc),
        "components": components,
        "loops": loops,
        "tasks": tasks,
        "heartbeat_source": source,
    }


# ─── 系統告警（排程 tick） ────────────────────────────────────────────────


@dataclass
class _AlertTickState:
    last_run_monotonic: float | None = None
    # target → 連續幾輪評估都看到這個問題
    streaks: dict[str, int] = field(default_factory=dict)


_alert_state = _AlertTickState()


def reset_alert_state() -> None:
    """測試用：清掉節流時間與連續出現計數。"""
    _alert_state.last_run_monotonic = None
    _alert_state.streaks = {}


def _confirmed(findings: list[health_policy.SystemFinding]) -> list[health_policy.SystemFinding]:
    seen = {finding.target for finding in findings}
    streaks = {
        target: _alert_state.streaks.get(target, 0) + 1 for target in seen
    }
    _alert_state.streaks = streaks
    return [f for f in findings if streaks[f.target] >= FINDING_CONFIRMATIONS]


@dataclass(frozen=True)
class _SystemAlertPayload:
    """寄信需要的純資料：從 ORM 物件取完後關閉 Session，才逐封寄 SMTP。"""

    target: str
    message: str
    created_at: datetime


def _system_alert_email_payload(alert: AlertEvent) -> _SystemAlertPayload:
    return _SystemAlertPayload(
        target=alert.target,
        message=alert.message,
        created_at=alert.created_at,
    )


def _send_system_alert_emails(
    emails: list[str], payloads: list[_SystemAlertPayload]
) -> None:
    """只用純資料寄信，不碰 Session；逐封失敗記 ERROR 並附上例外內容。"""
    from app.utils import send_email

    if payloads and emails and not settings.emails_enabled:
        logger.error(
            "Email notifications are not configured; %d system alert email(s) "
            "for %d alert(s) were not sent",
            len(emails) * len(payloads),
            len(payloads),
        )
        return
    for payload in payloads:
        subject = f"[SkyLab 系統告警] {payload.target}"
        # message 來自例外原文與上游回傳內容，target 來自連線名稱等可編輯
        # 資料：未跳脫直接放進 HTML 會被郵件軟體當成標籤解讀
        html = (
            f"<p>{html_lib.escape(payload.message)}</p>"
            f"<p>目標：{html_lib.escape(payload.target)}<br/>"
            f"時間：{payload.created_at:%Y-%m-%d %H:%M:%S %Z}</p>"
            "<p>請到「系統監控 → 系統健康」查看目前狀態。</p>"
        )
        for email in emails:
            try:
                send_email(email_to=email, subject=subject, html_content=html)
            except Exception:
                # logger.exception 附上例外內容與 traceback，否則認證失敗、
                # 連線逾時與未設定郵件無法區分
                logger.exception(
                    "Failed to send system alert email to %s for %s",
                    email,
                    payload.target,
                )


def _notify_admins(session: Session, created: list[AlertEvent]) -> None:
    from app.services.monitoring.alert_service import list_active_admin_emails

    emails = list_active_admin_emails(session)
    _send_system_alert_emails(
        emails, [_system_alert_email_payload(alert) for alert in created]
    )


def _refresh_dependency_caches() -> None:
    """刷新 AI、Gateway、PVE 三個探測的快取。

    不受 ``alerts_enabled`` 與告警檢查間隔控制：排程每 60 秒一輪，
    而各探測本身的快取（20～60 秒）會限制實際探測頻率。告警的評估
    與寫入仍由呼叫端依設定決定，不在此處理。
    """
    check_ai()
    check_gateway()
    check_pve()


@dataclass(frozen=True)
class _SystemAlertConfigSnapshot:
    """治理設定的純資料快照：讀完後關閉 Session，才去做慢速探測。"""

    alerts_enabled: bool
    alert_check_interval_seconds: int
    alert_cooldown_minutes: int
    alert_email_enabled: bool


def _system_config_snapshot(config: Any) -> _SystemAlertConfigSnapshot:
    return _SystemAlertConfigSnapshot(
        alerts_enabled=bool(getattr(config, "alerts_enabled", True)),
        alert_check_interval_seconds=int(
            getattr(config, "alert_check_interval_seconds", 60)
        ),
        alert_cooldown_minutes=int(config.alert_cooldown_minutes),
        alert_email_enabled=bool(getattr(config, "alert_email_enabled", True)),
    )


def process_system_health_alerts() -> int:
    """Scheduler tick：平台健康問題 → AlertEvent（scope=system）。回傳新建事件數。

    資料庫交易不跨慢速 I/O：第一段 Session 只讀治理設定後關閉，
    再做 PVE／Gateway／AI 探測；評估與寫入用第二段 Session，commit
    後先把收件人與信件內容取成純資料、關閉 Session，才逐封寄 SMTP。
    關閉 ``alerts_enabled`` 只停止新建告警與寄信，解除評估仍執行，
    否則關閉期間已恢復的告警會永遠停在進行中。
    """
    # 例外不在這裡吞：交給 runner 記錄，心跳才會把這個任務標成失敗
    _refresh_dependency_caches()
    with Session(engine) as session:
        config = _system_config_snapshot(
            governance_repo.get_governance_config(session=session)
        )
        now_mono = time.monotonic()
        interval = max(MIN_ALERT_INTERVAL_SECONDS, float(config.alert_check_interval_seconds))
        last_run = _alert_state.last_run_monotonic
        if last_run is not None and now_mono - last_run < interval:
            return 0
        _alert_state.last_run_monotonic = now_mono
    # Session 已關閉：探測期間不佔用資料庫連線

    now_ts = time.time()
    components = collect_components()
    loops, tasks, _source = _heartbeat_view(now_ts)
    raw_findings = health_policy.build_findings(components, loops, tasks)
    # 連續出現確認只用來「開」告警；收告警看這一輪實際有沒有問題，
    # 否則重啟後計數歸零的第一輪會把仍在發生的告警全部收掉
    findings = _confirmed(raw_findings)

    now = datetime.now(timezone.utc)
    cooldown = timedelta(minutes=config.alert_cooldown_minutes)
    created: list[AlertEvent] = []
    resolved: set[str] = set()
    emails: list[str] = []
    payloads: list[_SystemAlertPayload] = []
    with Session(engine) as session:
        open_alerts = governance_repo.get_open_system_alerts(session=session)
        recent = governance_repo.get_system_alerts_since(session=session, since=now - cooldown)
        last_created: dict[str, float] = {}
        for alert in recent:
            ts = alert.created_at.timestamp()
            if ts > last_created.get(alert.target, 0.0):
                last_created[alert.target] = ts

        decision = health_policy.evaluate_system_alerts(
            findings,
            open_targets=[a.target for a in open_alerts],
            last_created=last_created,
            cooldown_seconds=cooldown.total_seconds(),
            now=now.timestamp(),
            current_targets=[finding.target[:255] for finding in raw_findings],
        )

        # 關閉時不新建（也不寄信），但下方解除評估照常執行
        if config.alerts_enabled:
            for finding in decision.new_findings:
                event = AlertEvent(
                    scope=AlertScope.system,
                    target=finding.target[:255],
                    metric=AlertMetric.health,
                    value=finding.value,
                    threshold=finding.threshold,
                    message=finding.message,
                    created_at=now,
                )
                session.add(event)
                created.append(event)

        resolved = set(decision.resolved_targets)
        for alert in open_alerts:
            if alert.target in resolved:
                alert.resolved_at = now
                session.add(alert)

        if created or resolved:
            session.commit()
        if created:
            logger.warning(
                "System health alerts created: %s", [e.target for e in created]
            )
            if config.alert_email_enabled:
                from app.services.monitoring.alert_service import (
                    list_active_admin_emails,
                )

                emails = list_active_admin_emails(session)
                payloads = [
                    _system_alert_email_payload(event) for event in created
                ]
    # Session 已關閉：寄信期間不佔用資料庫連線
    if payloads:
        _send_system_alert_emails(emails, payloads)
    if resolved:
        logger.info("System health alerts resolved: %s", sorted(resolved))
    return len(created)


# ─── /metrics collect hook ────────────────────────────────────────────────


def _task_record_counts() -> dict[str, int]:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    with Session(engine) as session:
        active = session.exec(
            select(TaskRecord.status, func.count())
            .where(TaskRecord.status.in_([TaskRecordStatus.queued, TaskRecordStatus.running]))  # type: ignore[attr-defined]
            .group_by(TaskRecord.status)
        ).all()
        finished = session.exec(
            select(TaskRecord.status, func.count())
            .where(
                TaskRecord.status.in_([TaskRecordStatus.failed, TaskRecordStatus.succeeded]),  # type: ignore[attr-defined]
                TaskRecord.finished_at >= since,  # type: ignore[operator]
            )
            .group_by(TaskRecord.status)
        ).all()
    counts = {"queued": 0, "running": 0, "failed_24h": 0, "succeeded_24h": 0}
    for status, count in active:
        counts[str(getattr(status, "value", status))] = int(count)
    for status, count in finished:
        counts[f"{getattr(status, 'value', status)}_24h"] = int(count)
    return counts


# 上一輪 collect_metrics 設過的元件名稱：這一輪沒出現的要清掉 gauge，
# 否則移除的模型、刪除的 PVE 連線會停在上一次的值直到行程重啟。
_previous_dependency_names: set[str] = set()
# _task_record_counts 永遠回這四個狀態；查詢失敗時要把舊樣本一併清掉。
_TASK_RECORD_STATUSES = ("queued", "running", "failed_24h", "succeeded_24h")


def _remove_series(gauge: Any, *label_values: str) -> None:
    """移除一個 gauge 的 label 組合（prometheus_client 未安裝時不做事）。"""
    if not getattr(metrics, "_AVAILABLE", True) or not hasattr(gauge, "remove"):
        return
    gauge.remove(*label_values)


def _remove_dependency_series(name: str) -> None:
    _remove_series(metrics.DEPENDENCY_UP, name)
    _remove_series(metrics.DEPENDENCY_LATENCY, name)


def collect_metrics() -> None:
    """更新依賴元件、佇列與任務紀錄 gauge（在執行緒裡跑）。"""
    global _previous_dependency_names
    database = check_database()
    redis = check_redis()
    worker = check_worker(redis_ok=redis["status"] == "ok")
    seen_names: set[str] = set()
    for component in (
        database,
        redis,
        worker,
        *cached_pve_components(),
        *cached_gateway_components(),
        *cached_ai_components(),
    ):
        name = str(component["name"])
        seen_names.add(name)
        if component["status"] in ("disabled", "unknown", "pending"):
            # 狀態無法判定或功能關閉時不留舊樣本，面板要顯示無資料而非上次的值。
            _remove_dependency_series(name)
            continue
        # attention（例如憑證快到期）服務仍然可用，不算 down
        metrics.DEPENDENCY_UP.labels(component=name).set(
            1 if component["status"] in ("ok", "attention") else 0
        )
        if component.get("latency_ms") is not None:
            metrics.DEPENDENCY_LATENCY.labels(component=name).set(
                component["latency_ms"] / 1000
            )
        else:
            # down 時沒有延遲可量，不留上次正常探測的延遲。
            _remove_series(metrics.DEPENDENCY_LATENCY, name)
    for stale_name in _previous_dependency_names - seen_names:
        _remove_dependency_series(stale_name)
    _previous_dependency_names = seen_names

    queued_total: int | None = None
    client = get_sync_redis()
    if redis["status"] == "ok" and client is not None:
        try:
            queued_total = int(
                _run_redis(partial(client.zcard, QUEUE_NAME), PROBE_TIMEOUT_SECONDS) or 0
            )
        except Exception:
            logger.debug("Queue length probe failed", exc_info=True)

    counts: dict[str, int] | None = None
    if database["status"] == "ok":
        try:
            counts = _run_task_record_counts(_task_record_counts, PROBE_TIMEOUT_SECONDS)
        except Exception:
            logger.debug("Task record count failed", exc_info=True)

    if counts is None:
        for status in _TASK_RECORD_STATUSES:
            _remove_series(metrics.TASK_RECORDS, status)
    else:
        for status, count in counts.items():
            metrics.TASK_RECORDS.labels(status=status).set(count)

    if queued_total is None or counts is None:
        # 佇列長度或執行中數量查不到時，舊的積壓數字不能繼續顯示。
        _remove_series(metrics.QUEUE_JOBS, QUEUE_NAME)
    else:
        # arq 開始執行 job 時不會把它從佇列 sorted set 移除，要到完成才
        # zrem，所以 zcard 含執行中的任務；減掉 DB 記的 running 才等於
        # 等待中的數量。Retry 延後的任務已退回 queued，仍應算在積壓裡。
        waiting = max(0, queued_total - int(counts.get("running", 0) or 0))
        metrics.QUEUE_JOBS.labels(queue=QUEUE_NAME).set(waiting)


async def collect_metrics_hook() -> None:
    import asyncio

    await asyncio.to_thread(collect_metrics)


__all__ = [
    "cached_ai_components",
    "cached_gateway_components",
    "check_ai",
    "check_database",
    "check_gateway",
    "check_pve",
    "check_redis",
    "check_worker",
    "collect_components",
    "collect_metrics",
    "collect_metrics_hook",
    "collect_system_health",
    "process_system_health_alerts",
    "readiness",
    "reset_ai_cache",
    "reset_alert_state",
    "reset_gateway_cache",
]
