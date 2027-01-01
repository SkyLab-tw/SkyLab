"""清掉教學環境舊草稿裡殘留的 ``{student}``／``{class}`` 網址前綴。

對外網址原本用主機名樣板（例如 ``{student}-app``），``cepubpfx01`` 把已存進
``course_environment_publications`` 的樣板改成單純的前綴，但沒有處理還沒發布、
只存在 ``course_environment_versions.draft_data`` 裡的草稿。那些草稿發布時會被
「網址前綴只能用小寫英數與連字號」擋下。

草稿裡同一個值有兩份，兩份都要改：

- ``configuration.publications[].hostname_prefix``：發布時驗證與寫入的內容
- ``editor.publications[].hostnamePrefix``：老師重新打開編輯器時看到的內容

清理規則和 ``cepubpfx01`` 相同：去掉占位符、轉小寫、其他字元換成連字號並合併、
去掉頭尾連字號、最多 40 字，清完是空的就用 ``app``。只改含有占位符的前綴；老師
還沒填完的其他內容原樣保留。資源回收桶裡的環境也一起處理，還原後才能發布。

可以重跑：清過的草稿不再含占位符。downgrade 不做事，樣板無法從前綴還原。

Revision ID: envdraft02
Revises: vmreqpw03
Create Date: 2027-01-01
"""

from __future__ import annotations

import copy
import logging
import re
from typing import Any

import sqlalchemy as sa
from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision = "envdraft02"
down_revision = "vmreqpw03"
branch_labels = None
depends_on = None

_PLACEHOLDER = re.compile(r"\{(?:student|class)\}", re.IGNORECASE)
_PREFIX_MAX_LENGTH = 40
_FALLBACK_PREFIX = "app"
# （草稿的哪一份, 前綴的欄位名稱）
_PREFIX_LOCATIONS = (
    ("configuration", "hostname_prefix"),
    ("editor", "hostnamePrefix"),
)

_versions = sa.table(
    "course_environment_versions",
    sa.column("id", sa.Uuid()),
    sa.column("draft_data", sa.JSON(none_as_null=True)),
)


def _clean_prefix(value: str) -> str:
    prefix = _PLACEHOLDER.sub("", value).lower()
    prefix = re.sub(r"[^a-z0-9]+", "-", prefix).strip("-")
    return prefix[:_PREFIX_MAX_LENGTH].strip("-") or _FALLBACK_PREFIX


def _clean_draft(draft: Any) -> dict[str, Any] | None:
    """回傳清理後的草稿；沒有占位符就回 ``None``。

    草稿是老師編到一半的內容，形狀不保證完整，遇到不是預期型別的就跳過。
    """
    if not isinstance(draft, dict):
        return None
    cleaned = copy.deepcopy(draft)
    changed = False
    for section, field in _PREFIX_LOCATIONS:
        part = cleaned.get(section)
        publications = part.get("publications") if isinstance(part, dict) else None
        if not isinstance(publications, list):
            continue
        for publication in publications:
            value = publication.get(field) if isinstance(publication, dict) else None
            if isinstance(value, str) and _PLACEHOLDER.search(value):
                publication[field] = _clean_prefix(value)
                changed = True
    return cleaned if changed else None


def upgrade() -> None:
    bind = op.get_bind()
    version_ids = (
        bind.execute(
            sa.select(_versions.c.id).where(_versions.c.draft_data.is_not(None))
        )
        .scalars()
        .all()
    )
    cleaned_count = 0
    # 一份草稿可以很大，逐筆讀寫，不一次全部載入
    for version_id in version_ids:
        draft = bind.execute(
            sa.select(_versions.c.draft_data).where(_versions.c.id == version_id)
        ).scalar_one()
        cleaned = _clean_draft(draft)
        if cleaned is None:
            continue
        bind.execute(
            sa.update(_versions)
            .where(_versions.c.id == version_id)
            .values(draft_data=cleaned)
        )
        cleaned_count += 1
    logger.info(
        "envdraft02: cleaned hostname templates in %s of %s environment drafts",
        cleaned_count,
        len(version_ids),
    )


def downgrade() -> None:
    # 單向的資料清理：原本的樣板無法從前綴還原
    pass


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
