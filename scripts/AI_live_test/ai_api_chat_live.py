#!/usr/bin/env python3
"""互動式測試 SkyLab 的 OpenAI-compatible Chat API。

執行：
    python scripts/AI_live_test/ai_api_chat_live.py school.skylab-tw.com
    SKYLAB_URL=https://school.skylab-tw.com python scripts/AI_live_test/ai_api_chat_live.py

學校平台的網址用參數或環境變數 SKYLAB_URL 指定，都沒有就在執行時詢問。
API key 只在終端機以隱藏輸入讀取，不會寫入檔案或列印到畫面。
"""

from __future__ import annotations

import getpass
import http.client
import json
import os
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REQUEST_TIMEOUT_SECONDS = 120
EXIT_WORDS = {"q", "quit", "exit", "離開", "結束"}


class APIRequestError(RuntimeError):
    """API 請求失敗，且訊息已整理成可安全顯示的內容。"""


def api_base_url(platform_url: str) -> str:
    """學校平台的網址（可省略 https://）→ AI API 的根路徑。"""
    url = platform_url.strip().rstrip("/")
    if "://" not in url:
        url = f"https://{url}"
    return f"{url}/api/v1/ai-proxy"


def _error_message_from_payload(payload: Any) -> str | None:
    """從已解析的錯誤回應擷取簡短訊息；detail 可能是含 message 的物件（例如 429）。"""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()[:500]
    for key in ("detail", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:500]
        if isinstance(value, dict):
            nested = value.get("message")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()[:500]
            nested_error = value.get("error")
            if isinstance(nested_error, dict):
                nested_message = nested_error.get("message")
                if isinstance(nested_message, str) and nested_message.strip():
                    return nested_message.strip()[:500]
    if isinstance(error, str) and error.strip():
        return error.strip()[:500]
    return None


def _error_message(raw_body: bytes) -> str:
    """從錯誤回應擷取簡短訊息，避免直接傾印整個回應。"""
    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        return raw_body.decode("utf-8", errors="replace").strip()[:500] or "無錯誤內容"

    message = _error_message_from_payload(payload)
    if message:
        return message
    return "伺服器回傳了無法辨識的錯誤格式"


def request_json(
    base_url: str,
    method: str,
    path: str,
    api_key: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    """呼叫 API 並解析 JSON；不會把 API key 放入錯誤訊息。"""
    body = None
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(
        f"{base_url}/{path.lstrip('/')}",
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw_body = response.read()
    except HTTPError as exc:
        try:
            message = _error_message(exc.read())
        except (OSError, http.client.HTTPException):
            # 讀錯誤本文時連線中斷：仍以 HTTP 狀態碼回報，Retry-After 照樣附上。
            message = "錯誤內容讀取中斷"
        error_headers = getattr(exc, "headers", None)
        retry_after = (
            error_headers.get("Retry-After") if error_headers is not None else None
        )
        if isinstance(retry_after, str) and retry_after.strip():
            message = f"{message}（請等 {retry_after.strip()} 秒後再試）"
        raise APIRequestError(f"HTTP {exc.code}：{message}") from exc
    except (OSError, http.client.HTTPException) as exc:
        # URLError 與 TimeoutError 都是 OSError 的子類；等回應與讀取本文時
        # http.client 拋出的 RemoteDisconnected、IncompleteRead 等也不在此之外。
        reason = getattr(exc, "reason", exc)
        raise APIRequestError(f"無法連線到 API：{reason}") from exc

    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise APIRequestError("API 回應不是有效的 JSON") from exc
    if isinstance(parsed, dict) and parsed.get("error"):
        # 後端保活逾時後會先送 200，真正的錯誤以 OpenAI 格式放在本文裡。
        raise APIRequestError(
            _error_message_from_payload(parsed) or "伺服器回傳了無法辨識的錯誤格式"
        )
    return parsed


def fetch_models(base_url: str, api_key: str) -> list[str]:
    """取得目前 key 可用的模型 ID。"""
    payload = request_json(base_url, "GET", "models", api_key)
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise APIRequestError("/models 回應缺少 data 模型清單")

    models: list[str] = []
    for item in items:
        if isinstance(item, dict):
            model_id = item.get("id")
            if isinstance(model_id, str) and model_id.strip() and model_id not in models:
                models.append(model_id)
    if not models:
        raise APIRequestError("目前 API key 沒有可用模型")
    return models


def choose_model(models: list[str]) -> str | None:
    """顯示編號清單並讓使用者選擇模型。"""
    print("\n可用模型：")
    for index, model in enumerate(models, start=1):
        print(f"  {index}. {model}")

    while True:
        choice = input("請輸入模型編號（輸入 q 離開）：").strip()
        if choice.lower() in EXIT_WORDS:
            return None
        try:
            index = int(choice)
        except ValueError:
            print("請輸入清單中的數字。")
            continue
        if 1 <= index <= len(models):
            return models[index - 1]
        print(f"請輸入 1 到 {len(models)} 之間的數字。")


def _assistant_text(payload: Any) -> str:
    """從 Chat Completions 回應取出 assistant content。"""
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        return "".join(parts).strip()
    return ""


def chat(base_url: str, model: str, api_key: str) -> None:
    """進入簡單多輪對話；輸入 q／離開可結束。"""
    messages: list[dict[str, str]] = []
    print(f"\n已選擇模型：{model}")
    print("輸入訊息開始對話；輸入 q、離開 或 結束可退出。\n")

    while True:
        prompt = input("你：").strip()
        if prompt.lower() in EXIT_WORDS:
            return
        if not prompt:
            continue

        messages.append({"role": "user", "content": prompt})
        try:
            response = request_json(
                base_url,
                "POST",
                "chat/completions",
                api_key,
                {
                    "model": model,
                    "messages": messages,
                    "max_tokens": 512,
                    "stream": False,
                },
            )
        except APIRequestError as exc:
            messages.pop()
            print(f"\n請求失敗：{exc}\n")
            continue

        answer = _assistant_text(response)
        if not answer:
            messages.pop()
            finish_reason = "未知"
            if isinstance(response, dict):
                choices = response.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    finish_reason = str(choices[0].get("finish_reason") or "未知")
            print(f"\n模型沒有回傳文字內容（finish_reason={finish_reason}）。\n")
            continue

        messages.append({"role": "assistant", "content": answer})
        print(f"\n模型：{answer}\n")


def main() -> int:
    platform_url = (
        sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SKYLAB_URL", "")
    )
    try:
        if not platform_url.strip():
            platform_url = input(
                "學校 SkyLab 平台的網址（例如 school.skylab-tw.com）："
            )
        if not platform_url.strip():
            print("平台網址不可為空。", file=sys.stderr)
            return 2
        base_url = api_base_url(platform_url)
        print(f"SkyLab AI Chat 測試工具\nAPI：{base_url}")
        api_key = getpass.getpass("請輸入 API key（輸入時不顯示）：").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        return 130
    if not api_key:
        print("API key 不可為空。", file=sys.stderr)
        return 2

    print("正在取得模型清單……")
    try:
        models = fetch_models(base_url, api_key)
    except APIRequestError as exc:
        print(f"取得模型清單失敗：{exc}", file=sys.stderr)
        return 1

    try:
        model = choose_model(models)
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        return 130
    if model is None:
        print("已離開。")
        return 0

    try:
        chat(base_url, model, api_key)
    except (EOFError, KeyboardInterrupt):
        print("\n已離開。")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
