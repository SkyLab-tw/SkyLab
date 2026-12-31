"""
核心引擎層 - 封裝 vLLM serve 啟動與管理
使用 vLLM 官方 OpenAI Compatible Server 作為高併發推論後端
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import IO

import httpx

from config.multi_model import probe_host
from config.settings import Settings, get_settings

_VLLM_ENV_VARS_TO_STRIP = {
    # 專案內部控制用變數，不是 vLLM 官方支援的 env 名稱。
    "VLLM_SERVICE_ENV_FILE",
    "VLLM_SERVICE_GATEWAY_ENV_FILE",
    # 舊版私有命名；vLLM 0.22.1 會將其視為未知變數。
    "VLLM_USAGE_STATS_ENABLED",
}
LOGS_DIR = Path(__file__).resolve().parent.parent / "logs"
# 主程序已結束後，清理同一程序群組殘留子程序時等它們自行結束的秒數
_LEFTOVER_GRACE_SECONDS = 10.0


def _without_api_key_arg(args: list[str]) -> list[str]:
    """移除 ``--api-key`` 及其值（或 ``--api-key=...`` 形式）。

    金鑰改由子程序環境變數 ``VLLM_API_KEY`` 傳入：放進命令列參數會讓
    ``ps`` 看得到、印出啟動指令時也會寫進日誌。
    """
    result: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--api-key":
            skip_next = True
            continue
        if arg.startswith("--api-key="):
            continue
        result.append(arg)
    return result


class VLLMEngine:
    """vLLM 伺服器引擎管理器"""

    def __init__(self, settings: Settings | None = None, alias: str | None = None) -> None:
        self.settings = settings or get_settings()
        self.alias = alias  # 用於識別日誌檔名
        self._process: subprocess.Popen | None = None
        self._http_client: httpx.Client | None = None
        self._log_handle: IO[str] | None = None  # 日誌檔案句柄
        self._log_started = False  # 崩潰後重啟時接續寫同一個日誌檔，保留崩潰前的訊息

    def _get_http_client(self) -> httpx.Client:
        """取得或建立 HTTP 客戶端（連線池）"""
        if self._http_client is None:
            self._http_client = httpx.Client(
                timeout=5.0,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                trust_env=False,
            )
        return self._http_client

    @property
    def base_url(self) -> str:
        return f"http://{probe_host(self.settings.api_host)}:{self.settings.api_port}"

    @property
    def health_url(self) -> str:
        return f"{self.base_url}/health"

    @property
    def models_url(self) -> str:
        return f"{self.base_url}/v1/models"

    def start(self, wait_ready: bool = True, timeout: int = 1800) -> None:
        """啟動 vLLM serve 程序"""
        if self._process and self._process.poll() is None:
            print("[Engine] vLLM 伺服器已在運行中")
            return

        self.settings.inject_env_vars()
        # 金鑰不進命令列參數（見 _without_api_key_arg），改由環境變數傳入。
        args = _without_api_key_arg(self.settings.build_vllm_serve_args())
        cmd = [sys.executable, "-m", "vllm.entrypoints.openai.api_server"] + args

        print(f"[Engine] 啟動指令: {' '.join(cmd)}")
        print(f"[Engine] 模型路徑: {self.settings.resolved_model_path}")
        print(f"[Engine] 監聽地址: {self.settings.api_host}:{self.settings.api_port}")

        # 明確傳遞環境變數到子進程
        env = os.environ.copy()
        for env_key in _VLLM_ENV_VARS_TO_STRIP:
            env.pop(env_key, None)
        api_key = getattr(self.settings, "api_key", "") or ""
        if api_key:
            env["VLLM_API_KEY"] = api_key

        # 建立日誌目錄和日誌檔案
        if self.alias:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            # 將 alias 中的斜線替換為底線，避免被解釋為目錄分隔符
            safe_alias = self.alias.replace("/", "_").replace("\\", "_")
            log_file_path = LOGS_DIR / f"{safe_alias}.log"
            print(f"[Engine] 日誌檔案: {log_file_path}")
            mode = "a" if self._log_started else "w"
            self._log_handle = open(log_file_path, mode, encoding="utf-8", buffering=1)
            if self._log_started:
                self._log_handle.write(
                    f"\n===== [launcher] {time.strftime('%Y-%m-%d %H:%M:%S')} 重新啟動 vLLM =====\n"
                )
            self._log_started = True
            stdout_target = self._log_handle
            stderr_target = self._log_handle
        else:
            # 若無 alias，使用預設行為（輸出到 sys.stdout/stderr）
            stdout_target = sys.stdout
            stderr_target = sys.stderr
        
        self._process = subprocess.Popen(
            cmd,
            stdout=stdout_target,
            stderr=stderr_target,
            env=env,
            # 讓 vLLM 子進程成為獨立 session，停止時可一次終止整個進程群組。
            start_new_session=(os.name != "nt"),
        )

        if wait_ready:
            self._wait_for_ready(timeout)

    def _wait_for_ready(self, timeout: int) -> None:
        """等待伺服器就緒（改進的健康檢查）"""
        print(f"[Engine] 等待伺服器就緒 (逾時: {timeout}s)...")
        start = time.time()
        consecutive_failures = 0
        last_error = None
        
        while time.time() - start < timeout:
            elapsed = time.time() - start
            
            # 檢查程序是否還活著
            if self._process and self._process.poll() is not None:
                returncode = self._process.returncode
                error_msg = (
                    f"[Engine] vLLM 程序異常退出\n"
                    f"  退出碼: {returncode}\n"
                    f"  已耗時: {elapsed:.1f}s\n"
                    f"  提示: 檢查 GPU 記憶體、CUDA 版本、模型路徑"
                )
                if last_error:
                    error_msg += f"\n  最後錯誤: {last_error}"
                raise RuntimeError(error_msg)
            
            try:
                # 先檢查 health 端點。探測的是本機的 vLLM，不可走 HTTP_PROXY：
                # 為了下載模型而設了代理（沒設 NO_PROXY）的主機上，httpx 會把
                # 127.0.0.1 也送去代理，永遠等不到就緒，逾時後反而把正常的服務停掉。
                resp = httpx.get(self.health_url, timeout=5, trust_env=False)
                if resp.status_code == 200:
                    # 再檢查 models 端點確認模型已載入
                    try:
                        models_resp = httpx.get(
                            self.models_url,
                            headers={"Authorization": f"Bearer {self.settings.api_key}"},
                            timeout=5,
                            trust_env=False,
                        )
                        if models_resp.status_code == 200:
                            elapsed = time.time() - start
                            print(f"[Engine] 伺服器就緒！耗時 {elapsed:.1f}s")
                            print(f"[Engine] 已載入模型: {models_resp.json().get('data', [{}])[0].get('id', 'unknown') if models_resp.json().get('data') else 'unknown'}")
                            return
                    except Exception as e:
                        last_error = f"models 端點檢查失敗: {e}"
                        # health 正常但 models 失敗，繼續等待
                
                consecutive_failures = 0
                
            except httpx.ConnectError as e:
                last_error = f"連接錯誤: {e}"
                consecutive_failures += 1
            except httpx.ReadTimeout as e:
                last_error = f"讀取逾時: {e}"
                consecutive_failures += 1
            except Exception as e:
                last_error = f"未預期錯誤: {e}"
                consecutive_failures += 1
            
            # 如果連續失敗太多次，提示可能的問題
            if consecutive_failures > 0 and consecutive_failures % 10 == 0:
                print(f"[Engine] 等待中... ({elapsed:.1f}s / {timeout}s) - 連續失敗 {consecutive_failures} 次")
                if last_error:
                    print(f"[Engine] 最後錯誤: {last_error}")
            
            # 動態調整等待時間（早期更頻繁檢查）
            if elapsed < 30:
                sleep_time = 2
            elif elapsed < 120:
                sleep_time = 5
            else:
                sleep_time = 10
            
            time.sleep(sleep_time)

        # 超時
        error_msg = f"[Engine] 伺服器在 {timeout}s 內未就緒"
        if last_error:
            error_msg += f"\n  最後錯誤: {last_error}"
        error_msg += "\n  提示: 增加 timeout 參數或檢查伺服器日誌"
        self.stop()
        raise TimeoutError(error_msg)

    def stop(self) -> None:
        """停止 vLLM 伺服器（改進的進程管理）"""
        # 關閉 HTTP 客戶端連線池
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                # 連線池關閉失敗可忽略
                pass
            self._http_client = None
        
        interrupted: BaseException | None = None
        if self._process and self._process.poll() is None:
            print("[Engine] 正在停止 vLLM 伺服器...")

            pid = self._process.pid
            # 先嘗試温和結束 (SIGTERM)
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except ProcessLookupError:
                    # 進程已不存在
                    pass
            else:
                self._process.send_signal(signal.SIGTERM)

            try:
                # 等待最多 30 秒
                self._process.wait(timeout=30)
                print("[Engine] 伺服器已正常停止")
            except subprocess.TimeoutExpired:
                # 如果超時，強制終止 (SIGKILL)
                interrupted = self._force_kill(self._process, pid)
            except (KeyboardInterrupt, SystemExit) as exc:
                # 等待期間收到信號（例如 SIGTERM 轉成的 KeyboardInterrupt）：
                # 先完成 SIGKILL，再把中斷丟出，否則不理會 SIGTERM 的
                # vLLM 會殘留佔著 GPU 與 port。
                interrupted = exc
                self._force_kill(self._process, pid)

        elif self._process is not None and os.name != "nt":
            # 主程序已自行結束（例如崩潰）：同一程序群組裡可能還留著 vLLM 的 worker，
            # 佔著 GPU 記憶體或 port，重啟前要一併清掉。
            print(f"[Engine] vLLM 主程序已結束（退出碼 {self._process.returncode}），清理殘留子程序")
            self._kill_leftover_group(self._process.pid)
        else:
            print("[Engine] 伺服器未運行或已停止")

        self._process = None

        # 關閉日誌檔案句柄
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:
                # 日誌檔關閉失敗可忽略
                pass
            self._log_handle = None

        if interrupted is not None:
            raise interrupted

    def _force_kill(self, process: subprocess.Popen, pid: int) -> BaseException | None:
        """送出 SIGKILL 並等待程序結束；回傳等待期間收到的中斷（若有）。"""
        print("[Engine] 温和停止超時，強制終止...")
        if os.name != "nt":
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except ProcessLookupError:
                # Process already terminated
                pass
        else:
            process.kill()
        try:
            process.wait(timeout=5)
            print("[Engine] 伺服器已強制停止")
        except subprocess.TimeoutExpired:
            print("[Engine] 警告: 無法停止進程，可能成為僵屍進程")
        except (KeyboardInterrupt, SystemExit) as exc:
            # SIGKILL 已送出，清理仍要繼續；呼叫端會把中斷重新丟出
            return exc
        return None

    @staticmethod
    def _kill_leftover_group(pgid: int) -> None:
        """終止已結束主程序留下的程序群組（start_new_session 讓群組 ID 等於主程序 PID）。"""
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + _LEFTOVER_GRACE_SECONDS
        while time.monotonic() < deadline:
            time.sleep(0.2)
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
        print("[Engine] 殘留子程序未在期限內結束，強制終止")
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return  # 群組剛好在寬限期結束後自行退出，已無程序可終止

    def returncode(self) -> int | None:
        """vLLM 子程序已結束時回傳退出碼；仍在執行（或尚未啟動）回傳 None。"""
        if self._process is None:
            return None
        return self._process.poll()

    def is_running(self) -> bool:
        """檢查伺服器是否運行中"""
        if self._process is None or self._process.poll() is not None:
            return False
        try:
            client = self._get_http_client()
            resp = client.get(self.health_url, timeout=5)
            return resp.status_code == 200
        except httpx.HTTPError:
            # 只做狀態探測：所有傳輸錯誤（連線重置、逾時、協定錯誤等）
            # 都視為未就緒，不可往外拋讓 print_status 把整批服務停掉。
            return False

    def print_status(self) -> None:
        """輸出伺服器狀態"""
        running = self.is_running()
        print(f"\n{'='*60}")
        print("  vLLM 伺服器狀態")
        print(f"{'='*60}")
        print(f"  狀態:     {'RUNNING' if running else 'STOPPED'}")
        print(f"  地址:     {self.base_url}")
        print(f"  模型:     {self.settings.model_name}")
        print(f"  路徑:     {self.settings.resolved_model_path}")
        print(f"  快取目錄: {self.settings.hf_cache_dir}")
        print(f"  最大長度: {self.settings.max_model_len}")
        print(f"  併發數:   {self.settings.max_num_seqs}")
        print(f"  GPU利用:  {self.settings.gpu_memory_utilization}")
        print(f"{'='*60}\n")
