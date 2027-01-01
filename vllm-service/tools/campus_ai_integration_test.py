"""SkyLab 主 backend 的 AI 整合測試（範本推薦、AI-PVE 聊天）。

範本推薦 /ai/template-recommendation/recommend 一般帳號即可呼叫；AI-PVE 聊天
/ai/pve-log/chat 只給管理員（後端 AdminUser），一般帳號會回 403。所以完整執行
需要管理員帳號；只想驗一般帳號路徑時加 --skip-pve-chat，只跑範本推薦。

啟用 Cloudflare Turnstile 的部署上，帳密登入需要 X-Turnstile-Token，這支腳本
無法產生。改用事先取得的存取 token 免登入執行：設環境變數
CAMPUS_BACKEND_ACCESS_TOKEN（只從環境變數讀，不接受命令列參數），腳本會略過
登入直接用它。帳號已綁定兩步驟驗證時，以 --totp-code（或
CAMPUS_BACKEND_TOTP_CODE）提供當下的驗證碼。

    python tools/campus_ai_integration_test.py --username user@example.com --password ... --strict
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx


@dataclass
class CaseResult:
    name: str
    success: bool
    status_code: int | None
    elapsed_ms: int
    detail: dict[str, Any]


def _http_error_detail(exc: httpx.HTTPError) -> str:
    """例外說明：類別名稱必帶（httpx.ReadTimeout 的 str() 是空字串）。"""
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _is_turnstile_error(text: str) -> bool:
    """後端回應是否表示登入被 Cloudflare Turnstile 擋下。"""
    lowered = text.lower()
    return any(
        marker in lowered or marker in text
        for marker in (
            "turnstile",
            "機器人",
            "我不是機器人",
            "i am human",
            "human verification",
            "ロボット",
        )
    )


class CampusAIIntegrationTester:
    def __init__(
        self,
        *,
        base_url: str,
        api_v1_str: str,
        username: str,
        password: str,
        timeout: float,
        verify_ssl: bool,
        totp_code: str = "",
        access_token: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_v1_str = api_v1_str
        self.username = username
        self.password = password
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.totp_code = totp_code
        # 預先簽發的存取 token（只從 CAMPUS_BACKEND_ACCESS_TOKEN 讀）：
        # 有給就直接用、略過帳密登入（啟用 Turnstile 的部署登入會被擋）。
        self._access_token = access_token.strip()

    @property
    def api_base(self) -> str:
        return f"{self.base_url}{self.api_v1_str}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = f"{self.api_base}{path}"
        async with httpx.AsyncClient(
            timeout=self.timeout,
            verify=self.verify_ssl,
        ) as client:
            response = await client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                data=data,
                files=files,
            )
        return response

    async def login(self) -> None:
        response = await self._request(
            "POST",
            "/login/access-token",
            data={"username": self.username, "password": self.password},
        )
        if response.status_code != 200:
            message = (
                f"Login failed with status {response.status_code}: {response.text}"
            )
            if response.status_code == 400 and _is_turnstile_error(response.text):
                message += (
                    "（此部署可能已啟用 Cloudflare Turnstile，帳密登入需要 "
                    "X-Turnstile-Token；請改用環境變數 CAMPUS_BACKEND_ACCESS_TOKEN "
                    "提供事先取得的存取 token。）"
                )
            raise RuntimeError(message)
        payload = response.json()
        if payload.get("totp_required"):
            payload = await self._complete_totp(str(payload.get("totp_token") or ""))
        token = str(payload.get("access_token") or "").strip()
        if not token:
            raise RuntimeError("Login succeeded but access_token is missing")
        self._access_token = token

    async def _complete_totp(self, totp_token: str) -> dict[str, Any]:
        """帳號已綁定兩步驟驗證：用挑戰 token 與驗證碼換正式 token。"""
        if not self.totp_code:
            raise RuntimeError(
                "此帳號已啟用兩步驟驗證，請以 --totp-code 或 CAMPUS_BACKEND_TOTP_CODE 提供驗證碼"
            )
        response = await self._request(
            "POST",
            "/login/totp",
            json_body={"totp_token": totp_token, "code": self.totp_code},
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"TOTP login failed with status {response.status_code}: {response.text}"
            )
        return response.json()

    def _auth_headers(self) -> dict[str, str]:
        if not self._access_token:
            raise RuntimeError("Missing access token. Call login() first.")
        return {"Authorization": f"Bearer {self._access_token}"}

    async def run_template_recommendation(self, prompt: str) -> CaseResult:
        started = time.perf_counter()
        try:
            response = await self._request(
                "POST",
                "/ai/template-recommendation/recommend",
                headers=self._auth_headers(),
                json_body={
                    "messages": [{"role": "user", "content": prompt}],
                    "top_k": 5,
                },
            )
        except httpx.HTTPError as exc:
            return CaseResult(
                name="template_recommendation",
                success=False,
                status_code=None,
                elapsed_ms=int((time.perf_counter() - started) * 1000),
                detail={"error": _http_error_detail(exc)},
            )
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        if response.status_code != 200:
            return CaseResult(
                name="template_recommendation",
                success=False,
                status_code=response.status_code,
                elapsed_ms=elapsed_ms,
                detail={"error": response.text},
            )

        data = response.json()
        # /recommend 回的是規劃結果，不是自由對話：摘要在 summary
        # （final_plan.summary 是同一份摘要），token 用量在 ai_metrics。
        final_plan = data.get("final_plan")
        summary = str(
            data.get("summary")
            or (final_plan.get("summary") if isinstance(final_plan, dict) else "")
            or ""
        )
        metrics = data.get("ai_metrics")
        metrics = metrics if isinstance(metrics, dict) else {}
        detail: dict[str, Any] = {
            "prompt": prompt,
            "summary_preview": summary[:180],
            "fallback": bool(data.get("fallback")),
            "prompt_tokens": int(metrics.get("prompt_tokens") or 0),
            "completion_tokens": int(metrics.get("completion_tokens") or 0),
            "total_tokens": int(metrics.get("total_tokens") or 0),
            "elapsed_seconds": float(metrics.get("elapsed_seconds") or 0.0),
        }
        # 200 但摘要為空不算成功，與 run_pve_chat 的標準一致。
        if not summary.strip():
            detail["error"] = "推薦摘要為空"
        return CaseResult(
            name="template_recommendation",
            success=bool(summary.strip()),
            status_code=response.status_code,
            elapsed_ms=elapsed_ms,
            detail=detail,
        )

    async def run_pve_chat(self, prompt: str) -> CaseResult:
        started = time.perf_counter()
        try:
            response = await self._request(
                "POST",
                "/ai/pve-log/chat",
                headers=self._auth_headers(),
                json_body={"message": prompt},
            )
        except httpx.HTTPError as exc:
            return CaseResult(
                name="pve_chat",
                success=False,
                status_code=None,
                elapsed_ms=int((time.perf_counter() - started) * 1000),
                detail={"error": _http_error_detail(exc)},
            )
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        if response.status_code != 200:
            return CaseResult(
                name="pve_chat",
                success=False,
                status_code=response.status_code,
                elapsed_ms=elapsed_ms,
                detail={"error": response.text},
            )

        data = response.json()
        pve_error = data.get("error")
        pve_reply = str(data.get("reply") or "")
        is_success = not pve_error and bool(pve_reply.strip())
        return CaseResult(
            name="pve_chat",
            success=is_success,
            status_code=response.status_code,
            elapsed_ms=elapsed_ms,
            detail={
                "prompt": prompt,
                "reply_preview": pve_reply[:180],
                "tools_called": data.get("tools_called") or [],
                "error": pve_error,
            },
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="SkyLab AI integration test against main backend routes"
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("CAMPUS_BACKEND_BASE_URL", "http://localhost:8000"),
        help="Backend base URL",
    )
    parser.add_argument(
        "--api-v1-str",
        default=os.getenv("CAMPUS_BACKEND_API_V1", "/api/v1"),
        help="Backend API prefix",
    )
    parser.add_argument(
        "--username",
        default=os.getenv("CAMPUS_BACKEND_USERNAME", ""),
        help="Backend login username/email（跑 AI-PVE 聊天時必須是管理員帳號；一般帳號請加 --skip-pve-chat）",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("CAMPUS_BACKEND_PASSWORD", ""),
        help="Backend login password",
    )
    parser.add_argument(
        "--totp-code",
        default=os.getenv("CAMPUS_BACKEND_TOTP_CODE", ""),
        help="兩步驟驗證碼（帳號已綁定 TOTP 時必填）",
    )
    parser.add_argument(
        "--template-prompt",
        default=os.getenv("CAMPUS_TEMPLATE_PROMPT", "我想建立python環境"),
        help="Prompt for template recommendation",
    )
    parser.add_argument(
        "--pve-prompt",
        default=os.getenv("CAMPUS_PVE_PROMPT", "請幫我看節點狀態"),
        help="Prompt for AI-PVE chat",
    )
    parser.add_argument(
        "--skip-pve-chat",
        action="store_true",
        help="略過 AI-PVE 聊天（只給管理員帳號），只跑一般帳號可用的範本推薦",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.getenv("CAMPUS_TEST_TIMEOUT", "90")),
        help="HTTP timeout in seconds",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Disable TLS certificate verification",
    )
    parser.add_argument(
        "--report-file",
        default="",
        help="Optional JSON report output path",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with non-zero code if any case fails",
    )
    return parser.parse_args()


def _print_summary(results: list[CaseResult]) -> None:
    print("=" * 78)
    print("SkyLab AI integration test summary")
    print("=" * 78)
    for result in results:
        status = "PASS" if result.success else "FAIL"
        print(
            f"[{status}] {result.name:<30} "
            f"status={result.status_code!s:<4} elapsed={result.elapsed_ms}ms"
        )
    print("-" * 78)


async def _run(args: argparse.Namespace) -> tuple[list[CaseResult], dict[str, Any]]:
    # 預先簽發的存取 token 只從環境變數讀：啟用 Turnstile 的部署無法以帳密登入。
    access_token = os.getenv("CAMPUS_BACKEND_ACCESS_TOKEN", "").strip()
    if not access_token and (not args.username or not args.password):
        raise RuntimeError(
            "Missing credentials. Set --username/--password or env "
            "CAMPUS_BACKEND_USERNAME/CAMPUS_BACKEND_PASSWORD, or provide a "
            "preset access token via CAMPUS_BACKEND_ACCESS_TOKEN"
        )

    tester = CampusAIIntegrationTester(
        base_url=args.base_url,
        api_v1_str=args.api_v1_str,
        username=args.username,
        password=args.password,
        timeout=args.timeout,
        verify_ssl=not args.insecure,
        totp_code=args.totp_code.strip(),
        access_token=access_token,
    )

    if not access_token:
        await tester.login()

    results: list[CaseResult] = []

    results.append(await tester.run_template_recommendation(args.template_prompt))
    if not args.skip_pve_chat:
        results.append(await tester.run_pve_chat(args.pve_prompt))

    payload = {
        "base_url": args.base_url,
        "api_v1_str": args.api_v1_str,
        "executed_at_unix": int(time.time()),
        "results": [asdict(item) for item in results],
    }
    return results, payload


def main() -> int:
    import asyncio

    args = parse_args()

    try:
        results, payload = asyncio.run(_run(args))
    except Exception as exc:
        # 類別名稱必帶：httpx.ReadTimeout 的 str() 是空字串，只印 {exc} 會看不到原因。
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    _print_summary(results)
    print(json.dumps(payload, ensure_ascii=False, indent=2))

    if args.report_file:
        report_path = Path(args.report_file)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"Report written to: {report_path}")

    if args.strict and any(not item.success for item in results):
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
