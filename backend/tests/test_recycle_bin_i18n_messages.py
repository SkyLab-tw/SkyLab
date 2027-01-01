"""回歸測試：被擋訊息裡指名的按鈕名稱與回收桶說明要和實際行為一致。

這些訊息都是純語系文字，沒有程式邏輯可以擋住舊文案，所以直接讀三個
語系的目錄，檢查：

- 部分建機失敗與檢查表被占用時，指名的按鈕要和前端
  ClassWorkspacePage.retryFailedBtn／AiJudgePanel.copyToWeekBtn 完全相同，
  不可用畫面上不存在的「重試失敗機器」「重構」「Regenerate」「Fork」。
- 刪除範本、刪除帳號、刪除 PVE 連線與配額超限時，要說明資源回收桶裡的
  機器／環境也算在內、必須永久刪除才解除。
- 刪除擁有班級的老師時，不可再說「先停用帳號或轉移課程」——平台沒有
  轉移班級的功能，停用後也刪不掉。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.i18n import SUPPORTED_LANGUAGES, _catalog

REPO_ROOT = Path(__file__).resolve().parents[2]

# 各語系「資源回收桶」與「永久刪除」的字眼，用來確認訊息有提到回收桶。
RECYCLE_BIN_WORD = {
    "zh-TW": "資源回收桶",
    "en": "Recycle Bin",
    "ja": "ごみ箱",
}
PERMANENT_DELETE_WORD = {
    "zh-TW": "永久刪除",
    "en": "permanently",
    "ja": "完全に削除",
}


def _frontend_teaching(lang: str) -> dict[str, str]:
    path = REPO_ROOT / "frontend" / "src" / "locales" / lang / "teaching.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("lang", sorted(SUPPORTED_LANGUAGES))
def test_partial_machines_message_uses_real_retry_button_name(lang: str) -> None:
    catalog = _catalog(lang)
    button = _frontend_teaching(lang)["ClassWorkspacePage.retryFailedBtn"]
    message = catalog["teachingClasses.partialMachinesUseRetry"]
    assert button in message
    for stale in ("重試失敗機器", "Retry Failed Machines", "失敗したマシンを再試行"):
        assert stale not in message


@pytest.mark.parametrize("lang", sorted(SUPPORTED_LANGUAGES))
def test_file_in_use_messages_use_real_copy_button_name(lang: str) -> None:
    catalog = _catalog(lang)
    button = _frontend_teaching(lang)["AiJudgePanel.copyToWeekBtn"]
    for key in ("teacherJudgeSessions.selectedFileInUse", "session.file_in_use"):
        message = catalog[key]
        assert button in message, (key, message)
        for stale in ("重構", "再構成", "Regenerate", "Fork"):
            assert stale not in message, (key, message)


@pytest.mark.parametrize("lang", sorted(SUPPORTED_LANGUAGES))
def test_template_delete_messages_mention_recycle_bin(lang: str) -> None:
    catalog = _catalog(lang)
    for key in ("template.hasClonedVms", "template.referencedByEnvironments"):
        message = catalog[key]
        assert RECYCLE_BIN_WORD[lang] in message, (key, message)
        assert PERMANENT_DELETE_WORD[lang] in message, (key, message)


@pytest.mark.parametrize("lang", sorted(SUPPORTED_LANGUAGES))
def test_delete_and_quota_messages_mention_recycle_bin(lang: str) -> None:
    catalog = _catalog(lang)
    keys = [
        "user.deleteHasResources",
        "proxmoxConfig.connectionHasResources",
        "quota.violation.cpu",
        "quota.violation.memory",
        "quota.violation.disk",
        "quota.violation.instances",
    ]
    for key in keys:
        message = catalog[key]
        assert RECYCLE_BIN_WORD[lang] in message, (key, message)
        assert PERMANENT_DELETE_WORD[lang] in message, (key, message)


@pytest.mark.parametrize("lang", sorted(SUPPORTED_LANGUAGES))
def test_delete_teacher_with_classes_does_not_promise_transfer(lang: str) -> None:
    message = _catalog(lang)["user.deleteTeacherHasClasses"]
    # 沒有轉移班級的功能，停用也解除不了刪除限制。
    for stale in ("轉移", "reassign", "別の担当者に移"):
        assert stale not in message, message
    # 仍要說明不能刪除，並給出實際可行的替代做法：停用帳號。
    assert any(
        word in message for word in ("無法刪除", "Cannot delete", "削除できません")
    )
    assert any(word in message for word in ("停用", "disable", "無効化"))


def _manual_text(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("rel_path", "forbidden"),
    [
        ("website/manual/account.md", ["reassign the class", "disable the account or"]),
        ("website/zh-TW/manual/account.md", ["轉移班級", "停用帳號或"]),
        (
            "website/manual/admin-users.md",
            ["hand the class over", "disable the account or"],
        ),
        ("website/zh-TW/manual/admin-users.md", ["把班級交接出去", "先停用帳號或"]),
    ],
)
def test_manuals_do_not_promise_class_transfer(
    rel_path: str, forbidden: list[str]
) -> None:
    text = _manual_text(rel_path)
    for stale in forbidden:
        assert stale not in text, (rel_path, stale)


@pytest.mark.parametrize(
    ("rel_path", "required"),
    [
        (
            "website/manual/account.md",
            [
                "class records",
                "cannot be deleted",
                "no longer used",
                "disable the account",
            ],
        ),
        (
            "website/zh-TW/manual/account.md",
            ["擁有班級紀錄", "無法刪除", "不再使用", "停用帳號"],
        ),
        (
            "website/manual/admin-users.md",
            [
                "permanently delete them from the Recycle Bin",
                "archived classes",
                "cannot be deleted",
                "disable the account instead",
            ],
        ),
        (
            "website/zh-TW/manual/admin-users.md",
            ["永久刪除", "已封存的班級", "不能刪除", "改為停用帳號"],
        ),
    ],
)
def test_manuals_explain_disable_as_alternative_not_prerequisite(
    rel_path: str, required: list[str]
) -> None:
    text = _manual_text(rel_path)
    for phrase in required:
        assert phrase in text, (rel_path, phrase)
