"""Regression checks for AI-specific nginx ingress limits."""

import json
from pathlib import Path

from app.ai.system_config import TeacherJudgeConfig


def test_teacher_judge_deadlines_leave_time_for_response_delivery() -> None:
    root = Path(__file__).parents[2]
    policy = json.loads(
        (root / "backend/config/system-ai.json").read_text(encoding="utf-8")
    )["teacher_judge"]
    assert policy["vllm"]["timeout"] == 120
    assert policy["request_timeout_seconds"] == 570
    assert TeacherJudgeConfig().request_timeout_seconds == 570
    config = (root / "nginx/default.conf.template").read_text(encoding="utf-8")
    location = (
        "location ~ ^/api/v1/teaching-classes/[^/]+/judge/sessions/[^/]+/messages$ {"
    )
    block = config.split(location, 1)[1].split("}", 1)[0]
    assert "proxy_read_timeout 610s;" in block
    assert "proxy_send_timeout 610s;" in block
    assert "proxy_pass http://backend_pool;" in block
    generic = config.split("location /api/ {", 1)[1].split("}", 1)[0]
    assert "proxy_read_timeout 130s;" in generic


def test_ai_routes_apply_limits_with_and_without_trailing_slash() -> None:
    config = (Path(__file__).parents[2] / "nginx" / "default.conf.template").read_text(
        encoding="utf-8"
    )

    # ai-proxy 要等得比後端整筆時限（排隊 + 生成 + 5 秒）久；ai-api 管理端點不變。
    # ai-proxy 的 16m 是天花板，AI_API_MAX_REQUEST_BODY_BYTES 才調得動實際上限
    expected = {
        "location = /api/v1/ai-api {": ("client_max_body_size 16k;", "130s"),
        "location ^~ /api/v1/ai-api/ {": ("client_max_body_size 16k;", "130s"),
        "location = /api/v1/ai-proxy {": ("client_max_body_size 16m;", "250s"),
        "location ^~ /api/v1/ai-proxy/ {": ("client_max_body_size 16m;", "250s"),
    }
    for location, (body_limit, timeout) in expected.items():
        block = config.split(location, 1)[1].split("}", 1)[0]
        assert body_limit in block
        assert "client_body_timeout 10s;" in block
        assert f"proxy_read_timeout {timeout};" in block
        assert f"proxy_send_timeout {timeout};" in block
        assert "proxy_pass http://backend_pool;" in block


def test_ai_proxy_silent_gaps_fit_inside_the_nginx_timeout() -> None:
    """nginx 看的是兩次收到資料的間隔，不是整筆時間。

    放行前最長沉默是排隊時限；放行後最長沉默是開始保活前的 30 秒，之後每
    15 秒有保活資料。整筆時限（含 30 分鐘生成）因此可以遠大於 nginx 時限。
    """
    from app.services.llm_gateway import relay_service as relay

    config = (Path(__file__).parents[2] / "nginx" / "default.conf.template").read_text(
        encoding="utf-8"
    )
    block = config.split("location ^~ /api/v1/ai-proxy/ {", 1)[1].split("}", 1)[0]
    nginx_timeout = int(block.split("proxy_read_timeout ", 1)[1].split("s;", 1)[0])
    assert (
        relay.AI_PROXY_QUEUE_TIMEOUT_SECONDS + relay.AI_PROXY_KEEPALIVE_AFTER_SECONDS
        < nginx_timeout
    )
    assert relay.AI_PROXY_KEEPALIVE_INTERVAL_SECONDS < nginx_timeout
    assert (
        relay.AI_PROXY_QUEUE_TIMEOUT_SECONDS
        + relay.AI_PROXY_GENERATION_TIMEOUT_SECONDS
        + 5
        <= relay.AI_PROXY_REQUEST_TIMEOUT_SECONDS
    )
    assert (relay.AI_PROXY_QUEUE_TIMEOUT_SECONDS, nginx_timeout) == (120.0, 250)
    assert relay.AI_PROXY_GENERATION_TIMEOUT_SECONDS == 1800.0


def test_litellm_outlasts_the_relay_and_never_regenerates() -> None:
    import yaml

    from app.services.llm_gateway import relay_service as relay

    config = yaml.safe_load(
        (
            Path(__file__).parents[2]
            / "vllm-service"
            / "litellm"
            / "config.template.yaml"
        ).read_text(encoding="utf-8")
    )
    generation = relay.AI_PROXY_GENERATION_TIMEOUT_SECONDS
    assert config["router_settings"]["timeout"] > generation
    assert config["litellm_settings"]["request_timeout"] > generation
    assert config["router_settings"]["num_retries"] == 0
    assert relay.AI_PROXY_UPSTREAM_TIMEOUT.read > generation


def _api_timeout_upper_limit(model) -> int:
    for constraint in model.model_fields["api_timeout"].metadata:
        le = getattr(constraint, "le", None)
        if le is not None:
            return le
    raise AssertionError(f"{model.__name__}.api_timeout has no upper limit")


def test_setup_proxmox_location_outlasts_frontend_wait() -> None:
    from app.schemas.setup import SetupProxmoxCreate, SetupProxmoxTestRequest

    root = Path(__file__).parents[2]
    config = (root / "nginx" / "default.conf.template").read_text(encoding="utf-8")
    location = "location ~ ^/api/v1/setup/proxmox(/test)?$ {"
    assert config.index(location) < config.index("location /api/ {")
    block = config.split(location, 1)[1].split("}", 1)[0]
    assert "client_max_body_size 2m;" in block
    assert "proxy_pass http://backend_pool;" in block
    assert "proxy_read_timeout 640s;" in block
    assert "proxy_send_timeout 640s;" in block
    generic = config.split("location /api/ {", 1)[1].split("}", 1)[0]
    assert "proxy_read_timeout 130s;" in generic
    assert "proxy_send_timeout 130s;" in generic

    nginx_timeout = int(block.split("proxy_read_timeout ", 1)[1].split("s;", 1)[0])
    assert nginx_timeout == 640
    # setup.js 的 proxmoxTimeoutMs：Math.max(90_000, apiTimeout * 2000 + 30_000)
    setup_js = (root / "frontend" / "src" / "services" / "setup.js").read_text(
        encoding="utf-8"
    )
    assert "apiTimeout * 2000 + 30_000" in setup_js
    api_timeout_max = max(
        _api_timeout_upper_limit(SetupProxmoxTestRequest),
        _api_timeout_upper_limit(SetupProxmoxCreate),
    )
    frontend_max_wait = max(90, api_timeout_max * 2 + 30)
    assert nginx_timeout > frontend_max_wait
