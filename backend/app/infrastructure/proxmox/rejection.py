"""判斷一個會產生 PVE 任務的請求，失敗時能不能確定任務沒有開始。

操作租約在送出請求前先寫一筆「結果不明」的圍欄。請求失敗時只有兩種處理：確定
沒有任務，圍欄立刻拿掉；其他一律當成結果不明，圍欄留著，之後由對帳去問 PVE。
判斷錯的代價不對稱：把「不明」當成「沒有」會讓兩個操作同時動一台機器，把「沒有」
當成「不明」只是晚幾分鐘放行，所以這裡只列得出理由的情況，列不出的都算不明。
"""

from __future__ import annotations

import requests
from proxmoxer import AuthenticationError
from proxmoxer.core import ResourceException
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError

# pveproxy 把請求轉給別的節點或 pvedaemon 時，連線層的失敗以 AnyEvent::HTTP 的
# 59x 回報。只有 595 是連線沒有建立；596 也包含「請求送出後 30 秒沒有回應」。
_PVE_PROXY_CONNECT_FAILED = 595

# PVE 先啟動 worker、再把它記進 active 清單；拿不到這個清單的鎖時回的是 500，
# 但任務已經在跑了。其他 500 都是 worker 啟動前（或啟動失敗並已收掉）丟的。
_WORKER_REGISTRY_PATH = "/var/log/pve/tasks"


def task_never_started(exc: BaseException) -> bool:
    """這個例外是否代表 PVE 沒有開始任務；分不清時回 False。"""
    if isinstance(exc, ResourceException):
        return _is_explicit_refusal(exc)
    if isinstance(exc, AuthenticationError):
        # 換 ticket 失敗：真正的請求還沒送出
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        # ConnectTimeout 也是 ConnectionError。client 對讀取錯誤不重送，所以
        # MaxRetryError 的原因是連線類時，每一次嘗試都沒有連上。
        cause = exc.args[0] if exc.args else None
        return isinstance(cause, MaxRetryError) and isinstance(
            cause.reason, ConnectTimeoutError
        )
    return False


def _is_explicit_refusal(exc: ResourceException) -> bool:
    status = int(exc.status_code)
    if status == 500:
        return _WORKER_REGISTRY_PATH not in str(exc)
    # 408 是逾時；502～504 與 59x 是中途的代理斷線或逾時，請求可能已經送到
    return (400 <= status < 500 and status != 408) or status in (
        501,
        _PVE_PROXY_CONNECT_FAILED,
    )


__all__ = ["task_never_started"]
