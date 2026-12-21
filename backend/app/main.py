import asyncio
import sys
import time
from contextlib import asynccontextmanager, suppress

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
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from app.ai.system_config import system_ai_env
from app.ai.teacher_judge.script_executor_service import shutdown_script_executor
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
from app.core.request_context import RequestContextMiddleware
from app.core.sentry import init_sentry
from app.exceptions import AppError
from app.infrastructure.ai import close_ai_clients
from app.infrastructure.ai.model_capabilities import warm_up as warm_up_ai_model
from app.infrastructure.queue import close_arq_pool, init_arq_pool
from app.infrastructure.redis import close_redis, init_redis
from app.infrastructure.worker import init_background_runner, shutdown_background_runner
from app.services.llm_gateway.relay_service import (
    close_relay_runtime,
    start_relay_runtime,
)
from app.services.monitoring import system_health_service
from app.services.network import wireguard_service
from app.services.notification import web_push_service
from app.services.resource.terminal_session_manager import terminal_session_manager
from app.services.scheduling import vm_request_schedule_service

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
    # System AI 先判斷模型能力再開始服務（最多等 30 秒；判斷不出來時 System AI fail closed）
    await warm_up_ai_model(
        system_ai_env.vllm_model_name.strip(),
        base_url=system_ai_env.vllm_base_url,
        api_key=system_ai_env.vllm_api_key,
    )
    observation_task = asyncio.create_task(_observe_runtime())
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
        await _cancel_and_wait(observation_task)
        for task in (scheduler_task, wireguard_task, push_task):
            await _cancel_and_wait(task)
        # 後端替機器保留著的 LXC 終端連線：關閉時收掉，不留著對 PVE 的連線
        await terminal_session_manager.shutdown()
        await shutdown_background_runner()
        await asyncio.to_thread(shutdown_script_executor)
        await close_ai_capacity()
        await close_relay_runtime()
        await close_ai_clients()
        await close_arq_pool()
        await close_redis()


def custom_generate_unique_id(route: APIRoute) -> str:
    return f"{route.tags[0]}-{route.name}"


init_sentry("backend")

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


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """未捕捉例外不再回 FastAPI 預設的純文字 "Internal Server Error"，統一為
    JSON＋統一錯誤句。這一層在 RequestContextMiddleware 之外（ContextVar 已
    reset），語言直接從 Accept-Language 解析。Starlette 送出回應後仍會
    re-raise，server log 與 Sentry 照常收到 traceback。"""
    lang = resolve_language(request.headers.get("accept-language"))
    return JSONResponse(
        status_code=500,
        content={"detail": translate("error.internal", lang)},
    )


@app.websocket("/ws/vnc/{vmid}")
async def websocket_vnc_proxy(
    websocket: WebSocket,
    vmid: int,
    token: str = "",
    vnc_ticket: str = "",
    vnc_port: str = "",
):
    with track_websocket("vnc"):
        await vnc_proxy(
            websocket, vmid, token=token, vnc_ticket=vnc_ticket, vnc_port=vnc_port
        )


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
