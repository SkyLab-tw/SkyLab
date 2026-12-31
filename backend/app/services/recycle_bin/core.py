"""資源回收桶的共用型別與每一類項目要實作的介面。

「類別」（:class:`TrashKind`）對應使用者是從哪個功能按下刪除的；每一類一個
handler，負責三件事：列出自己在回收桶裡的項目、還原、永久刪除。永久刪除一律
走該功能原本的刪除程式（原本怎麼清 PVE、清檔案、寫稽核，現在照舊），回收桶
只決定「什麼時候做」。
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlmodel import Session

from app.models.base import get_datetime_utc

#: 回收桶保留天數；超過就由排程永久刪除。固定值，不開放設定。
RETENTION_DAYS = 30


class TrashKind(str, enum.Enum):
    """回收桶項目的來源（是從哪個功能刪除的）。"""

    resource = "resource"
    template = "template"
    backup = "backup"
    course_environment = "course_environment"
    course_environment_file = "course_environment_file"
    class_week_file = "class_week_file"
    template_attachment = "template_attachment"
    user_group = "user_group"
    user = "user"
    feedback = "feedback"
    judge_session = "judge_session"
    judge_script = "judge_script"


@dataclass(frozen=True)
class TrashEntry:
    """回收桶裡的一筆項目（列表、權限判斷、到期清除共用）。"""

    kind: TrashKind
    item_id: str
    name: str
    trashed_at: datetime
    trashed_by_id: uuid.UUID | None
    #: 補充說明：VMID、所屬班級或機器…；沒有就留空
    detail: str | None = None

    @property
    def expires_at(self) -> datetime:
        return expiry_of(self.trashed_at)


class TrashHandler(Protocol):
    """一類回收桶項目的實作。``item_id`` 一律是字串，由各類自己解讀。"""

    kind: TrashKind

    def list_entries(
        self,
        session: Session,
        *,
        trashed_by: uuid.UUID | None = None,
        trashed_before: datetime | None = None,
    ) -> list[TrashEntry]:
        """這一類在回收桶裡的項目；可只看某人刪的、或只看早於某時間進來的。"""
        ...

    def get_entry(self, session: Session, item_id: str) -> TrashEntry | None:
        """單一項目；不在回收桶裡（或根本不存在）回 None。"""
        ...

    def restore(self, session: Session, item_id: str, *, actor_id: uuid.UUID) -> None:
        """還原。放不回去（名稱被用掉、上層已不存在…）就拋 ConflictError。"""
        ...

    def restore_notice(self, session: Session, item_id: str) -> str | None:
        """還原並提交之後，要另外提醒使用者去處理的事；沒有就回 None。"""
        ...

    def purge(
        self, session: Session, item_id: str, *, actor_id: uuid.UUID | None
    ) -> None:
        """永久刪除。``actor_id`` 為 None 表示保留期滿由系統清除。"""
        ...


def expiry_of(trashed_at: datetime) -> datetime:
    return trashed_at + timedelta(days=RETENTION_DAYS)


def expiry_cutoff(now: datetime | None = None) -> datetime:
    """早於這個時間進回收桶的項目已經過期。"""
    return (now or get_datetime_utc()) - timedelta(days=RETENTION_DAYS)


def mark_trashed(row: Any, *, actor_id: uuid.UUID | None) -> datetime:
    """把一列標進回收桶（不 commit）；回傳寫入的時間。"""
    now = get_datetime_utc()
    row.trashed_at = now
    row.trashed_by_id = actor_id
    return now


def clear_trashed(row: Any) -> None:
    """拿掉回收桶標記（不 commit）：還原，或交給原本的刪除流程之前。"""
    row.trashed_at = None
    row.trashed_by_id = None


def aware(value: datetime) -> datetime:
    """SQLite 讀回來的時間沒有時區；一律當 UTC，才能跟現在時間相減。"""
    from datetime import timezone

    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


__all__ = [
    "RETENTION_DAYS",
    "TrashEntry",
    "TrashHandler",
    "TrashKind",
    "aware",
    "clear_trashed",
    "expiry_cutoff",
    "expiry_of",
    "mark_trashed",
]
