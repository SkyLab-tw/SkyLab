#!/usr/bin/env python3
"""
SkyLab AI API — 模型呼叫測試
直接填入 API Key 測試模型輸出

使用方式：
    python test_ai_api.py                # 執行基本測試（列表、非串流、串流）
    python test_ai_api.py --rate-limit   # 測試速率限制（依 /rate-limit/status 決定發送量）
    python test_ai_api.py --full         # 執行完整測試（包含速率限制）
"""

import asyncio
import json
import os
import sys
import time

import httpx

# ─────────────────────────────────────────────
# ★ 填入你的設定
# ─────────────────────────────────────────────
BACKEND_URL = "http://localhost:8000/api/v1"
API_KEY = os.environ.get("CCAI_API_KEY", "ccai_")  # ← 以環境變數提供你的 ccai_xxx 金鑰，勿寫進 repo
MODEL = "Qwen/Qwen3-14B-FP8"  # ← 留空會自動抓第一個可用模型
PROMPT = "你是什麼模型 50字介紹下"
# ─────────────────────────────────────────────


def header():
    return {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }


def list_models() -> str:
    """查詢可用模型，回傳第一個模型名稱"""
    print("\n[1] 查詢可用模型...")
    with httpx.Client(timeout=15) as client:
        r = client.get(f"{BACKEND_URL}/ai-proxy/models", headers=header())

    if r.status_code != 200:
        print(f"    ✗ 失敗 {r.status_code}: {r.text}")
        return MODEL

    models = r.json().get("data", [])
    if not models:
        print("    ✗ 沒有可用模型")
        return MODEL

    print("    可用模型：")
    for m in models:
        print(f"      - {m['id']}")

    chosen = MODEL or models[0]["id"]
    print(f"    → 使用模型: {chosen}")
    return chosen


def chat(model: str):
    """非串流呼叫"""
    print("\n[2] 非串流呼叫")
    print(f"    prompt: {PROMPT}")

    start = time.time()
    with httpx.Client(timeout=120) as client:
        r = client.post(
            f"{BACKEND_URL}/ai-proxy/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": PROMPT}],
                "stream": False,
                "max_tokens": 2048,
            },
            headers=header(),
        )
    elapsed = time.time() - start

    if r.status_code != 200:
        print(f"    ✗ 失敗 {r.status_code}: {r.text}")
        return

    result = r.json()
    reply = result["choices"][0]["message"]["content"]
    usage = result.get("usage", {})

    print(f"\n    ── 回應 ({elapsed:.1f}s) ──")
    print(f"    {reply}")
    print(
        f"\n    tokens → prompt: {usage.get('prompt_tokens', '?')}  "
        f"completion: {usage.get('completion_tokens', '?')}  "
        f"total: {usage.get('total_tokens', '?')}"
    )
    print("    ✓ 成功")


def _parse_stream_payload(payload: object) -> tuple[str, bool, str | None]:
    """把一個串流 JSON 片段拆成 (內容, 是否帶 usage, 錯誤訊息)。

    保活已送出 200 後的錯誤會以 ``{"error": ...}`` 送出，沒有 ``choices``；
    結尾的用量片段 ``choices`` 為空陣列；``delta.content`` 也可能是 null。
    三種情況都不能當成壞片段略過後照常報成功，也不能讓索引或長度計算例外。
    """
    if not isinstance(payload, dict):
        return "", False, None
    if "error" in payload:
        error = payload["error"]
        if isinstance(error, dict):
            message = error.get("message") or str(error)
        else:
            message = str(error)
        return "", False, message
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return "", "usage" in payload, None
    first = choices[0]
    if not isinstance(first, dict):
        return "", "usage" in payload, None
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return "", "usage" in payload, None
    content = delta.get("content") or ""
    if not isinstance(content, str):
        content = ""
    return content, "usage" in payload, None


def chat_stream(model: str):
    """串流呼叫"""
    print("\n[3] 串流呼叫")
    print(f"    prompt: {PROMPT}")
    print("    輸出：", end="", flush=True)

    start = time.time()
    char_count = 0
    saw_done = False

    try:
        with httpx.stream(
            "POST",
            f"{BACKEND_URL}/ai-proxy/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": PROMPT}],
                "stream": True,
                "max_tokens": 2048,
            },
            headers=header(),
            timeout=120,
        ) as r:
            if r.status_code != 200:
                print(f"\n    ✗ 失敗 {r.status_code}")
                return

            for line in r.iter_lines():
                if not line.startswith("data: "):
                    continue
                chunk_str = line[6:]
                if chunk_str == "[DONE]":
                    saw_done = True
                    break
                try:
                    payload = json.loads(chunk_str)
                except json.JSONDecodeError:
                    # Ignore malformed chunks during streaming
                    continue
                content, _has_usage, error_message = _parse_stream_payload(payload)
                if error_message is not None:
                    print(f"\n    ✗ 串流中錯誤: {error_message}")
                    return
                if content:
                    print(content, end="", flush=True)
                    char_count += len(content)

    except httpx.RequestError as e:
        print(f"\n    ✗ 連線錯誤: {e}")
        return

    elapsed = time.time() - start
    if char_count == 0 and not saw_done:
        print("\n    ✗ 未收到任何內容或 [DONE]，不視為成功")
        return
    print(f"\n    ✓ 成功 ({elapsed:.1f}s，共 {char_count} 字)")


def _fetch_rate_limit_status() -> dict | None:
    """查詢速率限制狀態，回傳原始 JSON；查詢失敗回 None，不假設預設值。"""
    with httpx.Client(timeout=10) as client:
        r = client.get(
            f"{BACKEND_URL}/ai-proxy/rate-limit/status",
            headers=header(),
        )
    if r.status_code != 200:
        print(f"    ✗ 失敗 {r.status_code}: {r.text}")
        return None
    data = r.json()
    return data if isinstance(data, dict) else None


def check_rate_limit_status() -> dict | None:
    """檢查速率限制狀態，回傳狀態資料（供速率限制測試決定發送量）。"""
    print("\n[4] 查詢速率限制狀態")

    data = _fetch_rate_limit_status()
    if data is None:
        return None

    print(f"    限制：{data['limit_per_minute']} 次/分鐘")
    print(f"    已用：{data['current_usage']} 次")
    print(f"    剩餘：{data['remaining']} 次")
    print(f"    重置時間：{data['reset_at']}")
    if data.get("max_in_progress") is not None:
        print(f"    同時進行上限：{data['max_in_progress']}")

    if data.get("disabled"):
        print("    ⚠️  Redis 已禁用 - 速率限制未生效")
    elif data.get("error"):
        print(f"    ⚠️  Redis 錯誤: {data['error']}")
    else:
        print("    ✓ Redis 正常運作")
    return data


def _rate_limit_detail_info(detail: object) -> tuple[str, str]:
    """從 429 的 detail 取 (scope, 顯示訊息)；scope 區分帳號額度與同時進行數。"""
    if not isinstance(detail, dict):
        return "", ""
    scope = str(detail.get("scope") or "")
    message = f"{detail.get('current', '?')}/{detail.get('limit', '?')}"
    return scope, message


def _plan_rate_limit_test(
    status: dict | None, concurrent_count: int, sequential_count: int
) -> tuple[int, int] | None:
    """依狀態決定實際發送量，回傳 (並發數, 序列數)；無法測帳號額度時回 None。

    並發數不得超過同時進行上限，否則會先被 scope=in_progress 擋下，與 Redis
    的帳號額度無關。序列數要補足到總數超過剩餘額度，否則永遠觸發不到
    scope=account。額度為 None（管理員或不限額度）時沒有帳號額度可測。
    """
    if not isinstance(status, dict):
        return None
    remaining = status.get("remaining")
    if not isinstance(remaining, int) or isinstance(remaining, bool):
        return None
    max_in_progress = status.get("max_in_progress")
    concurrent = concurrent_count
    if isinstance(max_in_progress, int) and not isinstance(max_in_progress, bool):
        if max_in_progress <= 0:
            return None
        concurrent = min(concurrent_count, max_in_progress)
    # 總數至少比剩餘額度多 5 個，與原本 25 個請求對 20 次的設計相同。
    sequential = max(sequential_count, remaining + 5 - concurrent)
    return concurrent, sequential


def test_rate_limit(model: str, concurrent_count: int = 19, sequential_count: int = 6):
    """
    測試速率限制功能（並發 + 序列）

    先查 /rate-limit/status：並發數不超過同時進行上限，總數超過剩餘
    帳號額度。429 依 detail.scope 分開統計——只有 scope=account 才證明
    Redis 的帳號額度在運作；scope=in_progress 是行程內的同時進行數
    上限，與 Redis 無關。

    預期行為：
    - Redis 啟用時：額度用完後出現 scope=account 的 429
    - Redis 禁用時：帳號額度不擋，全部成功（同時進行數仍可能擋並發）
    """
    status = _fetch_rate_limit_status()
    plan = _plan_rate_limit_test(status, concurrent_count, sequential_count)
    if plan is None:
        print(
            "    ✗ 無法依狀態決定發送量（狀態查詢失敗或帳號不限額度），"
            "不執行速率限制測試"
        )
        return
    concurrent_count, sequential_count = plan
    total_requests = concurrent_count + sequential_count

    print("\n[5] 速率限制壓力測試（優化版）")
    print(f"    階段 1: 同時發送 {concurrent_count} 個並發請求")
    print(f"    階段 2: 逐一發送 {sequential_count} 個序列請求")
    print(f"    總計: {total_requests} 個請求")
    print(f"    帳號額度：{status.get('limit_per_minute')} 點/分鐘，"
          f"剩餘 {status.get('remaining')}，"
          f"同時進行上限：{status.get('max_in_progress')}")
    print("    預期: 額度用完後出現 scope=account 的 429")
    print()

    success_count = 0
    rate_limited_count = 0
    account_limited_count = 0
    in_progress_limited_count = 0
    error_count = 0
    results = []

    def record_429(scope: str) -> None:
        nonlocal rate_limited_count, account_limited_count, in_progress_limited_count
        rate_limited_count += 1
        if scope == "account":
            account_limited_count += 1
        elif scope == "in_progress":
            in_progress_limited_count += 1

    start_time = time.time()

    # ========================================
    # 階段 1: 並發請求
    # ========================================
    print(f"    階段 1: 發送 {concurrent_count} 個並發請求...")

    async def send_concurrent_request(
        session_id: int,
    ) -> tuple[int, int, str, str, str]:
        """
        發送單個並發請求

        Returns:
            (session_id, status_code, status_text, detail, scope)
        """
        async with httpx.AsyncClient(timeout=60) as client:
            try:
                response = await client.post(
                    f"{BACKEND_URL}/ai-proxy/chat/completions",
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "Hi"}],
                        "stream": False,
                        "max_tokens": 10,
                    },
                    headers=header(),
                )

                if response.status_code == 200:
                    return (session_id, 200, "成功", "", "")
                elif response.status_code == 429:
                    try:
                        raw_detail = response.json().get("detail", {})
                    except ValueError:
                        raw_detail = {}
                    scope, msg = _rate_limit_detail_info(raw_detail)
                    text = (
                        "帳號額度限制"
                        if scope == "account"
                        else "同時進行數限制"
                        if scope == "in_progress"
                        else "速率限制"
                    )
                    return (session_id, 429, text, msg, scope)
                else:
                    error_text = response.text[:100]
                    return (session_id, response.status_code, "錯誤", error_text, "")

            except httpx.TimeoutException as e:
                return (session_id, 0, "超時", str(e)[:50], "")
            except httpx.ConnectError as e:
                return (session_id, 0, "連線失敗", str(e)[:50], "")
            except Exception as e:
                return (session_id, 0, "異常", str(e)[:50], "")

    async def run_concurrent_requests():
        tasks = [send_concurrent_request(i + 1) for i in range(concurrent_count)]
        return await asyncio.gather(*tasks)

    # 執行並發請求
    concurrent_results = asyncio.run(run_concurrent_requests())

    # 處理並發結果
    for req_id, status_code, status_text, detail, scope in concurrent_results:
        results.append((req_id, status_code, status_text, detail))

        if status_code == 200:
            success_count += 1
            symbol = "✓"
        elif status_code == 429:
            record_429(scope)
            symbol = "✗"
        else:
            error_count += 1
            symbol = "✗"

        # 顯示結果
        if detail:
            print(
                f"    [{req_id:2d}] {symbol} {status_text} ({status_code}) - {detail}"
            )
        else:
            print(f"    [{req_id:2d}] {symbol} {status_text} ({status_code})")

    elapsed_phase1 = time.time() - start_time
    print(f"\n    階段 1 完成 (耗時 {elapsed_phase1:.2f}s)")
    print(
        f"    當前統計: ✓ {success_count}  ✗ 帳號額度 {account_limited_count}"
        f"  ✗ 同時進行數 {in_progress_limited_count}  ✗ 錯誤 {error_count}"
    )

    # ========================================
    # 階段 2: 序列請求
    # ========================================
    print(f"\n    階段 2: 逐一發送 {sequential_count} 個序列請求...")

    phase2_start = time.time()

    with httpx.Client(timeout=60) as client:
        for i in range(sequential_count):
            req_num = concurrent_count + i + 1

            try:
                response = client.post(
                    f"{BACKEND_URL}/ai-proxy/chat/completions",
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "Hi"}],
                        "stream": False,
                        "max_tokens": 10,
                    },
                    headers=header(),
                )

                if response.status_code == 200:
                    success_count += 1
                    print(f"    [{req_num:2d}] ✓ 成功 (200)")
                    results.append((req_num, 200, "成功", ""))

                elif response.status_code == 429:
                    try:
                        raw_detail = response.json().get("detail", {})
                    except ValueError:
                        raw_detail = {}
                    scope, msg = _rate_limit_detail_info(raw_detail)
                    record_429(scope)
                    text = (
                        "帳號額度限制"
                        if scope == "account"
                        else "同時進行數限制"
                        if scope == "in_progress"
                        else "速率限制"
                    )
                    if msg:
                        print(f"    [{req_num:2d}] ✗ {text} (429) - 使用量: {msg}")
                    else:
                        print(f"    [{req_num:2d}] ✗ {text} (429)")
                    results.append((req_num, 429, text, msg))

                else:
                    error_count += 1
                    error_text = response.text[:100]
                    print(
                        f"    [{req_num:2d}] ✗ 錯誤 ({response.status_code}) - {error_text}"
                    )
                    results.append((req_num, response.status_code, "錯誤", error_text))

            except httpx.TimeoutException as e:
                error_count += 1
                print(f"    [{req_num:2d}] ✗ 超時 - {str(e)[:50]}")
                results.append((req_num, 0, "超時", str(e)[:50]))

            except httpx.ConnectError as e:
                error_count += 1
                print(f"    [{req_num:2d}] ✗ 連線失敗 - {str(e)[:50]}")
                results.append((req_num, 0, "連線失敗", str(e)[:50]))

            except Exception as e:
                error_count += 1
                print(f"    [{req_num:2d}] ✗ 異常 - {str(e)[:100]}")
                results.append((req_num, 0, "異常", str(e)[:100]))

            # 序列請求之間稍微延遲
            if i < sequential_count - 1:
                time.sleep(0.1)

    elapsed_phase2 = time.time() - phase2_start
    elapsed_total = time.time() - start_time

    print(f"\n    階段 2 完成 (耗時 {elapsed_phase2:.2f}s)")

    # ========================================
    # 總結報告
    # ========================================
    print("\n    ╔══════════════════════════════════════════╗")
    print(f"    ║  測試完成 (總耗時 {elapsed_total:.2f}s)             ║")
    print("    ╠══════════════════════════════════════════╣")
    print(f"    ║  總請求數：{total_requests:2d}                         ║")
    print(f"    ║  ✓ 成功：{success_count:2d}                           ║")
    print(f"    ║  ✗ 帳號額度：{account_limited_count:2d}                       ║")
    print(f"    ║  ✗ 同時進行數：{in_progress_limited_count:2d}                   ║")
    print(f"    ║  ✗ 其他被限制：{rate_limited_count - account_limited_count - in_progress_limited_count:2d}                    ║")
    print(f"    ║  ✗ 其他錯誤：{error_count:2d}                         ║")
    print("    ╠══════════════════════════════════════════╣")

    # 判斷測試結果：只有 scope=account 的 429 才證明 Redis 帳號額度在運作。
    # scope=in_progress 是行程內的同時進行數上限，與 Redis 無關。
    if error_count > 0:
        print(f"    ║  ⚠️  發生 {error_count} 個錯誤，請檢查以下問題：   ║")
        print("    ║  1. 後端服務是否正常運行           ║")
        print("    ║  2. VLLM Gateway 是否可訪問        ║")
        print("    ║  3. API Key 是否有效               ║")
        print("    ║  4. 網路連線是否正常               ║")
    elif account_limited_count > 0:
        print("    ║  ✅ Redis 帳號額度限制正常運作！      ║")
        print(f"    ║     成功擋下 {account_limited_count} 個超限請求           ║")
    elif in_progress_limited_count > 0:
        print("    ║  ⚠️  只出現同時進行數限制，未證明帳號額度 ║")
        print("    ║     scope=in_progress 與 Redis 無關        ║")
    elif success_count == total_requests:
        print("    ║  ⚠️  所有請求都成功 - Redis 可能未啟用 ║")
        print("    ║     請檢查 .env 中的 REDIS_ENABLED  ║")
    else:
        print("    ║  ⚠️  測試結果異常，請檢查錯誤訊息    ║")

    print("    ╚══════════════════════════════════════════╝")

    # 顯示錯誤詳情（如果有）
    if error_count > 0:
        print("\n    錯誤詳情:")
        for req_id, status_code, status_text, detail in results:
            if status_text not in ["成功", "帳號額度限制", "同時進行數限制", "速率限制"]:
                print(f"      [{req_id:2d}] {status_text} ({status_code}): {detail}")

        print("\n    💡 常見問題排查:")
        print("       - HTTP 500: 後端內部錯誤，檢查後端日誌")
        print("       - 連線失敗: VLLM Gateway 未運行或網址錯誤")
        print("       - 超時: 請求處理時間過長，增加 timeout")
        print("       - HTTP 401: API Key 無效或已過期")


# ─────────────────────────────────────────────
if __name__ == "__main__":
    # 解析命令列參數
    test_rate_limit_only = "--rate-limit" in sys.argv
    test_full = "--full" in sys.argv

    print("=" * 55)
    print("  SkyLab AI API 模型測試")
    print(f"  backend : {BACKEND_URL}")
    print(f"  api_key : {'已設定' if API_KEY and API_KEY != 'ccai_' else '未設定'}")
    if test_rate_limit_only:
        print("  模式    : 速率限制測試")
    elif test_full:
        print("  模式    : 完整測試")
    else:
        print("  模式    : 基本測試")
    print("=" * 55)

    if not API_KEY or API_KEY == "ccai_":
        print("\n  ✗ 請先填入 API_KEY！")
        raise SystemExit(1)

    model = list_models()

    # 根據模式執行不同測試
    if test_rate_limit_only:
        # 僅測試速率限制
        check_rate_limit_status()
        test_rate_limit(model, concurrent_count=19, sequential_count=6)
    elif test_full:
        # 完整測試
        chat(model)
        chat_stream(model)
        check_rate_limit_status()

        # 詢問是否執行速率限制測試
        print("\n" + "=" * 55)
        response = input("  是否執行速率限制測試？(發送量依 /rate-limit/status 決定) [y/N]: ")
        if response.lower() in ["y", "yes"]:
            test_rate_limit(model, concurrent_count=19, sequential_count=6)
        else:
            print("  跳過速率限制測試")
    else:
        # 基本測試（不包含速率限制）
        chat(model)
        chat_stream(model)
        check_rate_limit_status()

        print("\n" + "=" * 55)
        print("  💡 提示：")
        print("     使用 'python test_ai_api.py --rate-limit' 測試速率限制")
        print("     使用 'python test_ai_api.py --full' 執行完整測試")
        print("=" * 55)

    print("\n" + "=" * 55)
    print("  測試完成")
    print("=" * 55)
