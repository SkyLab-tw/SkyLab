"""Normalize model-emitted rubric items and check steps into schema objects (package-internal)."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal, cast

from app.ai.teacher_judge.automation_support import (
    missing_step_information,
    non_empty_argv,
    without_teacher_result_gaps,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricCheckStep,
    TeacherJudgeRubricItem,
    sanitize_rubric_missing_information,
)
from app.ai.teacher_judge.template_command_service import (
    DEFAULT_SYSTEM_COMMAND_TIMEOUT_SECONDS,
    CheckStepIssue,
    coerce_timeout_seconds,
    sanitize_check_step_parameters,
    validate_check_steps_with_issues,
)
from app.ai.utils import safe_bool
from app.models.teacher_judge_template_command import TeacherJudgeTemplateCommand

logger = logging.getLogger(__name__)


def _dropped_issue_reasons(issues: list[CheckStepIssue]) -> list[str]:
    """把被剔除步驟的原因轉成可寫進 ``missing_information`` 的文字。"""
    return [f"檢查步驟已略過（{issue.detail}）" for issue in issues]


def _pop_recovered_issue(
    dropped_issues: list[CheckStepIssue], step_index: int
) -> None:
    """步驟改以通用指令復原時，依原始步驟索引拿掉它在第一次驗證裡的那筆剔除原因。"""
    for index, issue in enumerate(dropped_issues):
        if issue.step_index == step_index:
            del dropped_issues[index]
            return


def _log_dropped_issues(dropped_issues: list[CheckStepIssue]) -> None:
    """記錄復原之後最終真的被剔除的步驟，避免復原成功的步驟也被記成已剔除。"""
    for issue in dropped_issues:
        logger.warning(
            "Check step dropped item_id=%s code=%s detail=%s",
            issue.item_id or "(no id)",
            issue.code,
            issue.detail,
        )


def _normalize_check_steps_with_dropped(
    raw_steps: Any,
    template_key: str | None = None,
    template_commands: list[TeacherJudgeTemplateCommand] | None = None,
) -> tuple[list[TeacherJudgeRubricCheckStep], list[str]]:
    """正規化檢查步驟，同時回傳被剔除步驟的原因，避免少步驟時無聲消失。"""
    if not isinstance(raw_steps, list):
        return [], []

    if any(
        isinstance(raw_step, dict) and isinstance(raw_step.get("collector"), dict)
        for raw_step in raw_steps
    ):
        typed_or_legacy: list[TeacherJudgeRubricCheckStep] = []
        dropped: list[str] = []
        for raw_step in raw_steps:
            if not isinstance(raw_step, dict):
                dropped.append("檢查步驟已略過（檢查步驟不是物件）")
                continue
            if isinstance(raw_step.get("collector"), dict):
                try:
                    typed_or_legacy.append(TeacherJudgeRubricCheckStep(**raw_step))
                except ValueError:
                    dropped.append("檢查步驟已略過（檢查步驟格式不正確）")
            else:
                sub_steps, sub_dropped = _normalize_check_steps_with_dropped(
                    [raw_step],
                    template_key=template_key,
                    template_commands=template_commands,
                )
                typed_or_legacy.extend(sub_steps)
                dropped.extend(sub_dropped)
        return typed_or_legacy, dropped

    if template_commands is not None:
        general_command = next(
            (
                command
                for command in template_commands
                if command.command_key == "system.run_command"
            ),
            None,
        )
        canonical_steps: list[Any] = []
        for raw_step in raw_steps:
            if not isinstance(raw_step, dict):
                canonical_steps.append(raw_step)
                continue
            canonical_step = dict(raw_step)
            if (
                general_command is not None
                and str(raw_step.get("command_key") or "").strip()
                == general_command.command_key
            ):
                canonical_step["template_key"] = general_command.template_key
                raw_parameters = raw_step.get("parameters")
                parameters = (
                    dict(raw_parameters) if isinstance(raw_parameters, dict) else {}
                )
                for key in ("argv", "cwd", "timeout_seconds"):
                    if key not in parameters and key in raw_step:
                        parameters[key] = raw_step[key]
                canonical_step["parameters"] = parameters
            canonical_steps.append(canonical_step)

        # 延後記錄：先嘗試復原，復原成功的步驟不該被記成已剔除。
        first_result = validate_check_steps_with_issues(
            template_key or "",
            [{"check_steps": canonical_steps}],
            template_commands,
            log_dropped_steps=False,
        )
        validated_steps = [
            TeacherJudgeRubricCheckStep(**step)
            for step in first_result.items[0].get("check_steps", [])
        ]
        dropped_issues: list[CheckStepIssue] = list(first_result.issues)
        valid_raw_references = {
            (step.template_key, step.command_key) for step in validated_steps
        }
        if general_command is None:
            _log_dropped_issues(dropped_issues)
            return validated_steps, _dropped_issue_reasons(dropped_issues)

        recovered_steps: list[dict[str, Any]] = []
        for step_index, raw_step in enumerate(canonical_steps):
            if not isinstance(raw_step, dict):
                continue
            raw_template_key = str(
                raw_step.get("template_key") or template_key or ""
            ).strip()
            raw_command_key = str(raw_step.get("command_key") or "").strip()
            if (raw_template_key, raw_command_key) in valid_raw_references:
                continue
            raw_parameters = raw_step.get("parameters")
            recovered_parameters: dict[str, Any] = (
                dict(raw_parameters) if isinstance(raw_parameters, dict) else {}
            )
            argv = recovered_parameters.get("argv")
            if not non_empty_argv(argv):
                continue
            for key in ("path", "file_path", "target"):
                recovered_parameters.pop(key, None)
            recovered_parameters = {
                key: value
                for key, value in recovered_parameters.items()
                if key in {"argv", "cwd", "timeout_seconds"}
            }
            recovered_steps.append(
                {
                    "template_key": general_command.template_key,
                    "command_key": general_command.command_key,
                    "parameters": recovered_parameters,
                }
            )
            # 這一步還留下來了，不算被剔除。
            _pop_recovered_issue(dropped_issues, step_index)

        if recovered_steps:
            recovered_result = validate_check_steps_with_issues(
                template_key or "",
                [{"check_steps": recovered_steps}],
                template_commands,
            )
            _log_dropped_issues(dropped_issues)
            dropped_issues.extend(recovered_result.issues)
            validated_steps.extend(
                TeacherJudgeRubricCheckStep(**step)
                for step in recovered_result.items[0].get("check_steps", [])
            )
        else:
            _log_dropped_issues(dropped_issues)
        return validated_steps, _dropped_issue_reasons(dropped_issues)

    normalized: list[TeacherJudgeRubricCheckStep] = []
    dropped: list[str] = []
    for raw_step in raw_steps:
        if not isinstance(raw_step, dict):
            dropped.append("檢查步驟已略過（檢查步驟不是物件）")
            continue

        command_key = str(raw_step.get("command_key") or "").strip()
        step_template_key = str(
            raw_step.get("template_key") or template_key or ""
        ).strip()
        raw_parameters = raw_step.get("parameters")
        parameters = dict(raw_parameters) if isinstance(raw_parameters, dict) else {}
        for key in ("argv", "cwd", "timeout_seconds"):
            if key not in parameters and key in raw_step:
                parameters[key] = raw_step[key]
        parameters = sanitize_check_step_parameters(parameters)

        if not command_key and "argv" in parameters:
            argv = parameters.get("argv")
            if not non_empty_argv(argv):
                dropped.append("檢查步驟已略過（argv 必須是非空字串陣列）")
                continue
            timeout = coerce_timeout_seconds(parameters.get("timeout_seconds"))
            normalized.append(
                TeacherJudgeRubricCheckStep(
                    argv=argv,
                    cwd=(
                        parameters.get("cwd").strip()
                        if isinstance(parameters.get("cwd"), str)
                        and parameters.get("cwd").strip()
                        else None
                    ),
                    timeout_seconds=(timeout or DEFAULT_SYSTEM_COMMAND_TIMEOUT_SECONDS),
                )
            )
            continue

        if not command_key or not step_template_key:
            dropped.append("檢查步驟已略過（缺少 command_key 或 template_key）")
            continue

        command_label = raw_step.get("command_label")

        normalized.append(
            TeacherJudgeRubricCheckStep(
                template_key=step_template_key,
                command_key=command_key,
                command_label=str(command_label) if command_label else None,
                parameters=parameters,
            )
        )

    return normalized, dropped


def _normalize_check_steps(
    raw_steps: Any,
    template_key: str | None = None,
    template_commands: list[TeacherJudgeTemplateCommand] | None = None,
) -> list[TeacherJudgeRubricCheckStep]:
    """正規化檢查步驟，只回傳保留的步驟（剔除原因見 ``_normalize_check_steps_with_dropped``）。"""
    steps, _dropped = _normalize_check_steps_with_dropped(
        raw_steps,
        template_key=template_key,
        template_commands=template_commands,
    )
    return steps


def normalize_rubric_items(
    raw_items: Any,
    template_key: str | None = None,
    template_commands: list[TeacherJudgeTemplateCommand] | None = None,
    strip_auto_fallback: bool = True,
) -> list[TeacherJudgeRubricItem]:
    """Normalize item fields while preserving explicitly recorded information gaps."""
    if not isinstance(raw_items, list):
        return []

    normalized: list[TeacherJudgeRubricItem] = []
    for i, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            continue

        item_id = str(raw.get("id") or f"item-{i + 1}")
        title = str(raw.get("title") or raw.get("name") or "").strip() or "未命名項目"
        checked = safe_bool(raw.get("checked", raw.get("is_checked")), default=False)

        raw_detectable = raw.get("detectable")
        if isinstance(raw_detectable, bool):
            detectable_raw = "auto" if raw_detectable else "manual"
        else:
            detectable_raw = str(raw_detectable or "manual").strip().lower()
        if detectable_raw not in {"auto", "partial", "manual"}:
            detectable_raw = "manual"
        detectable: Literal["auto", "partial", "manual"] = cast(
            "Literal['auto', 'partial', 'manual']", detectable_raw
        )
        judgement_mode_raw = str(raw.get("judgement_mode") or "ai").strip().lower()
        if judgement_mode_raw not in {"ai", "teacher"}:
            judgement_mode_raw = "ai"
        judgement_mode: Literal["ai", "teacher"] = cast(
            "Literal['ai', 'teacher']", judgement_mode_raw
        )

        detection_method = raw.get("detection_method") or raw.get("detection")
        fallback = raw.get("fallback") or raw.get("suggestion")
        raw_missing_information = raw.get("missing_information")
        missing_information = (
            list(
                dict.fromkeys(
                    str(value).strip()
                    for value in raw_missing_information
                    if isinstance(value, str) and value.strip()
                )
            )
            if isinstance(raw_missing_information, list)
            else []
        )
        missing_information = sanitize_rubric_missing_information(missing_information)
        # Teacher-judged items do not need an answer key; drop those gaps
        # before deciding whether an auto item must drop to partial.
        missing_information = without_teacher_result_gaps(
            missing_information, judgement_mode=judgement_mode
        )
        check_steps, dropped_step_reasons = _normalize_check_steps_with_dropped(
            raw.get("check_steps"),
            template_key=template_key,
            template_commands=template_commands,
        )
        system_command_steps = [
            step for step in check_steps if step.command_key == "system.run_command"
        ]
        if system_command_steps:
            for step in system_command_steps:
                missing_information.extend(missing_step_information(step))
        if template_commands is not None and detectable == "auto" and not check_steps:
            detectable = "manual"
            missing_information = []
            detection_method = (
                str(detection_method).strip()
                if detection_method is not None
                else "目前沒有可引用的有效 command_key，缺少自動取得客觀證據的能力"
            )
            fallback = fallback or "目前平台不支援此項目的安全腳本取證。"
        if dropped_step_reasons and detectable != "manual":
            # 還剩有效步驟的項目也不能當成完整：把被剔除的原因留下，
            # 後面的 auto 判斷會因 missing_information 非空而降為 partial。
            missing_information.extend(dropped_step_reasons)
        if detectable == "auto" and (
            detection_method is None or not str(detection_method).strip()
        ):
            detectable = "partial"
            missing_information.append("腳本取證方式")
        if detectable == "auto":
            for step in check_steps:
                missing_information.extend(missing_step_information(step))
            if missing_information:
                detectable = "partial"
        if detectable == "partial":
            if (
                judgement_mode == "teacher"
                and not missing_information
                and check_steps
                and detection_method is not None
                and str(detection_method).strip()
                and not any(missing_step_information(step) for step in check_steps)
            ):
                # A teacher-judged item whose only gaps were answer-key gaps
                # (already filtered above) and whose steps are complete is
                # auto, even if the model directly reported it as partial.
                detectable = "auto"
            elif not missing_information:
                missing_information.append("完整的服務名稱、程式位置、連接埠或取證範圍")
        missing_information = list(dict.fromkeys(missing_information))
        if strip_auto_fallback and detectable == "auto":
            fallback = None

        normalized.append(
            TeacherJudgeRubricItem(
                id=item_id,
                title=title,
                checked=checked,
                detectable=detectable,
                judgement_mode=judgement_mode,
                detection_method=str(detection_method)
                if detection_method is not None
                else None,
                fallback=str(fallback) if fallback is not None else None,
                missing_information=missing_information,
                target_node_key=(str(raw.get("target_node_key") or "").strip() or None),
                peer_node_key=(str(raw.get("peer_node_key") or "").strip() or None),
                check_steps=check_steps,
            )
        )

    return normalized


def normalize_items_for_export(raw_items: Any) -> list[TeacherJudgeRubricItem]:
    """Public helper for robust export parsing."""
    # Export accepts legacy/teacher-authored payloads and must not silently
    # discard an explicitly supplied fallback while normalizing field aliases.
    return normalize_rubric_items(raw_items, strip_auto_fallback=False)


def rubric_context_data(rubric_context: str) -> dict[str, Any]:
    try:
        parsed = json.loads(rubric_context or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def raw_items_by_id(raw_items: Any) -> dict[str, dict[str, Any]]:
    """Index model-emitted raw items by id.

    Missing ids fall back to ``item-<n>`` exactly like
    ``normalize_rubric_items`` so raw rows line up with normalized items.
    """
    if not isinstance(raw_items, list):
        return {}
    return {
        str(raw.get("id") or f"item-{index + 1}"): raw
        for index, raw in enumerate(raw_items)
        if isinstance(raw, dict)
    }


def raw_item_detectable(raw: dict[str, Any] | None) -> str:
    return str((raw or {}).get("detectable") or "").strip().lower()
