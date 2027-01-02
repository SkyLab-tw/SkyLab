import asyncio
import logging
import math
import sys
import time
from collections.abc import Awaitable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone

# uvicorn 0.36+ 使用 loop_factory 參數直接建立 event loop，繞過 asyncio policy。
# 其 asyncio_loop_factory 在 Windows 單 worker 模式下固定回傳 ProactorEventLoop，
# 導致 WebSocket 空閒時觸發 WinError 121（IOCP 信號逾時）。
# 解法：在 uvicorn 載入 app 之前 patch 其 loop factory，強制回傳 SelectorEventLoop。
if sys.platform == "win32":
    import uvicorn.loops.asyncio as _uvicorn_asyncio_loop

    def _win_selector_factory(
        use_subprocess: bool = False,
    ) -> type[asyncio.SelectorEventLoop]:
        return asyncio.SelectorEventLoop

    _uvicorn_asyncio_loop.asyncio_loop_factory = _win_selector_factory
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from app.ai.system_config import system_ai_env
from app.ai.teacher_judge.script_executor_service import (
    STARTUP_STALE_RUN_HOURS,
    reap_orphaned_script_runs_on_startup,
    shutdown_script_executor,
)
from app.api.ai_capacity import (
    AIIngressMiddleware,
    close_ai_capacity,
    start_ai_capacity,
)
from app.api.deps.turnstile import TURNSTILE_HEADER
from app.api.main import api_router
from app.api.prometheus_sd import gateway_targets_endpoint
from app.api.websocket import vnc_proxy
from app.api.websocket.classroom import (
    classroom_presence_proxy,
    classroom_watch_proxy,
)
from app.api.websocket.jobs import jobs_ws_proxy
from app.api.websocket.terminal import terminal_proxy
from app.core import metrics
from app.core.config import settings
from app.core.db import engine
from app.core.i18n import resolve_language, t, translate
from app.core.logging import configure_logging
from app.core.metrics import (
    PrometheusMiddleware,
    metrics_endpoint,
    register_collect_hook,
    track_websocket,
)
from app.core.request_body_limit import RequestBodyLimitMiddleware
from app.core.request_context import RequestContextMiddleware
from app.core.sentry import init_sentry
from app.exceptions import AppError
from app.infrastructure.ai import close_ai_clients
from app.infrastructure.ai.model_capabilities import warm_up as warm_up_ai_model
from app.infrastructure.queue import close_arq_pool, init_arq_pool
from app.infrastructure.redis import close_redis, init_redis
from app.infrastructure.worker import init_background_runner, shutdown_background_runner
from app.infrastructure.ws_shared_deflate import install_shared_deflate
from app.services.llm_gateway.relay_service import (
    close_relay_runtime,
    start_relay_runtime,
)
from app.services.monitoring import system_health_service
from app.services.network import wireguard_service
from app.services.notification import web_push_service
from app.services.resource.terminal_session_manager import terminal_session_manager
from app.services.scheduling import vm_request_schedule_service

logger = logging.getLogger(__name__)

_SECURITY_HEADERS: list[tuple[str, str]] = [
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("X-XSS-Protection", "1; mode=block"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Permissions-Policy", "geolocation=(), microphone=(), camera=()"),
    (
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "connect-src 'self' wss: https:; "
        "frame-ancestors 'none'",
    ),
]


class SecurityHeadersMiddleware:
    """Pure ASGI middleware — adds security headers to HTTP responses only.

    Unlike BaseHTTPMiddleware this does NOT interfere with WebSocket connections.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    # Paths that serve Swagger / ReDoc UI and need relaxed CSP
    _DOCS_PREFIXES = ("/docs", "/redoc")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Only inject headers for HTTP; let WebSocket pass through untouched.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        is_docs = any(path.startswith(p) for p in self._DOCS_PREFIXES)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                for name, value in _SECURITY_HEADERS:
                    # Skip CSP and X-Frame-Options for docs pages so Swagger UI loads
                    if is_docs and name in (
                        "Content-Security-Policy",
                        "X-Frame-Options",
                    ):
                        continue
                    headers.append((name.lower().encode(), value.encode()))
                if settings.ENVIRONMENT == "production":
                    headers.append(
                        (
                            b"strict-transport-security",
                            b"max-age=31536000; includeSubDomains",
                        )
                    )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def _cancel_and_wait(task: asyncio.Task[None] | None) -> None:
    """關機時取消背景迴圈並等它收尾；CancelledError 是預期結果。"""
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await asyncio.gather(task)


async def _run_shutdown_step(name: str, step: Awaitable[None]) -> None:
    """收尾步驟各自獨立：一步失敗記 ERROR，但不擋住後面的步驟。"""
    try:
        await step
    except Exception:
        logger.exception("Shutdown step %s failed", name)


async def _shutdown_script_executor() -> None:
    """用專屬執行緒池關掉腳本執行器，不依賴 loop 的預設執行緒池。

    背景任務的收尾會把裝進 loop 的預設執行緒池關掉，之後再用
    ``asyncio.to_thread`` 會拋 ``RuntimeError: cannot schedule new
    futures after shutdown``，所以這一步自備一組池。
    """
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skylab-shutdown")
    try:
        await asyncio.get_running_loop().run_in_executor(
            executor, shutdown_script_executor
        )
    finally:
        executor.shutdown(wait=True)


async def _delayed_startup_reap(process_started_at: datetime) -> None:
    """啟動後過了 STARTUP_STALE_RUN_HOURS 再補跑一次啟動回收。

    行程被強制終止後幾十秒就重啟時，剛被打斷的 run 還不到門檻，
    第一次回收收不到；補跑只處理 ``updated_at`` 早於
    ``process_started_at`` 的 run，不誤收這個行程自己排隊或執行中的
    run。關閉時取消這項工作是預期的，CancelledError 直接往上拋。
    """
    await asyncio.sleep(STARTUP_STALE_RUN_HOURS * 3600)
    try:
        await asyncio.to_thread(
            reap_orphaned_script_runs_on_startup,
            process_started_at=process_started_at,
        )
    except Exception:
        logger.exception("Delayed startup reap of orphaned script runs failed")


async def _observe_runtime() -> None:
    import anyio

    from app.services.llm_gateway.usage_writer import get_usage_writer

    while True:
        expected = time.monotonic() + 1.0
        await asyncio.sleep(1.0)
        metrics.EVENT_LOOP_LAG.set(max(0.0, time.monotonic() - expected))
        statistics = anyio.to_thread.current_default_thread_limiter().statistics()
        metrics.AUTH_WORKERS.labels(state="borrowed").set(statistics.borrowed_tokens)
        metrics.AUTH_WORKERS.labels(state="waiting").set(statistics.tasks_waiting)
        metrics.AUTH_WORKERS.labels(state="total").set(statistics.total_tokens)
        metrics.DB_CHECKED_OUT.set(engine.pool.checkedout())
        writer = get_usage_writer()
        with writer.lock:
            writer._update()


@asynccontextmanager
async def lifespan(app: FastAPI):
    start_ai_capacity()
    start_relay_runtime()
    configure_logging(
        level=settings.LOG_LEVEL,
        json_output=settings.LOG_JSON,
        log_dir=settings.LOG_DIR,
        file_enabled=settings.LOG_FILE_ENABLED,
    )
    # 非 local 環境啟用 Redis 卻連不上時，init_redis 會丟例外讓啟動直接失敗：
    # 限流與 JWT 撤銷名單只存在 Redis，帶著「保護已失效」的狀態上線更危險。
    await init_redis()
    await init_arq_pool()
    init_background_runner()
    process_started_at = datetime.now(timezone.utc)
    # 上一個行程被硬殺時留下的 pending／running run 要在這裡收尾，
    # 否則要等排程的 2 小時回收，期間同一個檢查會一直回 409。
    # 失敗只記 ERROR 不擋啟動：回收本身的查詢失敗時排程還會再跑。
    # 剛被打斷、還不到門檻的 run 由啟動後過了門檻的延遲補跑收尾，
    # 只處理 updated_at 早於 process_started_at 的 run。
    try:
        await asyncio.to_thread(
            reap_orphaned_script_runs_on_startup,
            process_started_at=process_started_at,
        )
    except Exception:
        logger.exception("Startup reap of orphaned script runs failed")
    # System AI 先判斷模型能力再開始服務（最多等 30 秒；判斷不出來時 System AI fail closed）
    await warm_up_ai_model(
        system_ai_env.vllm_model_name.strip(),
        base_url=system_ai_env.vllm_base_url,
        api_key=system_ai_env.vllm_api_key,
    )
    observation_task = asyncio.create_task(_observe_runtime())
    delayed_startup_reap_task = asyncio.create_task(
        _delayed_startup_reap(process_started_at)
    )
    stop_event = asyncio.Event()
    scheduler_task: asyncio.Task[None] | None = None
    wireguard_task: asyncio.Task[None] | None = None
    push_task: asyncio.Task[None] | None = None
    if settings.SCHEDULER_ENABLED:
        scheduler_task = asyncio.create_task(
            vm_request_schedule_service.run_scheduler(stop_event)
        )
        # Web Push 走自己的短週期迴圈：任務結束後幾秒內就要推到關掉分頁的使用者，
        # 不跟 60 秒一輪的主排程綁在一起
        push_task = asyncio.create_task(web_push_service.run_push_notifier(stop_event))
    if settings.WIREGUARD_RECONCILE_ENABLED:
        wireguard_task = asyncio.create_task(
            wireguard_service.run_reconciler(stop_event)
        )
    try:
        yield
    finally:
        stop_event.set()
        await _run_shutdown_step(
            "cancel delayed startup reap",
            _cancel_and_wait(delayed_startup_reap_task),
        )
        await _run_shutdown_step(
            "cancel observation task", _cancel_and_wait(observation_task)
        )
        for task in (scheduler_task, wireguard_task, push_task):
            await _run_shutdown_step("cancel background loop", _cancel_and_wait(task))
        # 後端替機器保留著的 LXC 終端連線：關閉時收掉，不留著對 PVE 的連線
        await _run_shutdown_step(
            "terminal sessions", terminal_session_manager.shutdown()
        )
        await _run_shutdown_step("background runner", shutdown_background_runner())
        await _run_shutdown_step("script executor", _shutdown_script_executor())
        await _run_shutdown_step("ai capacity", close_ai_capacity())
        await _run_shutdown_step("relay runtime", close_relay_runtime())
        await _run_shutdown_step("ai clients", close_ai_clients())
        await _run_shutdown_step("arq pool", close_arq_pool())
        await _run_shutdown_step("redis", close_redis())


def custom_generate_unique_id(route: APIRoute) -> str:
    return f"{route.tags[0]}-{route.name}"


init_sentry("backend")

# 教室觀看廣播給全班的畫面只壓縮一次；要在 uvicorn 開始收連線之前換好
install_shared_deflate()

# 正式環境不對外掛 /docs、/redoc、openapi.json：schema 等於把所有端點、參數
# 與權限缺口攤開給未登入的人看。nginx 不知道 ENVIRONMENT，所以在這裡關。
_docs_enabled = settings.ENVIRONMENT != "production"

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json" if _docs_enabled else None,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    generate_unique_id_function=custom_generate_unique_id,
    lifespan=lifespan,
)

# 後加的在外層。body 上限放最內層：它在路由讀 body 時丟 413，要靠外層先備好語言、
# request id，並把 413 算進指標；外層各層都不讀 body，放在裡面不會漏擋。
app.add_middleware(RequestBodyLimitMiddleware)
app.add_middleware(AIIngressMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(PrometheusMiddleware)
app.add_middleware(RequestContextMiddleware)

if settings.all_cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.all_cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        # X-Turnstile-Token：登入／註冊的 Cloudflare 機器人驗證 token
        allow_headers=["Content-Type", "Authorization", TURNSTILE_HEADER],
        expose_headers=["Content-Disposition"],
    )

app.include_router(api_router, prefix=settings.API_V1_STR)
app.add_route("/metrics", metrics_endpoint, methods=["GET"])
# Prometheus http_sd：Gateway 上 node／nginx exporter 的位址（依閘道頁的連線設定）
app.add_route("/metrics/gateway-targets", gateway_targets_endpoint, methods=["GET"])
# 抓取當下才更新的 gauge：DB／Redis 是否可用、arq 佇列長度、任務紀錄統計
register_collect_hook(system_health_service.collect_metrics_hook)


# 422 的 detail 仍維持 FastAPI 預設的陣列格式（前端取 detail[0].msg），
# 但 msg 改成依 Accept-Language 翻譯、並帶上欄位名。自訂驗證器丟出的
# ValueError 原文已經翻好（schemas 裡用 t()），只取 ctx.error、去掉
# Pydantic 加的 "Value error, " 前綴；ctx 內可能有例外物件，不可直接
# 序列化回傳。
_VALIDATION_SOURCE_SEGMENTS = frozenset({"body", "query", "path", "header", "cookie"})

# kind -> (語系鍵, ctx 裡的界線值鍵, 模板參數名)
_VALIDATION_BOUND_KEYS: dict[str, tuple[str, str, str]] = {
    "string_too_short": ("validation.string_too_short", "min_length", "min"),
    "string_too_long": ("validation.string_too_long", "max_length", "max"),
    "too_short": ("validation.too_short", "min_length", "min"),
    "too_long": ("validation.too_long", "max_length", "max"),
    "greater_than": ("validation.greater_than", "gt", "gt"),
    "greater_than_equal": ("validation.greater_than_equal", "ge", "ge"),
    "less_than": ("validation.less_than", "lt", "lt"),
    "less_than_equal": ("validation.less_than_equal", "le", "le"),
    "multiple_of": ("validation.multiple_of", "multiple_of", "multiple_of"),
}


def _validation_field(loc: object) -> str | None:
    """從 loc 取最具體的欄位名；只有來源段（body/query…）時沒有欄位名。"""
    if not isinstance(loc, (list, tuple)):
        return None
    segments = list(loc)
    if (
        segments
        and isinstance(segments[0], str)
        and segments[0] in _VALIDATION_SOURCE_SEGMENTS
    ):
        segments = segments[1:]
    for segment in reversed(segments):
        if isinstance(segment, str) and segment:
            return segment
    return None


def _json_safe_validation_value(value: object) -> object:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, float) and not math.isfinite(value):
        # JSONResponse 用 allow_nan=False 序列化，NaN／Infinity 會讓 422 變成 500
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, dict):
        return {key: _json_safe_validation_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_validation_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    # UploadFile 等無法序列化的物件：只留檔名（若有），不要展開物件內部欄位
    filename = getattr(value, "filename", None)
    if isinstance(filename, str) and filename:
        return filename
    return None


def _strip_value_error_prefix(msg: str) -> str:
    for prefix in ("Value error, ", "Value error: "):
        if msg.startswith(prefix):
            return msg[len(prefix) :]
    return msg


def _localized_validation_message(error: dict, lang: str) -> str:
    kind = str(error.get("type") or "")
    raw_msg = error.get("msg")
    msg = raw_msg if isinstance(raw_msg, str) else ""
    raw_ctx = error.get("ctx")
    ctx: dict = raw_ctx if isinstance(raw_ctx, dict) else {}

    if kind in {"value_error", "value_error_any", "value_error_loc", "assertion_error"}:
        original = ctx.get("error")
        if original is not None:
            text = str(original)
            if text:
                return text
        # 自訂驗證器的訊息會帶 "Value error, " 前綴（ctx 被拿掉時靠這個辨識）；
        # 沒有 ctx["error"] 也沒有前綴的是函式庫內建規則（例如 EmailStr 的
        # ctx 只有 reason），不可把英文原文回傳，改走下方的翻譯。
        if msg.startswith(("Value error, ", "Value error: ")):
            stripped = _strip_value_error_prefix(msg)
            if stripped:
                return stripped
    elif kind == "json_invalid":
        return translate("validation.json_invalid", lang)

    field = _validation_field(error.get("loc"))
    if (
        kind in {"value_error", "value_error_any", "value_error_loc", "assertion_error"}
        and field is not None
        and msg.startswith("value is not a valid email address")
    ):
        return translate("validation.email", lang, field=field)
    if kind == "missing" and field is not None:
        return translate("validation.missing", lang, field=field)
    bound = _VALIDATION_BOUND_KEYS.get(kind)
    if bound is not None and field is not None:
        key, ctx_key, param = bound
        if ctx_key in ctx:
            return translate(key, lang, field=field, **{param: ctx[ctx_key]})
    if field is not None:
        return translate("validation.invalid", lang, field=field)
    return translate("validation.invalid_request", lang)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.message},
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """未知路徑等框架自己丟的 404 預設 detail 是英文 "Not Found"，換成多語統一訊息；
    各路由自帶 detail 的 HTTPException 照原樣回傳。"""
    detail = exc.detail
    if exc.status_code == 404 and detail == "Not Found":
        detail = t("error.not_found")
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def request_validation_handler(request: Request, exc: RequestValidationError):
    """Pydantic 驗證失敗的 422：detail 仍是陣列，但 msg 多語化並帶欄位名。

    語言直接從 Accept-Language 解析，不依賴 ContextVar 的生命週期。ctx
    不回傳：裡面可能裝著驗證器丟出的例外物件，無法序列化。
    """
    lang = resolve_language(request.headers.get("accept-language"))
    detail: list[dict[str, object]] = []
    for error in exc.errors():
        if not isinstance(error, dict):
            detail.append(
                {"loc": [], "msg": translate("validation.invalid_request", lang)}
            )
            continue
        sanitized: dict[str, object] = {}
        for key, value in error.items():
            if key == "ctx":
                continue
            if key == "input":
                value = _json_safe_validation_value(value)
            sanitized[key] = value
        sanitized["msg"] = _localized_validation_message(error, lang)
        detail.append(sanitized)
    if not detail:
        detail.append(
            {
                "loc": [],
                "msg": translate("validation.invalid_request", lang),
                "type": "invalid",
            }
        )
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """未捕捉例外不再回 FastAPI 預設的純文字 "Internal Server Error"，統一為
    JSON＋統一錯誤句。這一層在 RequestContextMiddleware 之外（ContextVar 已
    reset），語言直接從 Accept-Language 解析；request_id 則從 middleware
    留在 scope["state"] 的值取回，補上一般回應才有的 X-Request-ID 標頭，
    讓 500 也能和 nginx access log、後端日誌對上。Starlette 送出回應後仍會
    re-raise，server log 與 Sentry 照常收到 traceback。"""
    lang = resolve_language(request.headers.get("accept-language"))
    headers: dict[str, str] | None = None
    state = request.scope.get("state")
    if isinstance(state, dict):
        request_id = state.get("request_id")
        if isinstance(request_id, str) and request_id:
            headers = {"X-Request-ID": request_id}
    return JSONResponse(
        status_code=500,
        content={"detail": translate("error.internal", lang)},
        headers=headers,
    )


@app.websocket("/ws/vnc/{vmid}")
async def websocket_vnc_proxy(
    websocket: WebSocket,
    vmid: int,
    token: str = "",
    vnc_ticket: str = "",
):
    # 舊版前端還會帶 vnc_port：忽略不用，port 只認後端申請票證時記下的
    with track_websocket("vnc"):
        await vnc_proxy(websocket, vmid, token=token, vnc_ticket=vnc_ticket)


@app.websocket("/ws/terminal/{vmid}")
async def websocket_terminal_proxy(
    websocket: WebSocket, vmid: int, token: str = "", events: bool = False
):
    with track_websocket("terminal"):
        await terminal_proxy(websocket, vmid, token=token, events=events)


@app.websocket("/ws/jobs")
async def websocket_jobs_proxy(websocket: WebSocket, token: str = ""):
    with track_websocket("jobs"):
        await jobs_ws_proxy(websocket, token=token)


@app.websocket("/ws/classroom")
async def websocket_classroom_presence(websocket: WebSocket, token: str = ""):
    with track_websocket("classroom"):
        await classroom_presence_proxy(websocket, token=token)


@app.websocket("/ws/classroom/{session_id}/watch")
async def websocket_classroom_watch(
    websocket: WebSocket, session_id: str, token: str = ""
):
    with track_websocket("classroom_watch"):
        await classroom_watch_proxy(websocket, session_id, token=token)
