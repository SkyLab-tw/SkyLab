"""VMRequest 結案標記：資源被刪除／轉範本後寫進申請單的固定字串。

這些字串是跨模組的狀態協定（resource_service 寫入、jobs_service 與前端
判讀），放在 domain 層讓讀寫雙方都從同一個地方拿，不用互相 import service。
"""

from __future__ import annotations

RESOURCE_DELETED_BY_USER_MARKER = "Resource deleted by user"
RESOURCE_DELETED_ORPHAN_MARKER = "Resource deleted (orphan DB cleanup)"
RESOURCE_CONVERTED_TO_TEMPLATE_MARKER = "Resource converted to template"

RESOURCE_DELETED_MARKERS = frozenset(
    {
        RESOURCE_DELETED_BY_USER_MARKER,
        RESOURCE_DELETED_ORPHAN_MARKER,
        RESOURCE_CONVERTED_TO_TEMPLATE_MARKER,
    }
)

# GPU 記憶體不足、暫時開不了機時寫進 ``resource_warning`` 的固定標記。
# 資料庫只存標記，顯示時才依目前語言轉換（見 vm_request_service._to_public）；
# 舊資料存的是中文原文，判斷「正在等 GPU」時要兩者都認。
GPU_WAIT_MARKER = "gpu_waiting"
GPU_WAIT_LEGACY_WARNING = (
    "GPU 記憶體不足，機器暫時無法開機；系統會自動重試，等待 GPU 資源釋出"
)
GPU_WAIT_MARKERS = frozenset({GPU_WAIT_MARKER, GPU_WAIT_LEGACY_WARNING})

__all__ = [
    "GPU_WAIT_LEGACY_WARNING",
    "GPU_WAIT_MARKER",
    "GPU_WAIT_MARKERS",
    "RESOURCE_CONVERTED_TO_TEMPLATE_MARKER",
    "RESOURCE_DELETED_BY_USER_MARKER",
    "RESOURCE_DELETED_MARKERS",
    "RESOURCE_DELETED_ORPHAN_MARKER",
]
