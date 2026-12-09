"""每一類回收桶項目的處理器。

新增一類的步驟：模型繼承 ``app.models.trash.Trashable``（加 migration）、該功能的
刪除改成 ``mark_trashed`` 並留一支真正刪除的函式、在這裡登記一個處理器、
``TrashKind`` 加一個值、前端三個語系補來源名稱。

這個套件會匯入各功能的服務，所以只有回收桶服務可以匯入它；各功能的服務要用
回收桶的東西時只匯入 ``app.services.recycle_bin.core``。
"""

from __future__ import annotations

from app.services.recycle_bin.core import TrashHandler, TrashKind
from app.services.recycle_bin.handlers.accounts import (
    FeedbackHandler,
    UserGroupHandler,
    UserHandler,
)
from app.services.recycle_bin.handlers.machines import BackupHandler, MachineHandler
from app.services.recycle_bin.handlers.teacher_judge import (
    JudgeScriptHandler,
    JudgeSessionHandler,
)
from app.services.recycle_bin.handlers.teaching import (
    ClassWeekFileHandler,
    CourseEnvironmentFileHandler,
    CourseEnvironmentHandler,
)
from app.services.recycle_bin.handlers.templates import (
    TemplateAttachmentHandler,
    TemplateHandler,
)

_ALL: tuple[TrashHandler, ...] = (
    MachineHandler(),
    TemplateHandler(),
    TemplateAttachmentHandler(),
    BackupHandler(),
    CourseEnvironmentHandler(),
    CourseEnvironmentFileHandler(),
    ClassWeekFileHandler(),
    UserGroupHandler(),
    UserHandler(),
    FeedbackHandler(),
    JudgeSessionHandler(),
    JudgeScriptHandler(),
)

#: 來源 → 處理器。每個 ``TrashKind`` 都要有一個（測試會檢查）。
HANDLERS: dict[TrashKind, TrashHandler] = {handler.kind: handler for handler in _ALL}

__all__ = ["HANDLERS"]
