"""Rubric API routes for AI Teacher Judge integration."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from app.ai.teacher_judge.export import export_to_excel
from app.ai.teacher_judge.rubric_normalization import normalize_items_for_export
from app.ai.teacher_judge.schemas import TeacherJudgeRubricExportRequest
from app.api.deps.auth import InstructorUser
from app.core.i18n import t

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rubric", tags=["rubric"])

# 單次匯出最多接受的評分項目數。超過就直接拒絕，避免 openpyxl
# 在大量項目上逐格建置樣式時佔用過久的執行時間。
MAX_RUBRIC_EXPORT_ITEMS = 500


@router.post("/download-excel")
def download_excel(
    current_user: InstructorUser,
    payload: TeacherJudgeRubricExportRequest,
) -> Response:
    """
    接收評分項目列表，產出並回傳 .xlsx 檔案。

    限制：Teacher / Admin 角色可使用。

    刻意用一般 def 而非 async def：正規化與 openpyxl 產檔都是純
    CPU 工作，沒有任何 await，FastAPI 會把同步端點放到 threadpool
    執行，不會凍住 event loop。
    """
    if len(payload.items) > MAX_RUBRIC_EXPORT_ITEMS:
        raise HTTPException(
            status_code=422,
            detail=t(
                "rubric.tooManyItemsToExport",
                max_items=MAX_RUBRIC_EXPORT_ITEMS,
            ),
        )

    items = normalize_items_for_export(payload.items)
    summary = payload.summary

    if not items:
        raise HTTPException(status_code=400, detail=t("rubric.noItemsToExport"))

    logger.info(
        f"User {current_user.email} downloaded rubric excel with {len(items)} items"
    )

    excel_bytes = export_to_excel(items, summary=summary)
    return Response(
        content=excel_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=rubric.xlsx"},
    )

