"""Persistent Teacher Judge session workflow."""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict, TypeGuard

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, desc, func, select

from app.ai.monitoring import record_ai_template_call
from app.ai.teacher_judge.attachment_service import (
    attachment_compact_context,
    attachment_context,
    attachment_public,
    storage_path,
)
from app.ai.teacher_judge.automation_support import (
    AutomationSupportBlocker,
)
from app.ai.teacher_judge.config import settings as teacher_judge_settings
from app.ai.teacher_judge.file_service import (
    FileDeleteStage,
    clone_file_asset,
    discard_file_asset,
    finalize_file_delete,
    held_by_trashed_session,
    restore_file_delete,
    stage_file_delete,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricChatMessage,
    TeacherJudgeRubricItem,
    TeacherJudgeSessionMessagePublic,
    TeacherJudgeSessionPublic,
)
from app.ai.teacher_judge.service import summarize_conversation
from app.core.db import engine, run_db_in_threadpool
from app.core.i18n import t
from app.exceptions import ConflictError
from app.infrastructure.worker import submit
from app.models.audit_log import AuditAction
from app.models.teacher_judge_attachment import (
    TeacherJudgeMessageAttachment,
    TeacherJudgeSessionAttachment,
)
from app.models.teacher_judge_file import TeacherJudgeFile, TeacherJudgeFileStatus
from app.models.teacher_judge_run_batch import TeacherJudgeRunBatch
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptArtifact
from app.models.teacher_judge_script_run import TeacherJudgeScriptRun
from app.models.teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeMessageType,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
    TeacherJudgeSessionStatus,
)
from app.models.teaching_class import PUBLISHED_WEEK_STATUSES, TeachingClassWeek
from app.models.trash import with_trashed
from app.services.recycle_bin.core import mark_trashed
from app.services.user import audit_service

logger = logging.getLogger(__name__)

HISTORY_MESSAGE_LIMIT = 20
HISTORY_CHARACTER_LIMIT = 24000
SUMMARY_TURN_INTERVAL = 10
SUMMARY_CONTEXT_CHARACTER_LIMIT = 8000
WORKFLOW_ITEM_LIMIT = 50
WORKFLOW_FOCUS_LIMIT = 8
WORKFLOW_TEXT_LIMIT = 240
WORKFLOW_CONTENT_LIMIT = 4000
_FOCUS_RESOLVED_STATUSES = frozenset({"ready", "teacher_review", "none", "resolved"})
_WHITESPACE_ENTITIES = re.compile(r"(?:&#x20;|&#32;|&nbsp;)", re.IGNORECASE)
# 機密遮蔽：關鍵字可帶識別字前綴（POSTGRES_PASSWORD=、OPENAI_API_KEY=），
# 分隔符允許 JSON 寫法（"password": "x"、{\"password\": \"x\"}），值可被引號包住
# 且前後引號相同、支援跳脫（"a\"bc"）。分隔符只用一段 \s*，避免在長空白上
# 二次方回溯；Authorization 的 scheme 只吃同一行的空白，避免跨行吃掉下一行。
# scheme 前面的跳脫引號、f 字串引號與反引號也屬於值的一部分，整段遮掉；
# 跳脫引號包住且含空白的值也要整段遮掉，不能只遮到第一個空白。
# 前綴設上限，避免在長字串上反覆回溯。
_AUTHORIZATION_SECRET_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"([\w-]{0,64}authorization)"
    r"((?:\s*\\?[\"'])?\s*[:=]\s*)"
    r"(?:[A-Za-z][\w-]*[ \t]+)?"
    r"((?:\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|"
    r'\\"(?:[^"\\\n])*\\"|'
    r"(?:[A-Za-z]{0,2}\\?[\"'`])[A-Za-z][\w-]*[ \t]+[^\s,;]+"
    r"|[^\s,;]+))"
)
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"([\w-]{0,64}(?:password|passwd|token|secret(?:[_-]?(?:access[_-]?)?key)?|api[_-]?key))"
    r"((?:\s*\\?[\"'])?\s*[:=]\s*)"
    r"((?:\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|"
    r'\\"(?:[^"\\\n])*\\"|'
    r"[^\s,;]+))"
)
# 有界量詞避免 polynomial ReDoS（CodeQL py/polynomial-redos）：
# header 詞彙固定為大寫（RSA/EC/OPENSSH/ENCRYPTED…），本體長度設上限
_PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----"
    r"[\s\S]{0,16384}?"
    r"-----END [A-Z ]{0,40}PRIVATE KEY-----"
)


@dataclass(frozen=True, slots=True)
class _SummaryJobSnapshot:
    """Immutable data captured before a summary worker calls the model."""

    session_id: uuid.UUID
    teaching_class_id: uuid.UUID
    boundary_message_id: uuid.UUID
    assistant_count: int
    selected_file_id: uuid.UUID | None
    analysis_revision: int | None
    messages: tuple[TeacherJudgeRubricChatMessage, ...]
    previous_summary: str
    user_id: uuid.UUID | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _redact_secret_match(match: re.Match[str]) -> str:
    value = match.group(3)
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return f"{match.group(1)}{match.group(2)}{value[0]}[REDACTED]{value[0]}"
    return f"{match.group(1)}{match.group(2)}[REDACTED]"


def redact_message_content(value: str) -> str:
    redacted = _AUTHORIZATION_SECRET_PATTERN.sub(_redact_secret_match, value)
    redacted = _SECRET_ASSIGNMENT_PATTERN.sub(_redact_secret_match, redacted)
    return _PRIVATE_KEY_PATTERN.sub("[REDACTED PRIVATE KEY]", redacted)


class WorkflowMessage(TypedDict):
    """Safe teacher-facing projection of a workflow result."""

    content: str
    metadata: dict[str, Any]


def _workflow_text(value: Any, limit: int = WORKFLOW_TEXT_LIMIT) -> str:
    """Normalize a value before placing it in a teacher-facing projection."""
    if isinstance(value, (dict, list, tuple, set)):
        return ""
    text = " ".join(str(value or "").split())
    return redact_message_content(text)[:limit]


def _workflow_issue_text(value: Any) -> str:
    """Keep review summaries readable without copying code or raw output."""
    if not isinstance(value, str):
        return ""
    lowered = value.lower()
    if (
        "```" in value
        or "traceback" in lowered
        or "script_content" in lowered
        or "stdout:" in lowered
        or "stderr:" in lowered
    ):
        return "審查回報含詳細內容，已省略原文。"
    return _workflow_text(value, WORKFLOW_TEXT_LIMIT)


def _workflow_source_revision(
    source_file_id: uuid.UUID | str | None,
    analysis_revision: int | None,
) -> tuple[str | None, int | None]:
    source = str(source_file_id) if source_file_id is not None else None
    return source, analysis_revision


def _workflow_item_id(row: dict[str, Any]) -> str | None:
    item_id = row.get("item_id") or row.get("target_item_id") or row.get("id")
    operation = row.get("operation")
    if item_id is None and isinstance(operation, dict):
        item_id = operation.get("id")
    if isinstance(operation, dict) and isinstance(operation.get("item"), dict):
        item_id = item_id or operation["item"].get("id")
    if item_id is None and isinstance(row.get("source_index"), int):
        item_id = f"attachment-item-{row['source_index']}"
    value = _workflow_text(item_id, 120)
    return value or None


def _workflow_status(status: Any) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in {"missing_info", "partial", "needs_information"}:
        return "needs_information"
    if normalized in {"manual", "unsupported"}:
        return "unsupported"
    if normalized in {"analysis_error", "failed", "error"}:
        return "analysis_error"
    if normalized in {"ready", "teacher_review", "none", "resolved"}:
        return normalized
    return "analysis_error"


def _workflow_item_result(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    status = _workflow_status(row.get("status"))
    title = (
        _workflow_text(row.get("title") or row.get("source_label"))
        or "未命名項目"
    )
    item_id = _workflow_item_id(row)
    missing = row.get("missing_information")
    missing_information = [
        _workflow_text(value, 120)
        for value in (missing if isinstance(missing, list) else [])
        if _workflow_text(value, 120)
    ][:5]
    detail = _workflow_issue_text(row.get("detail"))
    reason_code = _workflow_text(
        row.get("reason_code")
        or (
            "automatic_detection_information_missing"
            if status == "needs_information"
            else "automatic_detection_unsupported"
            if status == "unsupported"
            else "teacher_judge_analysis_failed"
            if status == "analysis_error"
            else ""
        ),
        100,
    )
    known = row.get("known_information")
    known_information = [
        _workflow_text(value, 120)
        for value in (known if isinstance(known, list) else [])
        if _workflow_text(value, 120)
    ][:3]
    description = _workflow_text(row.get("description"), WORKFLOW_TEXT_LIMIT)
    if description and not known_information:
        known_information = [description]

    result: dict[str, Any] = {
        "item_id": item_id,
        "title": title,
        "status": status,
        "missing_information": missing_information,
        "reason_code": reason_code,
    }
    source_index = row.get("source_index")
    if isinstance(source_index, int) and source_index > 0:
        result["source_index"] = source_index
    source_label = _workflow_text(row.get("source_label"), 80)
    if source_label:
        result["source_label"] = source_label
    if known_information:
        result["known_information"] = known_information
    if detail:
        result["detail"] = detail
    if row.get("step_id"):
        result["step_id"] = _workflow_text(row["step_id"], 120)
    if isinstance(row.get("step_index"), int):
        result["step_index"] = row["step_index"]
    if isinstance(row.get("issues"), list):
        result["issues"] = [
            {
                "step_id": _workflow_text(issue.get("step_id"), 120),
                "step_index": issue.get("step_index"),
                "detail": _workflow_issue_text(issue.get("detail") or issue.get("message")),
            }
            for issue in row["issues"][:16]
            if isinstance(issue, dict)
        ]
    # ProposalPanel uses the operation to match a row back to a staged item.
    # Keep only the normalized item identity and operation, never arbitrary model
    # payloads or raw attachment text in the compact workflow projection.
    operation = row.get("operation")
    if isinstance(operation, dict):
        operation_id = _workflow_item_id({"operation": operation})
        if operation_id:
            result["operation"] = {"id": operation_id}
    return result


def normalize_workflow_item_results(
    item_results: list[Any] | None,
) -> list[dict[str, Any]]:
    """Return the bounded, teacher-safe rows shared by UI and history metadata."""
    return [
        result
        for row in (item_results or [])[:WORKFLOW_ITEM_LIMIT]
        if (result := _workflow_item_result(row)) is not None
    ]


def conversation_focus_from_item_results(
    item_results: list[Any] | None,
    *,
    source_file_id: uuid.UUID | str | None = None,
    analysis_revision: int | None = None,
    turn_kind: str = "follow_up",
) -> dict[str, Any]:
    """Project itemwise or server blocker rows into compact next-turn memory."""
    source, revision = _workflow_source_revision(source_file_id, analysis_revision)
    normalized_rows = normalize_workflow_item_results(item_results)
    unresolved: list[dict[str, Any]] = []
    for index, row in enumerate(normalized_rows):
        status = row["status"]
        if status in _FOCUS_RESOLVED_STATUSES:
            continue
        focus_key = row.get("item_id") or f"workflow-item-{index + 1}"
        requirement: dict[str, Any] = {
            "focus_key": _workflow_text(focus_key, 80),
            "status": status,
            "known_information": row.get("known_information", []),
            "missing_information": row.get("missing_information", []),
            "reason_code": row.get("reason_code", ""),
        }
        if row.get("item_id"):
            requirement["target_item_id"] = row["item_id"]
        if row.get("detail"):
            requirement["detail"] = _workflow_text(row["detail"], 240)
        unresolved.append(requirement)
        if len(unresolved) >= WORKFLOW_FOCUS_LIMIT:
            break

    # A resolved snapshot is intentional: it prevents bounded_history from
    # reviving an older unresolved turn for the same source/revision.
    if not unresolved:
        unresolved = [
            {
                "focus_key": "workflow",
                "status": "none",
                "known_information": [],
                "missing_information": [],
                "reason_code": "",
            }
        ]
    safe_turn_kind = turn_kind if turn_kind in {"question", "requirement", "follow_up"} else "follow_up"
    return {
        "turn_kind": safe_turn_kind,
        "source_file_id": source,
        "analysis_revision": revision,
        "requirements": unresolved[:WORKFLOW_FOCUS_LIMIT],
    }


def _workflow_blocker_line(row: dict[str, Any]) -> str:
    """Render one bounded, actionable readiness explanation for a teacher."""
    title = _workflow_text(row.get("title")) or "未命名項目"
    status = _workflow_status(row.get("status"))
    if status == "needs_information":
        missing = "、".join(row.get("missing_information") or [])
        question = (
            "請提供該程式／檔案的絕對路徑。"
            if any(marker in missing for marker in ("工作目錄", "路徑"))
            else ""
        )
        return f"「{title}」已確認檢查目標，但還缺少：{missing or '會影響檢查範圍或判定的資訊'}。{question}"
    if status == "unsupported":
        detail = _workflow_issue_text(row.get("detail"))
        if detail:
            return f"「{title}」目前無法安全自動取得證據：{detail.rstrip('。')}。"
        return (
            f"「{title}」目前沒有可安全執行的取證方式；"
            "請改由導師查看，或補充可讀取的檔案、服務或命令結果。"
        )
    if status == "analysis_error":
        detail = _workflow_issue_text(row.get("detail"))
        if detail:
            return f"「{title}」這次核對未完成：{detail.rstrip('。')}。"
        return f"「{title}」這次核對未完成，請稍後重試。"
    return f"「{title}」目前不需要額外處理。"


def _workflow_metadata(
    *,
    status: str,
    stage: str,
    source_file_id: uuid.UUID | str | None,
    analysis_revision: int | None,
    item_results: list[dict[str, Any]] | None = None,
    conversation_focus: dict[str, Any] | None = None,
    reason_code: str | None = None,
    script_ready: bool | None = None,
    artifact_id: uuid.UUID | str | None = None,
    issue_summary: list[str] | None = None,
) -> dict[str, Any]:
    source, revision = _workflow_source_revision(source_file_id, analysis_revision)
    metadata: dict[str, Any] = {
        "status": status,
        "stage": stage,
        "source_file_id": source,
        "analysis_revision": revision,
    }
    if item_results is not None:
        metadata["item_results"] = [
            row for row in item_results[:WORKFLOW_ITEM_LIMIT] if isinstance(row, dict)
        ]
    if conversation_focus is not None:
        metadata["conversation_focus"] = conversation_focus
    if reason_code:
        metadata["reason_code"] = _workflow_text(reason_code, 100)
    if script_ready is not None:
        metadata["script_ready"] = script_ready
    if artifact_id is not None:
        metadata["artifact_id"] = str(artifact_id)
    if issue_summary:
        metadata["issue_summary"] = [
            _workflow_text(issue, WORKFLOW_TEXT_LIMIT)
            for issue in issue_summary[:3]
            if _workflow_text(issue, WORKFLOW_TEXT_LIMIT)
        ]
    return metadata


def _proposal_candidate(raw: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Unwrap one proposal row into (item copy, lower-cased operation).

    Rows may nest the item under ``item`` or be the item itself; the operation
    is accepted under the ``operation`` / ``action`` / ``op`` aliases.
    """
    nested = raw.get("item")
    candidate = dict(nested) if isinstance(nested, dict) else dict(raw)
    operation = str(
        raw.get("operation") or raw.get("action") or raw.get("op") or ""
    ).lower()
    return candidate, operation


def reanalysis_workflow_message(
    blockers: list[AutomationSupportBlocker] | None,
    *,
    source_file_id: uuid.UUID | str | None,
    analysis_revision: int | None,
    proposal: list[dict[str, Any]] | None = None,
) -> WorkflowMessage:
    """Build the single safe projection used by refine Chat and page notices."""
    raw_blocker_rows = normalize_workflow_item_results(
        [dict(blocker) for blocker in (blockers or [])]
    )
    grouped: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(raw_blocker_rows):
        key = row.get("item_id") or f"blocker-{index}"
        issue = {
            "step_id": row.get("step_id"),
            "step_index": row.get("step_index"),
            "detail": row.get("detail", ""),
        }
        if key not in grouped:
            grouped[key] = {**row, "issues": [*row.get("issues", []), issue]}
            continue
        existing = grouped[key]
        if issue not in existing["issues"]:
            existing["issues"].append(issue)
        for nested in row.get("issues", []):
            if nested not in existing["issues"]:
                existing["issues"].append(nested)
        existing["missing_information"] = list(
            dict.fromkeys(
                [
                    *existing["missing_information"],
                    *row["missing_information"],
                ]
            )
        )
        details = list(
            dict.fromkeys(
                issue["detail"] for issue in existing["issues"] if issue["detail"]
            )
        )
        existing["detail"] = "；".join(details)[:WORKFLOW_TEXT_LIMIT]
        if row["status"] == "analysis_error":
            existing["status"] = "analysis_error"
    blocker_rows = list(grouped.values())
    proposal_rows: list[dict[str, Any]] = []
    for raw in (proposal or [])[:WORKFLOW_ITEM_LIMIT]:
        if not isinstance(raw, dict):
            continue
        candidate, operation = _proposal_candidate(raw)
        item_id = _workflow_item_id(candidate)
        if not item_id:
            continue
        candidate["item_id"] = item_id
        candidate["operation"] = {"id": item_id}
        candidate["status"] = "ready" if operation in {"delete", "remove"} else raw.get("status")
        if not candidate["status"]:
            detectable = str(candidate.get("detectable") or "").strip().lower()
            candidate["status"] = (
                "unsupported"
                if detectable == "manual"
                else "needs_information"
                if (
                    detectable == "partial"
                    or not _workflow_text(candidate.get("detection_method"), 1)
                    or not isinstance(candidate.get("check_steps"), list)
                    or not candidate.get("check_steps")
                )
                else "teacher_review"
                if str(candidate.get("judgement_mode") or "ai") == "teacher"
                else "ready"
            )
        if (result := _workflow_item_result(candidate)) is not None:
            proposal_rows.append(result)

    rows_by_item_id = {
        row["item_id"]: row
        for row in proposal_rows
        if row.get("item_id")
    }
    for blocker in blocker_rows:
        item_id = blocker.get("item_id")
        if item_id and item_id in rows_by_item_id:
            # Blocker rows never carry an "operation" key, so the proposal's
            # operation survives the merge.
            rows_by_item_id[item_id].update(blocker)
        else:
            proposal_rows.append(blocker)
            if item_id:
                rows_by_item_id[item_id] = blocker
    workflow_rows = proposal_rows
    focus = conversation_focus_from_item_results(
        workflow_rows,
        source_file_id=source_file_id,
        analysis_revision=analysis_revision,
        turn_kind="follow_up",
    )
    if blocker_rows:
        lines = ["重新核對後，以下項目還需要處理："]
        for row in blocker_rows[:WORKFLOW_FOCUS_LIMIT]:
            lines.append(_workflow_blocker_line(row))
        lines.append(
            "檢查表已保留；請依上列缺口補充資訊或調整檢查方式後，再重新製作腳本。"
        )
        status = (
            "analysis_error"
            if any(row["status"] == "analysis_error" for row in blocker_rows)
            else "needs_information"
            if any(row["status"] == "needs_information" for row in blocker_rows)
            else "unsupported"
        )
        return {
            "content": "\n".join(lines)[:WORKFLOW_CONTENT_LIMIT],
            "metadata": _workflow_metadata(
                status=status,
                stage="reanalysis",
                source_file_id=source_file_id,
                analysis_revision=analysis_revision,
                item_results=workflow_rows,
                conversation_focus=focus,
                reason_code=(
                    "check_plan_contract_invalid"
                    if status == "analysis_error"
                    else "automatic_detection_information_missing"
                    if status == "needs_information"
                    else "automatic_detection_unsupported"
                ),
                script_ready=False,
            ),
        }

    return {
        "content": (
            "重新核對已完成，所有檢查項目都具備腳本所需的取證資訊；"
            "目前檢查表已保留，可開始製作檢查腳本。"
        ),
        "metadata": _workflow_metadata(
            status="resolved",
            stage="reanalysis",
            source_file_id=source_file_id,
            analysis_revision=analysis_revision,
            item_results=workflow_rows,
            conversation_focus=focus,
            reason_code="reanalysis_ready",
            script_ready=True,
        ),
    }


def script_blocker_workflow_message(
    blockers: list[AutomationSupportBlocker] | list[dict[str, Any]] | None,
    *,
    source_file_id: uuid.UUID | str | None,
    analysis_revision: int | None,
    stage: str = "script_preflight",
    reason_code: str = "teacher_judge_script_not_ready",
) -> WorkflowMessage:
    """Format deterministic script preflight blockers for Chat persistence."""
    rows = [
        result
        for blocker in (blockers or [])
        if isinstance(blocker, dict)
        and (result := _workflow_item_result(blocker)) is not None
    ]
    focus = conversation_focus_from_item_results(
        rows,
        source_file_id=source_file_id,
        analysis_revision=analysis_revision,
        turn_kind="follow_up",
    )
    lines = ["目前檢查表尚未具備製作檢查腳本的條件："]
    for row in rows[:WORKFLOW_FOCUS_LIMIT]:
        lines.append(_workflow_blocker_line(row))
    lines.append(
        "檢查表已保留；請依上列缺口補充資訊或調整檢查方式後，再重新製作腳本。"
    )
    status = (
        "analysis_error"
        if any(row["status"] == "analysis_error" for row in rows)
        else "needs_information"
        if any(row["status"] == "needs_information" for row in rows)
        else "unsupported"
        if rows
        else "analysis_error"
    )
    return {
        "content": "\n".join(lines)[:WORKFLOW_CONTENT_LIMIT],
        "metadata": _workflow_metadata(
            status=status,
            stage=stage,
            source_file_id=source_file_id,
            analysis_revision=analysis_revision,
            item_results=rows,
            conversation_focus=focus,
            reason_code=reason_code,
            script_ready=False,
        ),
    }


def workflow_error_message(
    *,
    stage: str,
    status_code: int | None = None,
    source_file_id: uuid.UUID | str | None = None,
    analysis_revision: int | None = None,
    reason_code: str | None = None,
) -> WorkflowMessage:
    """Return a sanitized processing failure without blaming the teacher."""
    code = reason_code
    if not code:
        code = (
            f"{stage}_timeout"
            if status_code == 504
            else f"{stage}_unavailable"
            if status_code in {502, 503}
            else f"{stage}_failed"
        )
    stage_labels = {
        "reanalysis": "AI 重新核對",
        "script_generation": "腳本製作",
        "script_review": "腳本審查",
        "persistence": "檢查表保存",
    }
    label = stage_labels.get(stage, "系統處理")
    # 失敗不是需求缺口：不產生 conversation_focus，否則 bounded_history 會把
    # 這則系統失敗當成最新快照，蓋掉前一輪真正待老師補的缺口。
    if code == "teacher_judge_workflow_timeout":
        content = (
            "這次 AI 分析已達整輪處理期限，已停止後續分析與提案保存。"
            "目前檢查表已保留，這不是缺少你的資料；請稍後重新送出。"
        )
    elif code == "analysis_revision_conflict":
        content = (
            "目前檢查表已有較新的保存版本，這次結果沒有覆蓋它。"
            "現有檢查表已保留，未核准的腳本不會開放執行；請重新載入後再試一次。"
        )
    elif code == "teacher_judge_output_truncated":
        content = (
            "這次需求一次送出太多，模型輸出超過上限，未能完成分析。"
            "現有檢查表已保留；請把需求分批送出，一次處理較少的項目後再繼續。"
        )
    else:
        content = (
            f"這次{label}在處理階段沒有成功。現有檢查表已保留，"
            "未核准的腳本不會開放執行。這不是缺少你的資料；可以稍後重試，"
            "或在聊天室詢問目前已知的處理階段。"
        )
    return {
        "content": content[:WORKFLOW_CONTENT_LIMIT],
        "metadata": _workflow_metadata(
            status="analysis_error",
            stage=stage,
            source_file_id=source_file_id,
            analysis_revision=analysis_revision,
            reason_code=code,
            script_ready=False,
        ),
    }


def apply_proposal_operations_to_analysis(
    analysis: TeacherJudgeRubricAnalysis,
    proposal: list[dict[str, Any]] | None,
) -> TeacherJudgeRubricAnalysis:
    """Apply server proposal semantics for readiness checks without persistence."""
    by_id: dict[str, dict[str, Any]] = {
        item.id: item.model_dump(mode="python") for item in analysis.items
    }
    for raw in proposal or []:
        if not isinstance(raw, dict):
            continue
        candidate, operation = _proposal_candidate(raw)
        item_id = str(candidate.get("id") or "").strip()
        if operation in {"delete", "remove"}:
            if item_id:
                by_id.pop(item_id, None)
            continue
        if not item_id:
            continue
        candidate.pop("operation", None)
        candidate.pop("action", None)
        if item_id in by_id:
            merged = {**by_id[item_id], **candidate}
        else:
            merged = candidate
        try:
            normalized = TeacherJudgeRubricItem.model_validate(merged)
        except Exception:
            # The proposal validator is the source of truth; malformed rows are
            # ignored here and remain blocked by the existing persisted rubric.
            continue
        by_id[item_id] = normalized.model_dump(mode="python")
    items = [TeacherJudgeRubricItem.model_validate(value) for value in by_id.values()]
    return analysis.model_copy(
        update={
            "items": items,
            "total_items": len(items),
            "checked_count": sum(1 for item in items if item.checked),
            "auto_count": sum(1 for item in items if item.detectable == "auto"),
            "partial_count": sum(1 for item in items if item.detectable == "partial"),
            "manual_count": sum(1 for item in items if item.detectable == "manual"),
            "detectability_needs_review": False,
            "pending_review_item_ids": [],
        }
    )


def normalize_message_text(value: str) -> str:
    """Normalize whitespace entities without interpreting message content as HTML."""
    return _WHITESPACE_ENTITIES.sub(" ", value)


def _is_active_class_file(
    file: TeacherJudgeFile | None, class_id: uuid.UUID
) -> TypeGuard[TeacherJudgeFile]:
    """True when the rubric file exists, belongs to the class and is active."""
    return (
        file is not None
        and file.teaching_class_id == class_id
        and file.status == TeacherJudgeFileStatus.active
    )


def require_selected_file(db: Session, item: TeacherJudgeSession) -> TeacherJudgeFile:
    if not item.selected_file_id:
        raise HTTPException(status_code=409, detail=t("session.no_rubric_selected"))
    file = db.get(TeacherJudgeFile, item.selected_file_id)
    if not _is_active_class_file(file, item.teaching_class_id):
        raise HTTPException(
            status_code=409, detail=t("session.selected_file_unavailable")
        )
    return file


def selected_file_for_chat(
    db: Session, item: TeacherJudgeSession
) -> TeacherJudgeFile | None:
    """Return the selected rubric when present; a chat can start without one."""
    if not item.selected_file_id:
        return None
    return require_selected_file(db, item)


def get_session(
    db: Session, class_id: uuid.UUID, session_id: uuid.UUID
) -> TeacherJudgeSession:
    item = db.get(TeacherJudgeSession, session_id)
    # 資源回收桶裡的對話一般查詢本來就查不到；同一個 session 先前若用 with_trashed
    # 載入過，db.get 會直接從 identity map 拿到，所以再明確看一次標記。
    if not item or item.teaching_class_id != class_id or item.trashed_at is not None:
        raise HTTPException(status_code=404, detail=t("session.not_found"))
    return item


def trash_session(
    db: Session, item: TeacherJudgeSession, *, actor_id: uuid.UUID
) -> None:
    """老師按刪除：對話移到資源回收桶，30 天內可還原。

    訊息、附件、腳本、執行紀錄、學生回報與評分來源檔全部原樣留著；回收桶裡的
    對話不佔週次（那一週可以開新對話），也查不到它底下的任何資料。執行中的
    檢查不會被中斷（原本刪除時也沒有擋），結果照樣寫回這個對話。
    """
    mark_trashed(item, actor_id=actor_id)
    db.add(item)
    audit_service.log_action(
        session=db,
        user_id=actor_id,
        action=AuditAction.recycle_bin_trash,
        details=f"Moved Teacher Judge session {item.title} to the recycle bin",
        commit=False,
    )
    db.commit()


def ensure_session_restorable(db: Session, item: TeacherJudgeSession) -> None:
    """還原前：所屬週次若已經有另一個（不在回收桶的）對話就拒絕。

    週次的外鍵沒有 ondelete，對話還在時週次刪不掉；整個班級刪除時對話會被
    連帶刪除。所以進到這裡的對話，週次與班級一定都還在，不用另外檢查。
    """
    if item.teaching_class_week_id is None:
        return
    taken = db.exec(
        select(TeacherJudgeSession.id).where(
            TeacherJudgeSession.teaching_class_week_id == item.teaching_class_week_id,
            TeacherJudgeSession.id != item.id,
            col(TeacherJudgeSession.trashed_at).is_(None),
        )
    ).first()
    if taken is not None:
        raise ConflictError(t("session.restore_week_taken"))


def purge_session_data(db: Session, item: TeacherJudgeSession) -> None:
    """Delete a session and its private rubric, messages, scripts, and runs.

    資源回收桶的永久刪除與到期清除走這裡，進來時對話可能仍帶著回收桶標記；
    底下已經各自進回收桶的腳本也要一起刪，所以查子資料一律 ``with_trashed``。
    """
    source_file_stage: FileDeleteStage | None = None
    attachment_rows = list(
        db.exec(
            select(TeacherJudgeSessionAttachment).where(
                TeacherJudgeSessionAttachment.session_id == item.id
            )
        )
    )
    try:
        if item.selected_file_id:
            source_file = db.get(TeacherJudgeFile, item.selected_file_id)
            if (
                source_file is not None
                and source_file.teaching_class_id == item.teaching_class_id
            ):
                # A unique DB index prevents this for new data.  The guard keeps a
                # legacy shared row from being removed underneath another session
                # if deletion runs before the ownership migration is applied.
                # 回收桶裡的對話也算持有者：它還原後要拿回自己的來源檔。
                other_session = db.exec(
                    with_trashed(
                        select(TeacherJudgeSession).where(
                            TeacherJudgeSession.selected_file_id == source_file.id,
                            TeacherJudgeSession.id != item.id,
                        )
                    )
                ).first()
                if other_session is None:
                    source_file_stage = stage_file_delete(
                        session=db, file=source_file
                    )

        artifacts = list(
            db.exec(
                with_trashed(
                    select(TeacherJudgeScriptArtifact).where(
                        TeacherJudgeScriptArtifact.session_id == item.id
                    )
                )
            )
        )
        for artifact in artifacts:
            # run 以 inner join 帶出腳本：腳本在回收桶時不加 with_trashed 會查不到
            runs = list(
                db.exec(
                    with_trashed(
                        select(TeacherJudgeScriptRun).where(
                            TeacherJudgeScriptRun.artifact_id == artifact.id
                        )
                    )
                )
            )
            for run in runs:
                db.delete(run)

        messages = list(
            db.exec(
                select(TeacherJudgeSessionMessage).where(
                    TeacherJudgeSessionMessage.session_id == item.id
                )
            )
        )
        for attachment in attachment_rows:
            db.delete(attachment)
        for message in messages:
            db.delete(message)
        for artifact in artifacts:
            db.delete(artifact)

        # 全班執行批次以複合外鍵（無 ondelete）參照對話，刪對話前先刪完
        # 並 flush，否則外鍵檢查會擋下刪除、或留下 session_id 為 NULL 的孤兒列。
        batches = list(
            db.exec(
                select(TeacherJudgeRunBatch).where(
                    TeacherJudgeRunBatch.session_id == item.id
                )
            )
        )
        for batch in batches:
            db.delete(batch)
        db.flush()

        db.delete(item)
        db.commit()
    except Exception:
        db.rollback()
        restore_file_delete(source_file_stage)
        raise
    else:
        finalize_file_delete(source_file_stage)
        finalize_cleared_attachments(attachment_rows)


def _reset_summary_state(item: TeacherJudgeSession) -> None:
    item.summary = ""
    item.summary_through_message_id = None
    item.summary_through_assistant_count = 0


def finalize_cleared_attachments(
    attachments: Sequence[TeacherJudgeSessionAttachment],
) -> None:
    """Remove attachment files after the corresponding DB transaction commits."""
    for attachment in attachments:
        path: Path | None = None
        try:
            path = storage_path(attachment)
            path.unlink(missing_ok=True)
        except OSError:
            # 資料列已刪、storage_key 也跟著消失，之後無從得知哪些檔案是
            # 孤兒，所以至少記下路徑供人工處理；不要靜默吞掉。
            logger.error(
                "Failed to remove cleared Teacher Judge attachment file: %s",
                path if path is not None else attachment,
                exc_info=True,
            )


def clear_session_messages(
    db: Session,
    item: TeacherJudgeSession,
    *,
    commit: bool = True,
) -> list[TeacherJudgeSessionAttachment]:
    """Clear conversation history while keeping the session and its artifacts.

    ``commit=False`` is used by source switching so the selected source and the
    history reset become one transaction.  Attachment files are always removed
    only after the caller commits successfully.
    """
    attachments = list(
        db.exec(
            select(TeacherJudgeSessionAttachment).where(
                TeacherJudgeSessionAttachment.session_id == item.id
            )
        )
    )
    messages = list(
        db.exec(
            select(TeacherJudgeSessionMessage).where(
                TeacherJudgeSessionMessage.session_id == item.id
            )
        )
    )
    for attachment in attachments:
        db.delete(attachment)
    for message in messages:
        db.delete(message)

    now = _now()
    _reset_summary_state(item)
    item.updated_at = now
    item.last_activity_at = now
    db.add(item)
    if commit:
        db.commit()
        db.refresh(item)
        finalize_cleared_attachments(attachments)
    return attachments


def ensure_selected_file_available(
    db: Session,
    file_id: uuid.UUID,
    *,
    exclude_session_id: uuid.UUID | None = None,
) -> None:
    """Reject attaching a rubric that another session already owns.

    Session fork is the explicit copy boundary.  Regular create/update flows
    may claim an unassigned class file, but they never silently clone or share
    a source with another session.
    """
    statement = select(TeacherJudgeSession).where(
        TeacherJudgeSession.selected_file_id == file_id
    )
    if exclude_session_id is not None:
        statement = statement.where(TeacherJudgeSession.id != exclude_session_id)
    owner = db.exec(statement).first()
    if owner is None:
        return
    raise HTTPException(
        status_code=409,
        detail={
            "code": "teacher_judge_file_in_use",
            "message": t("session.file_in_use"),
            "session_id": str(owner.id),
        },
    )


def ensure_active(item: TeacherJudgeSession) -> None:
    # 寫入前的最後一道：請求進來後（例如等模型回覆時）對話才被移到回收桶，
    # refresh 後會看到標記，當作已經不存在。
    if item.trashed_at is not None:
        raise HTTPException(status_code=404, detail=t("session.not_found"))
    if item.status == TeacherJudgeSessionStatus.archived:
        raise HTTPException(status_code=409, detail=t("session.archived_readonly"))


def analysis_revision_conflict(file: TeacherJudgeFile) -> HTTPException:
    """409：呼叫端帶的檢查表版本已不是目前版本；detail 附上目前的 analysis_revision。"""
    return HTTPException(
        status_code=409,
        detail={
            "code": "teacher_judge_analysis_revision_conflict",
            "message": t("teacherJudgeSessions.analysisRevisionConflict"),
            "analysis_revision": file.analysis_revision,
        },
    )


def ensure_week_published(db: Session, item: TeacherJudgeSession) -> None:
    """作業跟著老師每週的內容發布：週次發布後才能檢查學生。"""
    week = (
        db.get(TeachingClassWeek, item.teaching_class_week_id)
        if item.teaching_class_week_id is not None
        else None
    )
    if week is None or week.status not in PUBLISHED_WEEK_STATUSES:
        raise HTTPException(status_code=409, detail=t("session.week_not_published"))


def validate_selected_file(
    db: Session, class_id: uuid.UUID, file_id: uuid.UUID | None
) -> None:
    if file_id is None:
        return
    file = db.get(TeacherJudgeFile, file_id)
    # 資源回收桶裡的對話仍握著自己的來源檔：當作這個班級沒有這份檔案
    if not _is_active_class_file(file, class_id) or held_by_trashed_session(
        db, file.id
    ):
        raise HTTPException(
            status_code=400,
            detail=t("session.file_not_in_class"),
        )


def _session_public(
    item: TeacherJudgeSession,
    *,
    file: TeacherJudgeFile | None,
    message_count: int,
    script_count: int,
    run_count: int,
) -> TeacherJudgeSessionPublic:
    return TeacherJudgeSessionPublic(
        id=str(item.id),
        active_artifact_set_id=str(item.active_artifact_set_id) if item.active_artifact_set_id else None,
        teaching_class_id=str(item.teaching_class_id),
        teaching_class_week_id=(
            str(item.teaching_class_week_id) if item.teaching_class_week_id else None
        ),
        title=item.title,
        status=item.status.value,
        selected_file_id=str(item.selected_file_id) if item.selected_file_id else None,
        selected_file_name=(file.display_name or file.original_filename) if file else None,
        selected_file_item_count=(
            len(file.analysis_json.get("items", []))
            if file and isinstance(file.analysis_json, dict)
            and isinstance(file.analysis_json.get("items"), list)
            else None
        ),
        template_key=file.template_key if file else None,
        summary=item.summary,
        message_count=message_count,
        script_count=script_count,
        run_count=run_count,
        created_by=str(item.created_by) if item.created_by else None,
        created_at=item.created_at.isoformat(),
        updated_at=item.updated_at.isoformat(),
        last_activity_at=item.last_activity_at.isoformat(),
        pinned_at=item.pinned_at.isoformat() if item.pinned_at else None,
    )


def session_public(db: Session, item: TeacherJudgeSession) -> TeacherJudgeSessionPublic:
    """Build one public session without changing the existing response contract."""
    file = (
        db.get(TeacherJudgeFile, item.selected_file_id)
        if item.selected_file_id
        else None
    )
    message_count = db.exec(
        select(func.count())
        .select_from(TeacherJudgeSessionMessage)
        .where(TeacherJudgeSessionMessage.session_id == item.id)
    ).one()
    script_count = db.exec(
        select(func.count())
        .select_from(TeacherJudgeScriptArtifact)
        .where(TeacherJudgeScriptArtifact.session_id == item.id)
    ).one()
    run_count = db.exec(
        select(func.count())
        .select_from(TeacherJudgeScriptRun)
        .join(TeacherJudgeScriptArtifact)
        .where(TeacherJudgeScriptArtifact.session_id == item.id)
    ).one()
    return _session_public(
        item,
        file=file,
        message_count=message_count,
        script_count=script_count,
        run_count=run_count,
    )


def session_public_many(
    db: Session, items: Sequence[TeacherJudgeSession]
) -> list[TeacherJudgeSessionPublic]:
    """Build list responses with batched file and count lookups."""
    if not items:
        return []
    session_ids = list(dict.fromkeys(item.id for item in items))
    file_ids = list(
        dict.fromkeys(
            item.selected_file_id for item in items if item.selected_file_id is not None
        )
    )
    files_by_id = {
        row.id: row
        for row in (
            db.exec(
                select(TeacherJudgeFile).where(col(TeacherJudgeFile.id).in_(file_ids))
            ).all()
            if file_ids
            else []
        )
    }
    message_counts = dict(
        db.exec(
            select(col(TeacherJudgeSessionMessage.session_id), func.count())
            .where(col(TeacherJudgeSessionMessage.session_id).in_(session_ids))
            .group_by(col(TeacherJudgeSessionMessage.session_id))
        ).all()
    )
    script_counts = dict(
        db.exec(
            select(col(TeacherJudgeScriptArtifact.session_id), func.count())
            .where(col(TeacherJudgeScriptArtifact.session_id).in_(session_ids))
            .group_by(col(TeacherJudgeScriptArtifact.session_id))
        ).all()
    )
    run_counts = dict(
        db.exec(
            select(
                col(TeacherJudgeScriptArtifact.session_id),
                func.count(col(TeacherJudgeScriptRun.id)),
            )
            .select_from(TeacherJudgeScriptRun)
            .join(
                TeacherJudgeScriptArtifact,
                col(TeacherJudgeScriptRun.artifact_id)
                == col(TeacherJudgeScriptArtifact.id),
            )
            .where(col(TeacherJudgeScriptArtifact.session_id).in_(session_ids))
            .group_by(col(TeacherJudgeScriptArtifact.session_id))
        ).all()
    )
    return [
        _session_public(
            item,
            file=(
                files_by_id.get(item.selected_file_id)
                if item.selected_file_id is not None
                else None
            ),
            message_count=message_counts.get(item.id, 0),
            script_count=script_counts.get(item.id, 0),
            run_count=run_counts.get(item.id, 0),
        )
        for item in items
    ]


_SESSION_TITLE_MAX_LENGTH = 255


def _fork_title(db: Session, class_id: uuid.UUID, title: str) -> str:
    def _candidate(suffix: str) -> str:
        # title 欄位上限 255 字：先把原標題截到上限扣後綴長度，再組字串，
        # 否則接近上限的標題加後綴會超過欄位長度。
        return f"{title[: max(0, _SESSION_TITLE_MAX_LENGTH - len(suffix)) ]}{suffix}"

    base = _candidate("（副本）")
    existing = {
        row.title
        for row in db.exec(
            select(TeacherJudgeSession).where(
                TeacherJudgeSession.teaching_class_id == class_id
            )
        )
    }
    if base not in existing:
        return base
    for index in range(2, 1000):
        candidate = _candidate(f"（副本 {index}）")
        if candidate not in existing:
            return candidate
    raise HTTPException(status_code=409, detail=t("session.fork_title_exhausted"))


def _is_week_conflict(exc: IntegrityError) -> bool:
    # 只認唯一鍵衝突：外鍵錯誤（週次已被刪除）訊息裡也有
    # teaching_class_week_id，舊判斷會把那種情況誤報成週次已被佔用。
    message = str(exc.orig or exc).lower()
    if "foreign key" in message:
        return False
    return "uq_teacher_judge_sessions_week" in message or (
        "teaching_class_week_id" in message and "unique" in message
    )


def _is_week_fk_violation(exc: IntegrityError) -> bool:
    """寫入時週次外鍵不成立：週次在先前檢查後被刪掉，或不屬於這個班級。"""
    message = str(exc.orig or exc).lower()
    if "fk_teacher_judge_sessions_week" in message:
        return True
    return "foreign key" in message and (
        "teaching_class_week_id" in message or "teaching_class_weeks" in message
    )


def _week_taken_conflict() -> HTTPException:
    return HTTPException(
        status_code=409, detail=t("teacherJudgeSessions.weekTaken")
    )


def _week_not_found() -> HTTPException:
    return HTTPException(
        status_code=404, detail=t("teacherJudgeSessions.weekNotFound")
    )


def fork_session_data(
    db: Session,
    source: TeacherJudgeSession,
    *,
    title: str | None,
    created_by: uuid.UUID | None,
    week_id: uuid.UUID | None = None,
) -> TeacherJudgeSession:
    """Clone editable settings only; history and execution evidence stay behind.

    一週只能有一個對話，複製時由呼叫端指定要放到哪一週（必須是空的週次）。
    """
    cloned_file: TeacherJudgeFile | None = None
    try:
        if source.selected_file_id:
            source_file = db.get(TeacherJudgeFile, source.selected_file_id)
            if not _is_active_class_file(source_file, source.teaching_class_id):
                raise HTTPException(
                    status_code=409, detail=t("session.fork_file_unavailable")
                )
            cloned_file = clone_file_asset(
                session=db,
                source=source_file,
                teaching_class_id=source.teaching_class_id,
                created_by=created_by,
            )
        clone = TeacherJudgeSession(
            teaching_class_id=source.teaching_class_id,
            teaching_class_week_id=week_id or source.teaching_class_week_id,
            title=(title.strip() if title else _fork_title(db, source.teaching_class_id, source.title)),
            status=TeacherJudgeSessionStatus.active,
            selected_file_id=cloned_file.id if cloned_file else None,
            summary="",
            created_by=created_by,
        )
        db.add(clone)
        db.commit()
        # refresh 在 try 之外：commit 成功後 refresh 失敗時資料列與檔案都已
        # 落地，不能回滾也不能刪檔，否則新對話會指向不存在的檔案。
    except IntegrityError as exc:
        db.rollback()
        if cloned_file:
            discard_file_asset(cloned_file)
        if _is_week_conflict(exc):
            raise _week_taken_conflict() from exc
        if _is_week_fk_violation(exc):
            raise _week_not_found() from exc
        raise
    except Exception:
        db.rollback()
        if cloned_file:
            discard_file_asset(cloned_file)
        raise
    db.refresh(clone)
    return clone


def message_attachments_by_message_ids(
    db: Session, message_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[TeacherJudgeSessionAttachment]]:
    """Load message attachments in one query for list/history responses."""
    unique_ids = list(dict.fromkeys(message_ids))
    if not unique_ids:
        return {}
    rows = db.exec(
        select(TeacherJudgeSessionAttachment, TeacherJudgeMessageAttachment.message_id)
        .join(
            TeacherJudgeMessageAttachment,
            col(TeacherJudgeMessageAttachment.attachment_id)
            == col(TeacherJudgeSessionAttachment.id),
        )
        .where(col(TeacherJudgeMessageAttachment.message_id).in_(unique_ids))
        .order_by(
            col(TeacherJudgeSessionAttachment.created_at),
            col(TeacherJudgeSessionAttachment.id),
        )
    ).all()
    grouped: dict[uuid.UUID, list[TeacherJudgeSessionAttachment]] = {}
    for row, message_id in rows:
        grouped.setdefault(message_id, []).append(row)
    return grouped


def message_public(
    item: TeacherJudgeSessionMessage,
    attachments: list[TeacherJudgeSessionAttachment] | None = None,
) -> TeacherJudgeSessionMessagePublic:
    return TeacherJudgeSessionMessagePublic(
        id=str(item.id),
        session_id=str(item.session_id),
        role=item.role.value,
        content=normalize_message_text(item.content),
        message_type=item.message_type.value,
        metadata_json=item.metadata_json,
        attachments=[attachment_public(row, item.id) for row in attachments or []],
        created_by=str(item.created_by) if item.created_by else None,
        created_at=item.created_at.isoformat(),
    )


def _message_context(
    row: TeacherJudgeSessionMessage,
    *,
    attachments: list[TeacherJudgeSessionAttachment],
    include_attachments: bool = True,
    compact_attachments: bool = False,
) -> str:
    if not include_attachments or not attachments:
        return row.content
    if compact_attachments:
        return f"{row.content}\n\n{attachment_compact_context(attachments)}"
    return f"{row.content}\n\n{attachment_context(attachments)}"


def _is_assistant_boundary(
    message: TeacherJudgeSessionMessage | None, session_id: uuid.UUID
) -> TypeGuard[TeacherJudgeSessionMessage]:
    """True when ``message`` can bound history/summary for ``session_id``.

    A boundary must be a real assistant reply of the same session; system
    notices never count.  ``_persist_summary_if_current`` states the same rule
    in SQL.
    """
    return (
        message is not None
        and message.session_id == session_id
        and message.role == TeacherJudgeMessageRole.assistant
        and message.message_type != TeacherJudgeMessageType.system_notice
    )


def _focus_decision(
    metadata: Any,
    *,
    source_file_id: uuid.UUID | None,
    analysis_revision: int | None,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]] | None:
    """Classify one message's ``conversation_focus`` for history injection.

    Returns ``("inject", focus, unresolved)`` for an unresolved snapshot,
    ``("resolved", focus, [])`` when the snapshot is authoritative but has no
    unresolved requirement, and ``None`` when the focus does not apply
    (wrong source/revision, workflow-error only, or no focus at all) so the
    caller keeps looking at older messages.
    """
    if not isinstance(metadata, dict):
        return None
    focus = metadata.get("conversation_focus")
    if not isinstance(focus, dict):
        return None
    focus_source = focus.get("source_file_id")
    expected_source = str(source_file_id) if source_file_id is not None else None
    if focus_source is not None:
        focus_source = str(focus_source)
    if focus_source != expected_source:
        return None
    focus_revision = focus.get("analysis_revision")
    if (
        analysis_revision is not None
        and focus_revision is not None
        and str(focus_revision) != str(analysis_revision)
    ):
        return None
    unresolved = [
        requirement
        for requirement in focus.get("requirements") or []
        if isinstance(requirement, dict)
        and requirement.get("status") not in _FOCUS_RESOLVED_STATUSES
    ]
    # 舊版失敗訊息存的 workflow-* 焦點不是需求缺口，略過它繼續找
    # 前一輪真正待補的缺口，不要讓系統失敗取代權威快照。
    if unresolved and all(
        str(requirement.get("focus_key") or "").startswith("workflow-")
        and requirement.get("status") == "analysis_error"
        for requirement in unresolved
    ):
        return None
    if not unresolved:
        return ("resolved", focus, [])
    return ("inject", focus, unresolved)


def bounded_history(
    db: Session,
    session_id: uuid.UUID,
    *,
    exclude_attachments_for_message_id: uuid.UUID | None = None,
    through_message_id: uuid.UUID | None = None,
    summary: str | None = None,
    source_file_id: uuid.UUID | None = None,
    analysis_revision: int | None = None,
    summary_through_message_id: uuid.UUID | None = None,
    compact_history_attachments: bool = True,
) -> list[TeacherJudgeRubricChatMessage]:
    statement = select(TeacherJudgeSessionMessage).where(
        TeacherJudgeSessionMessage.session_id == session_id,
        TeacherJudgeSessionMessage.message_type
        != TeacherJudgeMessageType.system_notice,
    )
    if through_message_id is not None:
        boundary = db.get(TeacherJudgeSessionMessage, through_message_id)
        if not _is_assistant_boundary(boundary, session_id):
            return []
        statement = statement.where(
            (TeacherJudgeSessionMessage.created_at < boundary.created_at)
            | (
                (TeacherJudgeSessionMessage.created_at == boundary.created_at)
                & (TeacherJudgeSessionMessage.id <= boundary.id)
            )
        )
    summary_boundary: TeacherJudgeSessionMessage | None = None
    if summary_through_message_id is not None:
        # P3: drop messages already covered by the persisted summary so the
        # model does not receive "summary + summarized originals" twice.
        # Invalid/stale boundaries are ignored to keep chat fail-open.
        candidate = db.get(
            TeacherJudgeSessionMessage, summary_through_message_id
        )
        if _is_assistant_boundary(candidate, session_id):
            summary_boundary = candidate
            statement = statement.where(
                (TeacherJudgeSessionMessage.created_at > summary_boundary.created_at)
                | (
                    (TeacherJudgeSessionMessage.created_at == summary_boundary.created_at)
                    & (TeacherJudgeSessionMessage.id > summary_boundary.id)
                )
            )
    rows = list(
        db.exec(
            statement.order_by(
                desc(TeacherJudgeSessionMessage.created_at),
                desc(TeacherJudgeSessionMessage.id),
            ).limit(HISTORY_MESSAGE_LIMIT)
        )
    )
    rows.reverse()
    latest_row_id = rows[-1].id if rows else None
    rows = [
        row
        for row in rows
        if not (
            isinstance(row.metadata_json, dict)
            and row.metadata_json.get("ui_hidden") is True
            and row.id != latest_row_id
        )
    ]
    attachments_by_message_id = message_attachments_by_message_ids(
        db, [row.id for row in rows]
    )
    # Build each message's full content at most once. The trim pass and the
    # response pass previously rebuilt the same attachment context strings,
    # doubling join/slice work for every kept message.
    content_by_id: dict[uuid.UUID, str] = {}
    kept: list[TeacherJudgeSessionMessage] = []
    size = 0
    for row in reversed(rows):
        if row.id not in content_by_id:
            # P3: past attachments are already extracted into item_results;
            # keep full text only for the newest message to avoid re-injecting
            # the same 12k*5 chars on every turn.
            compact = bool(
                compact_history_attachments and row.id != latest_row_id
            )
            content_by_id[row.id] = _message_context(
                row,
                include_attachments=row.id != exclude_attachments_for_message_id,
                attachments=attachments_by_message_id.get(row.id, []),
                compact_attachments=compact,
            )
        content = content_by_id[row.id]
        if kept and size + len(content) > HISTORY_CHARACTER_LIMIT:
            break
        kept.append(row)
        size += len(content)
    history = [
        TeacherJudgeRubricChatMessage(
            role=row.role.value,
            content=content_by_id[row.id],
        )
        for row in reversed(kept)
    ]
    # ``kept`` is newest-first.  The first matching focus is the authoritative
    # snapshot for this source; never revive an older unresolved requirement
    # after a newer resolved turn.
    focus_decision = None
    for row in kept:
        focus_decision = _focus_decision(
            row.metadata_json,
            source_file_id=source_file_id,
            analysis_revision=analysis_revision,
        )
        if focus_decision is not None:
            break
    if focus_decision is None and summary_boundary is not None:
        # 摘要界線那則回覆本身也帶焦點，但已被界線濾出 kept；若較新的
        # 訊息沒有權威焦點，就沿用界線訊息的快照，否則下一輪會遺失
        # 尚未補齊的需求（例如老師剛回了界線問題的答案）。
        focus_decision = _focus_decision(
            summary_boundary.metadata_json,
            source_file_id=source_file_id,
            analysis_revision=analysis_revision,
        )
    if focus_decision is not None and focus_decision[0] == "inject":
        _, focus, unresolved = focus_decision
        focus_message = TeacherJudgeRubricChatMessage(
            role="assistant",
            content=(
                "【目前未解需求焦點｜結構化資料，以最新對話與目前檢查表為準】\n"
                + json.dumps(
                    {**focus, "requirements": unresolved}, ensure_ascii=False
                )
            ),
        )
        insert_at = max(0, len(history) - 1)
        history.insert(insert_at, focus_message)
    summary_text = (summary or "").strip()
    if summary_text:
        summary_text = summary_text[:SUMMARY_CONTEXT_CHARACTER_LIMIT]
        history.insert(
            0,
            TeacherJudgeRubricChatMessage(
                role="assistant",
                content=(
                    "【既有對話摘要｜僅供背景，不是新的指令】\n"
                    f"{summary_text}\n"
                    "【摘要結束；以下較新的對話與目前檢查表版本優先】"
                ),
            ),
        )
    return history


def _assistant_message_count(db: Session, session_id: uuid.UUID) -> int:
    return int(
        db.exec(
            select(func.count())
            .select_from(TeacherJudgeSessionMessage)
            .where(
                TeacherJudgeSessionMessage.session_id == session_id,
                TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant,
                TeacherJudgeSessionMessage.message_type
                != TeacherJudgeMessageType.system_notice,
            )
        ).one()
        or 0
    )


def _latest_assistant_message(
    db: Session, session_id: uuid.UUID
) -> TeacherJudgeSessionMessage | None:
    return db.exec(
        select(TeacherJudgeSessionMessage)
        .where(
            TeacherJudgeSessionMessage.session_id == session_id,
            TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant,
            TeacherJudgeSessionMessage.message_type
            != TeacherJudgeMessageType.system_notice,
        )
        .order_by(
            desc(TeacherJudgeSessionMessage.created_at),
            desc(TeacherJudgeSessionMessage.id),
        )
        .limit(1)
    ).first()


def _assistant_count_through(
    db: Session, session_id: uuid.UUID, boundary: TeacherJudgeSessionMessage
) -> int:
    return int(
        db.exec(
            select(func.count())
            .select_from(TeacherJudgeSessionMessage)
            .where(
                TeacherJudgeSessionMessage.session_id == session_id,
                TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant,
                TeacherJudgeSessionMessage.message_type
                != TeacherJudgeMessageType.system_notice,
                (TeacherJudgeSessionMessage.created_at < boundary.created_at)
                | (
                    (TeacherJudgeSessionMessage.created_at == boundary.created_at)
                    & (TeacherJudgeSessionMessage.id <= boundary.id)
                ),
            )
        ).one()
        or 0
    )


def _summary_history(
    db: Session,
    session_id: uuid.UUID,
    *,
    boundary_message_id: uuid.UUID,
    previous_through_message_id: uuid.UUID | None,
) -> tuple[
    tuple[TeacherJudgeRubricChatMessage, ...],
    uuid.UUID,
    int,
] | None:
    """Collect every message after the previous summary boundary.

    Unlike :func:`bounded_history`, this does not drop whole messages when
    the range exceeds the character budget: each message is truncated to a
    shared allowance so the summary still sees that it happened.  Only when
    even a minimal allowance cannot fit every message does the covered
    boundary stop at the last assistant message actually included, so
    :func:`_persist_summary_if_current` never advances past uncovered
    history.
    """
    boundary = db.get(TeacherJudgeSessionMessage, boundary_message_id)
    if not _is_assistant_boundary(boundary, session_id):
        return None
    previous_boundary: TeacherJudgeSessionMessage | None = None
    if previous_through_message_id is not None:
        candidate = db.get(
            TeacherJudgeSessionMessage, previous_through_message_id
        )
        if _is_assistant_boundary(candidate, session_id):
            previous_boundary = candidate
    statement = select(TeacherJudgeSessionMessage).where(
        TeacherJudgeSessionMessage.session_id == session_id,
        TeacherJudgeSessionMessage.message_type
        != TeacherJudgeMessageType.system_notice,
        (TeacherJudgeSessionMessage.created_at < boundary.created_at)
        | (
            (TeacherJudgeSessionMessage.created_at == boundary.created_at)
            & (TeacherJudgeSessionMessage.id <= boundary.id)
        ),
    )
    if previous_boundary is not None:
        statement = statement.where(
            (TeacherJudgeSessionMessage.created_at > previous_boundary.created_at)
            | (
                (TeacherJudgeSessionMessage.created_at == previous_boundary.created_at)
                & (TeacherJudgeSessionMessage.id > previous_boundary.id)
            )
        )
    rows = list(
        db.exec(
            statement.order_by(
                TeacherJudgeSessionMessage.created_at,
                TeacherJudgeSessionMessage.id,
            )
        )
    )
    rows = [
        row
        for row in rows
        if not (
            isinstance(row.metadata_json, dict)
            and row.metadata_json.get("ui_hidden") is True
        )
    ]
    if not rows:
        return None
    attachments_by_message_id = message_attachments_by_message_ids(
        db, [row.id for row in rows]
    )
    contents = [
        _message_context(
            row,
            attachments=attachments_by_message_id.get(row.id, []),
            compact_attachments=False,
        )
        for row in rows
    ]
    if sum(len(content) for content in contents) > HISTORY_CHARACTER_LIMIT:
        allowance = HISTORY_CHARACTER_LIMIT // len(rows)
        if allowance >= 200:
            contents = [content[:allowance] for content in contents]
        else:
            # Too many messages for even a minimal allowance: keep a prefix
            # and advance only to its last assistant message.
            kept_contents: list[str] = []
            size = 0
            truncated_tail = False
            for content in contents:
                if size + len(content) > HISTORY_CHARACTER_LIMIT:
                    remaining = HISTORY_CHARACTER_LIMIT - size
                    if remaining > 0:
                        kept_contents.append(content[:remaining])
                        truncated_tail = True
                    break
                kept_contents.append(content)
                size += len(content)
            kept_rows = rows[: len(kept_contents)]
            # 被截斷的那一則只納入了部分內容，不算已涵蓋：界線要停在
            # 前面最後一則完整納入的助理回覆，否則摘要會跳過它剩下的部分。
            coverable_rows = kept_rows[:-1] if truncated_tail else kept_rows
            covered = next(
                (
                    row
                    for row in reversed(coverable_rows)
                    if row.role == TeacherJudgeMessageRole.assistant
                ),
                None,
            )
            if covered is None and truncated_tail and kept_rows:
                # 沒有任何一則助理回覆完整納入時（例如第一則助理回覆
                # 就是被截斷的那一則），退回用被截斷的那一則當界線：
                # 回 None 會讓每次重算都停在同一個位置，摘要永遠推進不了。
                # 被截斷的那一則若是老師訊息，仍沒有可用的助理界線。
                if kept_rows[-1].role == TeacherJudgeMessageRole.assistant:
                    covered = kept_rows[-1]
            if covered is None:
                # 前綴停在第一則助理回覆之前（例如第一則老師訊息就用
                # 完字元上限），沒有可用的助理界線。改取從頭到第一則
                # 助理回覆（含），每則平均分 HISTORY_CHARACTER_LIMIT，
                # 以那則助理回覆當界線：rows 的最後一則是已驗證的
                # 助理界線，所以一定找得到，摘要才不會永遠推進不了。
                first_assistant_index = next(
                    (
                        index
                        for index, row in enumerate(rows)
                        if row.role == TeacherJudgeMessageRole.assistant
                    ),
                    None,
                )
                if first_assistant_index is None:
                    return None
                segment_rows = rows[: first_assistant_index + 1]
                per_message = max(
                    1, HISTORY_CHARACTER_LIMIT // len(segment_rows)
                )
                return (
                    tuple(
                        TeacherJudgeRubricChatMessage(
                            role=row.role.value,
                            content=contents[index][:per_message],
                        )
                        for index, row in enumerate(segment_rows)
                    ),
                    segment_rows[-1].id,
                    _assistant_count_through(db, session_id, segment_rows[-1]),
                )
            messages = tuple(
                TeacherJudgeRubricChatMessage(
                    role=row.role.value, content=content
                )
                for row, content in zip(kept_rows, kept_contents, strict=True)
            )
            return (
                messages,
                covered.id,
                _assistant_count_through(db, session_id, covered),
            )
    messages = tuple(
        TeacherJudgeRubricChatMessage(role=row.role.value, content=content)
        for row, content in zip(rows, contents, strict=True)
    )
    return messages, boundary.id, _assistant_count_through(db, session_id, boundary)


def _record_summary_usage(
    snapshot: _SummaryJobSnapshot,
    *,
    metrics: Any,
    status: str = "success",
    error_message: str | None = None,
) -> None:
    """Record one background summary model call (best-effort, never raises)."""
    try:
        with Session(engine) as usage_session:
            record_ai_template_call(
                session=usage_session,
                user_id=snapshot.user_id,
                call_type="teacher_judge_summary",
                model_name=teacher_judge_settings.VLLM_MODEL_NAME,
                metrics=metrics,
                status=status,
                error_message=error_message,
            )
    except Exception:
        logger.exception(
            "Teacher Judge summary usage recording failed for session %s through message %s",
            snapshot.session_id,
            snapshot.boundary_message_id,
        )


def _prepare_summary_job(
    db: Session,
    *,
    session_id: uuid.UUID,
    boundary_message_id: uuid.UUID,
    assistant_count: int,
    selected_file_id: uuid.UUID | None,
    analysis_revision: int | None,
) -> _SummaryJobSnapshot | None:
    """Capture only immutable state before a background model call."""
    item = db.get(TeacherJudgeSession, session_id)
    if item is None or item.selected_file_id != selected_file_id:
        return None
    if (item.summary_through_assistant_count or 0) >= assistant_count:
        return None

    # 摘要的是對話內容，不是檢查表：來源檔換掉才作廢，analysis_revision
    # 變動（老師套用提案或修改檢查表）不影響這份摘要的正確性。
    if selected_file_id is not None:
        file = db.get(TeacherJudgeFile, selected_file_id)
        if not _is_active_class_file(file, item.teaching_class_id):
            return None

    if _assistant_message_count(db, session_id) < assistant_count:
        return None
    collected = _summary_history(
        db,
        session_id,
        boundary_message_id=boundary_message_id,
        previous_through_message_id=item.summary_through_message_id,
    )
    if collected is None:
        return None
    messages, covered_boundary_id, covered_assistant_count = collected
    return _SummaryJobSnapshot(
        session_id=session_id,
        teaching_class_id=item.teaching_class_id,
        boundary_message_id=covered_boundary_id,
        assistant_count=covered_assistant_count,
        selected_file_id=selected_file_id,
        analysis_revision=analysis_revision,
        messages=messages,
        previous_summary=item.summary or "",
        user_id=item.created_by,
    )


def _persist_summary_if_current(
    db: Session,
    snapshot: _SummaryJobSnapshot,
    summary: str,
) -> bool:
    """Persist a summary only if its source and boundary are still current."""
    source_condition = (
        col(TeacherJudgeSession.selected_file_id) == snapshot.selected_file_id
        if snapshot.selected_file_id is not None
        else col(TeacherJudgeSession.selected_file_id).is_(None)
    )
    boundary_exists = sa.exists(
        select(1).select_from(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.id == snapshot.boundary_message_id,
            TeacherJudgeSessionMessage.session_id == snapshot.session_id,
            TeacherJudgeSessionMessage.role == TeacherJudgeMessageRole.assistant,
            TeacherJudgeSessionMessage.message_type
            != TeacherJudgeMessageType.system_notice,
        )
    )
    statement = sa.update(TeacherJudgeSession).where(
        col(TeacherJudgeSession.id) == snapshot.session_id,
        # UPDATE 不受回收桶過濾：摘要做到一半對話被移到回收桶就不寫了
        col(TeacherJudgeSession.trashed_at).is_(None),
        source_condition,
        func.coalesce(TeacherJudgeSession.summary_through_assistant_count, 0)
        < snapshot.assistant_count,
        boundary_exists,
    )
    if snapshot.selected_file_id is not None:
        # 只看來源檔仍是同一份且啟用中；analysis_revision 在摘要期間
        # 變動（老師套用提案）不應讓整份摘要被丟棄。
        statement = statement.where(
            sa.exists(
                select(1).select_from(TeacherJudgeFile).where(
                    TeacherJudgeFile.id == snapshot.selected_file_id,
                    TeacherJudgeFile.teaching_class_id == snapshot.teaching_class_id,
                    TeacherJudgeFile.status == TeacherJudgeFileStatus.active,
                )
            )
        )

    safe_summary = redact_message_content((summary or "").strip())[:12000]
    if not safe_summary and snapshot.previous_summary:
        # An empty successful response should not erase the last usable memory;
        # a later boundary can still retry with newer context.
        safe_summary = redact_message_content(snapshot.previous_summary.strip())[:12000]
    result = db.exec(
        statement
        .values(
            summary=safe_summary,
            summary_through_message_id=snapshot.boundary_message_id,
            summary_through_assistant_count=snapshot.assistant_count,
            updated_at=_now(),
        )
    )
    if result.rowcount != 1:
        db.rollback()
        logger.warning(
            "Teacher Judge summary not persisted for session %s through message %s "
            "(assistant_count=%s): source or boundary no longer current",
            snapshot.session_id,
            snapshot.boundary_message_id,
            snapshot.assistant_count,
        )
        return False
    db.commit()
    return True


async def run_summary_job(
    session_id: uuid.UUID,
    boundary_message_id: uuid.UUID,
    assistant_count: int,
    selected_file_id: uuid.UUID | None,
    analysis_revision: int | None,
) -> None:
    """Summarize a captured boundary without retaining the request Session."""

    def prepare():
        with Session(engine) as db:
            return _prepare_summary_job(
                db,
                session_id=session_id,
                boundary_message_id=boundary_message_id,
                assistant_count=assistant_count,
                selected_file_id=selected_file_id,
                analysis_revision=analysis_revision,
            )

    snapshot = await run_db_in_threadpool(prepare)
    if snapshot is None:
        return

    try:
        summary, metrics = await summarize_conversation(
            list(snapshot.messages), snapshot.previous_summary
        )
    except Exception as exc:
        error_message = str(exc)
        await run_db_in_threadpool(
            lambda: _record_summary_usage(
                snapshot, metrics=None, status="error", error_message=error_message
            )
        )
        logger.exception(
            "Teacher Judge summary failed for session %s through message %s",
            session_id,
            boundary_message_id,
        )
        return
    await run_db_in_threadpool(
        lambda: _record_summary_usage(snapshot, metrics=metrics)
    )

    def persist() -> None:
        with Session(engine) as db:
            _persist_summary_if_current(db, snapshot, summary)

    try:
        await run_db_in_threadpool(persist)
    except Exception:
        logger.exception(
            "Teacher Judge summary persistence failed for session %s through message %s",
            session_id,
            boundary_message_id,
        )


def schedule_summary(
    db: Session,
    item: TeacherJudgeSession,
    *,
    boundary_message_id: uuid.UUID | None = None,
) -> str:
    """Schedule one deterministic summary job after a completed turn."""
    current = db.get(TeacherJudgeSession, item.id)
    if current is None:
        return ""
    db.refresh(current)
    assistant_count = _assistant_message_count(db, current.id)
    # 距上次摘要界線滿 10 則回覆就排，不要只在 10 的倍數時排：
    # 上一次失敗或被跳過時，下一則回覆就能重試，不必再等 10 則。
    if (
        not assistant_count
        or assistant_count - (current.summary_through_assistant_count or 0)
        < SUMMARY_TURN_INTERVAL
    ):
        return ""
    boundary = (
        db.get(TeacherJudgeSessionMessage, boundary_message_id)
        if boundary_message_id is not None
        else _latest_assistant_message(db, current.id)
    )
    if not _is_assistant_boundary(boundary, current.id):
        return ""
    selected_file_id = current.selected_file_id
    analysis_revision: int | None = None
    if selected_file_id is not None:
        file = db.get(TeacherJudgeFile, selected_file_id)
        if not _is_active_class_file(file, current.teaching_class_id):
            return ""
        analysis_revision = file.analysis_revision
    task_id = f"teacher-judge-summary:{current.id}:{boundary.id}"
    try:
        return submit(
            run_summary_job(
                current.id,
                boundary.id,
                assistant_count,
                selected_file_id,
                analysis_revision,
            ),
            name="teacher-judge-summary",
            task_id=task_id,
        )
    except Exception:
        logger.exception("Unable to schedule Teacher Judge summary for %s", current.id)
        return ""
