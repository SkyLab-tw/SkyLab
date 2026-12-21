"""System AI 模型能力判斷：判斷完就固定，不寫任何針對單一模型的設定。

順序固定、逐欄位決定：

1. ``/v1/model/info`` 找到 ``model_name`` 逐字等於模型 ID 的那一筆；端點正常卻
   沒有這個模型就 fail closed。
2. ``model_info`` 決定得了的部分直接用（路由、推理寫法、tools／json 支援、上游模型）。
3. 路由或推理寫法還決定不了：讀生成檔 ``backend/config/model-capabilities.json``，
   紀錄存在、上游模型與路由參數的鍵都沒變就直接用。
4. 否則跑 probe（非思考模型 1 次、思考模型 2 次，遇到 400 才多送），結果寫進生成檔。
5. 全部失敗就 fail closed；同一個模型失敗後 60 秒內不重試。

``python -m app.infrastructure.ai.model_capabilities --probe`` 用同一份程式手動判斷
目前設定的模型，印出每一步的結果。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

CAPABILITIES_FILE = (
    Path(__file__).resolve().parents[3] / "config" / "model-capabilities.json"
)
RETRY_SECONDS = 60.0
PROBE_MAX_TOKENS = 64
MAX_PROBE_REQUESTS = 10
REQUEST_TIMEOUT_SECONDS = 30.0
LOCK_TIMEOUT_SECONDS = 10.0
LOCK_STALE_SECONDS = 30.0
SAMPLING_KEYS = (
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
)
# 關推理時同時帶兩種慣例，一個請求涵蓋 Qwen、Gemma、OpenAI、LiteLLM 的寫法
OFF_WIRE: dict[str, Any] = {
    "reasoning_effort": "none",
    "chat_template_kwargs": {"enable_thinking": False},
}
THINKING_LEVEL = "low"
_EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")
_FALLBACK_LEVELS = ("minimal", "medium", "high")

Route = Literal["thinking", "non_thinking"]
# 測試換成離線的 transport；正式環境是 None（真的連線）
_default_transport: httpx.AsyncBaseTransport | None = None


class ModelCapabilityError(RuntimeError):
    """模型能力判斷不出來；System AI 對這個模型 fail closed。"""


class ModelCapabilities(BaseModel):
    """一個模型判斷完的能力，也是生成檔裡每個模型的紀錄。"""

    model_config = ConfigDict(extra="ignore", frozen=True)

    route: Route
    # 這條路由實際送出的推理參數寫法（思考路由：要求 low 時的寫法）
    wire: dict[str, Any]
    drop_params: tuple[str, ...] = ()
    supports_tools: bool = True
    supports_json_schema: bool = True
    upstream_model: str | None = None
    source: dict[str, str] = Field(default_factory=dict)
    resolved_at: str = ""
    route_keys_hash: str = ""

    @property
    def can_disable_reasoning(self) -> bool:
        return self.route == "non_thinking"

    def wire_for(self, level: str) -> dict[str, Any]:
        """要求某個推理等級時要送的推理參數；做不到（關不掉推理）就丟錯。"""
        if self.route == "thinking":
            if level == "none":
                raise ModelCapabilityError("cannot disable reasoning")
            return (
                self.wire if level == THINKING_LEVEL else _with_level(self.wire, level)
            )
        if not self.wire or level == "none":
            return self.wire  # 沒有推理的模型什麼都不送
        return _with_level(self.wire, level, enable=True)

    def reasons_at(self, level: str) -> bool:
        return self.route == "thinking" or (bool(self.wire) and level != "none")


def _with_level(
    wire: dict[str, Any], level: str, *, enable: bool = False
) -> dict[str, Any]:
    result = dict(wire)
    if "reasoning_effort" in result:
        result["reasoning_effort"] = level
    template = dict(result.get("chat_template_kwargs") or {})
    if "reasoning_effort" in template:
        template["reasoning_effort"] = level
    if enable and "enable_thinking" in template:
        template["enable_thinking"] = True
    if template:
        result["chat_template_kwargs"] = template
    return result


@dataclass(frozen=True)
class ProbeSpec:
    """probe 用的兩組路由取樣參數；鍵改了就要重新 probe。"""

    non_thinking: dict[str, Any]
    thinking: dict[str, Any]

    @property
    def route_keys_hash(self) -> str:
        keys = {
            "non_thinking": sorted(self.non_thinking),
            "thinking": sorted(self.thinking),
        }
        return hashlib.sha256(json.dumps(keys).encode()).hexdigest()[:16]


@dataclass
class ResolveReport:
    """一次判斷的過程，CLI 印出來、錯誤訊息引用。"""

    model: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    inference_requests: int = 0
    capabilities: ModelCapabilities | None = None


# ------------------------------------------------------------- model_info


@dataclass
class _Partial:
    route: Route | None = None
    wire: dict[str, Any] | None = None
    supports_tools: bool = True
    supports_json_schema: bool = True
    upstream_model: str | None = None
    source: dict[str, str] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.route is not None and self.wire is not None


def _lowest_level(levels: Any) -> str | None:
    if not isinstance(levels, list):
        return None
    known = [level for level in _EFFORT_ORDER if level in levels]
    return known[0] if known else None


def decide_from_model_info(entry: dict[str, Any] | None) -> _Partial:
    """``/v1/model/info`` 一筆紀錄能決定的部分；``null`` 的欄位留給 probe。"""
    partial = _Partial(
        source={"supports_tools": "default", "supports_json_schema": "default"}
    )
    if entry is None:
        return partial
    info = entry.get("model_info") if isinstance(entry.get("model_info"), dict) else {}
    params = entry.get("litellm_params")
    if isinstance(params, dict) and isinstance(params.get("model"), str):
        partial.upstream_model = params["model"]
        partial.source["upstream_model"] = "model_info"
    for attr, key in (
        ("supports_tools", "supports_function_calling"),
        ("supports_json_schema", "supports_response_schema"),
    ):
        if isinstance(info.get(key), bool):
            setattr(partial, attr, info[key])
            partial.source[attr] = "model_info"

    def decided(route: Route, wire: dict[str, Any] | None) -> _Partial:
        partial.route = route
        partial.source["route"] = "model_info"
        if wire is not None:
            partial.wire = wire
            partial.source["wire"] = "model_info"
        return partial

    if info.get("supports_reasoning") is False:
        return decided("non_thinking", {})
    if info.get("supports_none_reasoning_effort") is True:
        return decided("non_thinking", {"reasoning_effort": "none"})
    if info.get("supports_none_reasoning_effort") is False:
        level = None
        if info.get("supports_low_reasoning_effort") is True:
            level = "low"
        else:
            level = _lowest_level(info.get("reasoning_effort_levels"))
            if level is None and info.get("supports_minimal_reasoning_effort") is True:
                level = "minimal"
        return decided("thinking", {"reasoning_effort": level} if level else None)
    return partial


# ----------------------------------------------------------- generated file


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """跨 process 的寫檔鎖（O_EXCL 鎖檔）；持有過久的舊鎖視為殘留。"""
    lock = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - lock.stat().st_mtime > LOCK_STALE_SECONDS:
                    lock.unlink()
                    continue
            if time.monotonic() > deadline:
                raise ModelCapabilityError(
                    f"timed out waiting for {lock.name}"
                ) from None
            time.sleep(0.02)
    try:
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            lock.unlink()


def _read_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable %s: %s", path.name, exc)
        return {}
    models = data.get("models") if isinstance(data, dict) else None
    return models if isinstance(models, dict) else {}


def read_record(model: str, path: Path | None = None) -> ModelCapabilities | None:
    raw = _read_file(path or CAPABILITIES_FILE).get(model)
    if not isinstance(raw, dict):
        return None
    try:
        return ModelCapabilities.model_validate(raw)
    except ValueError as exc:
        logger.warning("Ignoring invalid capability record for %s: %s", model, exc)
        return None


def read_records(path: Path | None = None) -> dict[str, ModelCapabilities]:
    """生成檔裡所有讀得懂的紀錄（離線檢查用，不送任何請求）。"""
    records: dict[str, ModelCapabilities] = {}
    for model in _read_file(path or CAPABILITIES_FILE):
        record = read_record(model, path)
        if record is not None:
            records[model] = record
    return records


def write_record(
    model: str, capabilities: ModelCapabilities, path: Path | None = None
) -> None:
    """先寫暫存檔再 ``os.replace``；讀改寫整段在鎖裡，其他模型的紀錄不會被蓋掉。"""
    target = path or CAPABILITIES_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(target):
        models = _read_file(target)
        models[model] = capabilities.model_dump(mode="json")
        fd, temp = tempfile.mkstemp(
            dir=target.parent, prefix=target.name, suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"schema_version": 1, "models": models},
                    handle,
                    ensure_ascii=False,
                    indent=2,
                )
                handle.write("\n")
            os.replace(temp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise


# ------------------------------------------------------------------ probe


def _reasoning_signal(body: dict[str, Any]) -> tuple[bool | None, int | None]:
    """(有沒有推理, 推理 token 數)；判斷不出來回 (None, ...)。"""
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    details = usage.get("completion_tokens_details")
    tokens = details.get("reasoning_tokens") if isinstance(details, dict) else None
    tokens = tokens if type(tokens) is int else None
    choices = body.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else {}
    message = choice.get("message") if isinstance(choice, dict) else {}
    message = message if isinstance(message, dict) else {}
    content = message.get("content") if isinstance(message.get("content"), str) else ""
    reasoning_text = message.get("reasoning_content") or message.get("reasoning")
    if (tokens or 0) > 0 or reasoning_text or "<think>" in content:
        return True, tokens
    if choice.get("finish_reason") == "stop" and content.strip():
        return False, tokens
    return None, tokens


def _error_text(response: httpx.Response) -> str:
    try:
        return json.dumps(response.json(), ensure_ascii=False)[:500]
    except ValueError:
        return response.text[:500]


class _Prober:
    def __init__(
        self, client: httpx.AsyncClient, model: str, report: ResolveReport
    ) -> None:
        self._client = client
        self._model = model
        self._report = report

    async def send(
        self,
        step: str,
        reasoning: dict[str, Any],
        sampling: dict[str, Any],
        drop: tuple[str, ...],
    ) -> tuple[int, bool | None, str]:
        if self._report.inference_requests >= MAX_PROBE_REQUESTS:
            raise ModelCapabilityError(
                f"probe stopped after {MAX_PROBE_REQUESTS} requests"
            )
        self._report.inference_requests += 1
        payload = {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    # 一次性的隨機字串避開閘道的請求快取
                    "content": f"Reply with exactly OK. [{secrets.token_hex(8)}]",
                }
            ],
            "max_tokens": PROBE_MAX_TOKENS,
            "stream": False,
            **{key: value for key, value in sampling.items() if key not in drop},
            **reasoning,
        }
        try:
            response = await self._client.post("/chat/completions", json=payload)
        except httpx.HTTPError as exc:
            self._report.steps.append({"step": step, "error": str(exc)[:300]})
            raise ModelCapabilityError(f"{step} request failed: {exc}") from exc
        record: dict[str, Any] = {
            "step": step,
            "status": response.status_code,
            "reasoning": dict(reasoning),
            "dropped": list(drop),
        }
        reasoned: bool | None = None
        error = ""
        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError as exc:
                raise ModelCapabilityError(f"{step} returned non-JSON") from exc
            reasoned, tokens = _reasoning_signal(body if isinstance(body, dict) else {})
            record.update({"reasoned": reasoned, "reasoning_tokens": tokens})
        else:
            error = _error_text(response)
            record["error"] = error
        self._report.steps.append(record)
        if response.status_code not in (200, 400):
            raise ModelCapabilityError(
                f"{step} returned HTTP {response.status_code}: {error}"
            )
        return response.status_code, reasoned, error


def _mentions(error: str, names: tuple[str, ...]) -> list[str]:
    lowered = error.lower()
    return [name for name in names if name in lowered]


async def _probe(
    prober: _Prober, spec: ProbeSpec, known_route: Route | None
) -> tuple[Route, dict[str, Any], tuple[str, ...]]:
    """回傳 (route, wire, drop_params)。正常情況非思考 1 次、思考 2 次。"""
    drop: tuple[str, ...] = ()
    off_status: int | None = None
    if known_route != "thinking":
        off_status, reasoned, _ = await prober.send(
            "probe_1_off", OFF_WIRE, spec.non_thinking, drop
        )
        if off_status == 200 and reasoned is None:
            raise ModelCapabilityError(
                "probe_1_off: cannot tell whether reasoning ran "
                "(no reasoning_tokens, reasoning_content or <think>)"
            )
        if off_status == 200 and not reasoned:
            return "non_thinking", dict(OFF_WIRE), drop

    low = {"reasoning_effort": THINKING_LEVEL}
    status, _, error = await prober.send("probe_2_low", low, spec.thinking, drop)
    if status == 200:
        return "thinking", low, drop

    # 以下只有遇到 400 才會走到；每一步只改一個變數
    candidates: list[tuple[str, dict[str, Any]]] = [
        (
            "diag_template_low",
            {
                "chat_template_kwargs": {
                    "enable_thinking": True,
                    "reasoning_effort": THINKING_LEVEL,
                }
            },
        )
    ]
    sampled = tuple(key for key in spec.thinking if key in SAMPLING_KEYS)
    if not _mentions(error, sampled):
        candidates += [
            (f"diag_level_{level}", {"reasoning_effort": level})
            for level in _FALLBACK_LEVELS
        ]
    wire: dict[str, Any] | None = None
    for step, candidate in candidates:
        status, _, error = await prober.send(step, candidate, spec.thinking, drop)
        if status == 200:
            wire = candidate
            break
    if wire is None:
        for key in sampled:
            if key in drop:
                continue
            trial = (*drop, key)
            status, _, error = await prober.send(
                f"diag_drop_{key}", low, spec.thinking, trial
            )
            if status == 200:
                drop, wire = trial, low
                break
    if wire is None:
        raise ModelCapabilityError(f"no reasoning parameter accepted: {error}")
    if off_status == 400 and drop:
        # 第 1 次的 400 可能是取樣參數造成的：帶著 drop_params 再確認一次路由
        status, reasoned, _ = await prober.send(
            "diag_off_recheck", OFF_WIRE, spec.non_thinking, drop
        )
        if status == 200 and reasoned is False:
            return "non_thinking", dict(OFF_WIRE), drop
    return "thinking", wire, drop


# ---------------------------------------------------------------- resolve


def _http_client(
    base_url: str, api_key: str, transport: httpx.AsyncBaseTransport | None
) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key.strip() else {}
    return httpx.AsyncClient(
        base_url=base_url.rstrip("/"),
        headers=headers,
        timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS),
        transport=transport or _default_transport,
    )


async def _fetch_model_info(
    client: httpx.AsyncClient, model: str, report: ResolveReport
) -> dict[str, Any] | None:
    """回傳這個模型的一筆；端點失效回 None；端點正常但沒有這個模型就 fail closed。"""
    try:
        response = await client.get("/model/info")
    except httpx.HTTPError as exc:
        report.steps.append({"step": "model_info", "error": str(exc)[:300]})
        return None
    record: dict[str, Any] = {"step": "model_info", "status": response.status_code}
    report.steps.append(record)
    if response.status_code != 200:
        return None
    try:
        data = response.json().get("data")
    except (ValueError, AttributeError):
        record["error"] = "not JSON"
        return None
    if not isinstance(data, list):
        record["error"] = "no data list"
        return None
    for entry in data:
        if isinstance(entry, dict) and entry.get("model_name") == model:
            info = entry.get("model_info") or {}
            record["model_info"] = {
                key: info.get(key)
                for key in (
                    "supports_reasoning",
                    "supports_none_reasoning_effort",
                    "supports_low_reasoning_effort",
                    "supports_minimal_reasoning_effort",
                    "reasoning_effort_levels",
                    "supports_function_calling",
                    "supports_response_schema",
                )
            }
            return entry
    raise ModelCapabilityError(f"model_info: {model!r} is not served by the gateway")


async def resolve(
    model: str,
    *,
    base_url: str,
    api_key: str,
    spec: ProbeSpec,
    path: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ResolveReport:
    """照固定順序判斷一個模型；失敗丟 ``ModelCapabilityError``（訊息含模型與步驟）。"""
    report = ResolveReport(model=model)
    try:
        async with _http_client(base_url, api_key, transport) as client:
            entry = await _fetch_model_info(client, model, report)
            partial = decide_from_model_info(entry)
            now = datetime.now(UTC).isoformat(timespec="seconds")
            if partial.complete:
                assert partial.route is not None and partial.wire is not None
                report.capabilities = ModelCapabilities(
                    route=partial.route,
                    wire=partial.wire,
                    supports_tools=partial.supports_tools,
                    supports_json_schema=partial.supports_json_schema,
                    upstream_model=partial.upstream_model,
                    source={**partial.source, "drop_params": "default"},
                    resolved_at=now,
                    route_keys_hash=spec.route_keys_hash,
                )
                return report
            record = read_record(model, path)
            reusable = (
                record is not None
                and record.route_keys_hash == spec.route_keys_hash
                and (entry is None or record.upstream_model == partial.upstream_model)
            )
            report.steps.append({"step": "generated_file", "reused": reusable})
            if reusable:
                assert record is not None
                report.capabilities = record
                return report
            route, wire, drop = await _probe(
                _Prober(client, model, report), spec, partial.route
            )
            source = dict(partial.source)
            source.setdefault("route", "probe")
            source.update({"wire": "probe", "drop_params": "probe"})
            capabilities = ModelCapabilities(
                route=route,
                wire=wire,
                drop_params=drop,
                supports_tools=partial.supports_tools,
                supports_json_schema=partial.supports_json_schema,
                upstream_model=partial.upstream_model,
                source=source,
                resolved_at=now,
                route_keys_hash=spec.route_keys_hash,
            )
            try:
                write_record(model, capabilities, path)
            except (OSError, ModelCapabilityError) as exc:
                # 生成檔只是快取：寫不進去（唯讀、權限、鎖逾時）不影響這次的判斷結果
                logger.warning("Could not save capabilities for %s: %s", model, exc)
            report.capabilities = capabilities
            return report
    except ModelCapabilityError as exc:
        raise ModelCapabilityError(f"{model}: {exc}") from exc


# ------------------------------------------------------------ process state


@dataclass
class _Hooks:
    """由 System AI 設定登錄：probe 用的路由參數、跟設定衝突時的檢查。"""

    spec: Callable[[], ProbeSpec] | None = None
    check: Callable[[ModelCapabilities], None] | None = None
    # 判斷完成前用非思考路由組好的請求，照這個路由還能不能照送
    unresolved_ok: Callable[[Route], bool] | None = None


_hooks = _Hooks()
_resolved: dict[str, ModelCapabilities] = {}
_failures: dict[str, tuple[float, str]] = {}
_locks: dict[tuple[int, str], asyncio.Lock] = {}


def configure(
    *,
    spec: Callable[[], ProbeSpec],
    check: Callable[[ModelCapabilities], None] | None = None,
    unresolved_ok: Callable[[Route], bool] | None = None,
) -> None:
    _hooks.spec = spec
    _hooks.check = check
    _hooks.unresolved_ok = unresolved_ok


def built_before_resolution_is_valid(route: Route) -> bool:
    """沒有登錄設定時保守處理：判斷前組好的請求一律不送。"""
    return _hooks.unresolved_ok is not None and _hooks.unresolved_ok(route)


def get(model: str) -> ModelCapabilities | None:
    return _resolved.get(model)


def resolved() -> dict[str, ModelCapabilities]:
    return dict(_resolved)


def install(model: str, capabilities: ModelCapabilities) -> None:
    """直接指定判斷結果（測試與解析完成時用）。"""
    _resolved[model] = capabilities
    _failures.pop(model, None)


def reset() -> None:
    _resolved.clear()
    _failures.clear()
    _locks.clear()


def _lock(model: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), model)
    return _locks.setdefault(key, asyncio.Lock())


async def ensure(
    model: str,
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ModelCapabilities:
    """回傳已判斷的能力；還沒判斷就判斷一次（同一模型失敗後 60 秒內直接丟錯）。"""
    cached = _resolved.get(model)
    if cached is not None:
        return cached
    async with _lock(model):
        cached = _resolved.get(model)
        if cached is not None:
            return cached
        failure = _failures.get(model)
        if failure is not None and time.monotonic() - failure[0] < RETRY_SECONDS:
            raise ModelCapabilityError(failure[1])
        if _hooks.spec is None:
            raise ModelCapabilityError(f"{model}: System AI routes are not configured")
        try:
            report = await resolve(
                model,
                base_url=base_url,
                api_key=api_key,
                spec=_hooks.spec(),
                transport=transport,
            )
            assert report.capabilities is not None
            if _hooks.check is not None:
                _hooks.check(report.capabilities)
        except Exception as exc:  # 任何錯誤都 fail closed，訊息留給之後的請求
            message = (
                str(exc)
                if isinstance(exc, ModelCapabilityError)
                else (f"{model}: {type(exc).__name__}: {exc}")
            )
            _failures[model] = (time.monotonic(), message)
            logger.error("System AI model capabilities unavailable: %s", message)
            raise ModelCapabilityError(message) from exc
        install(model, report.capabilities)
        logger.info(
            "System AI model capabilities: model=%s route=%s wire=%s drop=%s",
            model,
            report.capabilities.route,
            report.capabilities.wire,
            list(report.capabilities.drop_params),
        )
        return report.capabilities


async def ensure_within(
    model: str, *, base_url: str, api_key: str, wait_seconds: float
) -> ModelCapabilities:
    """``ensure`` 加上等待上限；超過上限判斷仍在背景繼續，這次丟錯（fail closed）。"""
    cached = _resolved.get(model)
    if cached is not None:
        return cached
    task = asyncio.ensure_future(ensure(model, base_url=base_url, api_key=api_key))
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait_seconds)
    except TimeoutError as exc:
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        raise ModelCapabilityError(f"{model}: still resolving capabilities") from exc


async def warm_up(
    model: str, *, base_url: str, api_key: str, wait_seconds: float = 30.0
) -> None:
    """啟動時先判斷一次；超過等待時間就讓判斷在背景繼續，不擋住啟動。"""
    if not model.strip():
        return
    try:
        await ensure_within(
            model, base_url=base_url, api_key=api_key, wait_seconds=wait_seconds
        )
    except ModelCapabilityError as exc:
        # 已記錄；System AI 對這個模型 fail closed，之後由請求觸發重試
        logger.warning("System AI model capabilities not ready at startup: %s", exc)


# -------------------------------------------------------------------- CLI


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--probe",
        action="store_true",
        help="判斷目前設定的模型（model_info → 生成檔 → probe），印出每一步",
    )
    args = parser.parse_args(argv)
    if not args.probe:
        parser.print_help()
        return 2
    from app.ai.system_config import probe_spec, system_ai_config, system_ai_env

    model = system_ai_env.vllm_model_name.strip()
    if not model:
        print(json.dumps({"error": "VLLM_MODEL_NAME is empty"}))  # noqa: T201
        return 1
    started = time.perf_counter()
    try:
        report = asyncio.run(
            resolve(
                model,
                base_url=system_ai_env.vllm_base_url,
                api_key=system_ai_env.vllm_api_key,
                spec=probe_spec(),
            )
        )
    except ModelCapabilityError as exc:
        print(json.dumps({"model": model, "error": str(exc)}, ensure_ascii=False))  # noqa: T201
        return 1
    capabilities = report.capabilities
    assert capabilities is not None
    conflicts = system_ai_config.route_conflicts(
        capabilities.route,
        can_disable_reasoning=capabilities.can_disable_reasoning,
    )
    output = {
        "model": model,
        "file": str(CAPABILITIES_FILE),
        "inference_requests": report.inference_requests,
        "elapsed_seconds": round(time.perf_counter() - started, 2),
        "steps": report.steps,
        "capabilities": capabilities.model_dump(mode="json"),
        "route_conflicts": conflicts,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))  # noqa: T201
    return 1 if conflicts else 0


if __name__ == "__main__":
    raise SystemExit(_main())
