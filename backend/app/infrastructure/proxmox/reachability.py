"""判斷一個失敗的 PVE 請求是不是「對方根本沒有回應」。

給要對很多台機器逐台發請求的工作用：同一個節點已經等到逾時一次，其他機器再問也
只是再等一次。PVE 有回應、只是拒絕或處理失敗的（權限、設定檔錯誤）不算。
"""

from __future__ import annotations

import requests
from proxmoxer.core import ResourceException

# 504 是中途的代理等不到回應；595～599 是 pveproxy 把請求轉給別的節點時連線層的
# 失敗，由 AnyEvent::HTTP 回報（連不上、等不到回應、中途斷線）
_NO_ANSWER_STATUSES = frozenset({504, *range(595, 600)})


def did_not_answer(exc: BaseException | None) -> bool:
    """``exc`` 或它的原因（``raise ... from``）是不是連不上或等到逾時。"""
    while exc is not None:
        if isinstance(
            exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
        ):
            return True
        if isinstance(exc, ResourceException):
            return int(exc.status_code) in _NO_ANSWER_STATUSES
        exc = exc.__cause__
    return False


__all__ = ["did_not_answer"]
