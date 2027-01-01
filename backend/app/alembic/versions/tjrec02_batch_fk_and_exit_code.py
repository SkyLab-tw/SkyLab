"""修正已經升過 tjrec01 的資料庫：複合外鍵的建立順序與遺失的 exit_code 0。

兩個問題只出現在已經跑過舊版 tjrec01 的資料庫，全新安裝跑的是已修正的
tjrec01，不受影響；這支 migration 把已經升過版的資料庫補到相同的狀態。

1. ``teacher_judge_run_batches`` 的複合外鍵
   ``fk_teacher_judge_batches_session_same_class``（NO ACTION）在舊版
   tjrec01 裡排在單欄的 SET NULL 外鍵之前建立。PostgreSQL 依觸發程序名稱
   觸發同一個事件的參照檢查，名稱結尾是觸發程序的 OID，所以建立順序通常
   就是觸發順序：刪對話時複合外鍵先檢查，單欄外鍵還沒把 session_id
   設成 NULL 就先擋下，永久刪除對話會外鍵違規。把複合外鍵刪掉再重建
   （名稱與內容不變），它就排在單欄外鍵之後，和修正後的 tjrec01 相同。

2. ``teacher_judge_run_targets.exit_code`` 的 0 被舊版 tjrec01 的回填寫成
   NULL：它用 ``str(raw_exit_code or "")`` 判斷，整數 0 會被當成沒有值。
   舊執行器把 exit_code 以整數寫進 ``teacher_judge_script_runs``
   的 ``target_results_json``，成功的目標一律是 0，所以成功的舊結果都
   少了結束代碼。原始 JSON 還在，這裡依 tjrec01 回填時相同的來源與覆寫
   規則（快照的 targets／preflight_results 在前，結果文件的 targets 在
   後，後面的同一個目標覆寫前面的），只把 exit_code 仍為 NULL、且對應
   目標的 exit_code 是 0（整數或字串 "0"）的列補回 0。原始 JSON 沒有、
   格式不對或對不到目標時跳過，不猜。

downgrade 不做任何事：複合外鍵的名稱與內容沒有變，降版不需要、也不應
該改回舊的建立順序（那會把刪對話的錯誤帶回來）；補回的 exit_code 0 是
歷史原始資料的真實值，不是這支 migration 造出來的，降版不把資料改回去。
這支 migration 沒有新增任何資料表、欄位或約束，降版沒有東西可拆。

Revision ID: tjrec02
Revises: envdraft01
"""

from __future__ import annotations

import logging
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "tjrec02"
down_revision = "envdraft01"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_BATCHES_TABLE = "teacher_judge_run_batches"
_COMPOSITE_FK = "fk_teacher_judge_batches_session_same_class"
_BATCH_SIZE = 200


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _target_key(result: dict[str, Any]) -> str:
    # 和 tjrec01 回填時相同的目標識別：有學生時用學生與邏輯節點，否則用 VMID
    student_id = result.get("student_id")
    if student_id not in (None, ""):
        return f"student:{student_id}:node:{result.get('node_key') or ''}"
    return f"vmid:{result.get('vmid')}"


def _is_zero_exit_code(value: Any) -> bool:
    # 舊執行器寫整數 0，結果文件裡也可能存字串 "0"；布林值不是結束代碼
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value == 0
    return isinstance(value, str) and value == "0"


def _has_foreign_key(table_name: str, constraint_name: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(
        foreign_key.get("name") == constraint_name
        for foreign_key in inspector.get_foreign_keys(table_name)
    )


def _recreate_composite_fk_after_single_column() -> None:
    """把複合外鍵刪掉再重建，讓它排在單欄 SET NULL 外鍵之後。

    已有複合外鍵時先刪（重建後順序才會改變）；中斷在刪掉之後、重建之前
    再跑一次時，約束不存在就直接建，不出錯。名稱與欄位和 tjrec01 相同。
    """
    if _has_foreign_key(_BATCHES_TABLE, _COMPOSITE_FK):
        op.drop_constraint(_COMPOSITE_FK, _BATCHES_TABLE, type_="foreignkey")
        logger.info(
            "tjrec02: dropped %s on %s so it can be recreated after the "
            "single-column SET NULL foreign key",
            _COMPOSITE_FK,
            _BATCHES_TABLE,
        )
    op.create_foreign_key(
        _COMPOSITE_FK,
        _BATCHES_TABLE,
        "teacher_judge_sessions",
        ["session_id", "teaching_class_id"],
        ["id", "teaching_class_id"],
    )


def _restore_zero_exit_codes() -> int:
    """補回被舊版 tjrec01 回填寫成 NULL 的 exit_code 0，回傳補回的筆數。

    依 run 分批讀（每批 200 筆、keyset 分頁），不一次把整張表讀進記憶體。
    只動 exit_code 仍為 NULL 的目標列；補回後不再是 NULL，重跑不會再動。
    """
    connection = op.get_bind()
    runs = sa.table(
        "teacher_judge_script_runs",
        sa.column("id", sa.Uuid()),
        sa.column("target_snapshot_json", sa.JSON()),
        sa.column("target_results_json", sa.JSON()),
    )
    targets = sa.table(
        "teacher_judge_run_targets",
        sa.column("id", sa.Uuid()),
        sa.column("run_id", sa.Uuid()),
        sa.column("target_key", sa.String()),
        sa.column("exit_code", sa.Integer()),
    )

    restored = 0
    last_id = None
    while True:
        query = (
            sa.select(
                runs.c.id,
                runs.c.target_snapshot_json,
                runs.c.target_results_json,
            )
            .order_by(runs.c.id)
            .limit(_BATCH_SIZE)
        )
        if last_id is not None:
            query = query.where(runs.c.id > last_id)
        run_rows = connection.execute(query).mappings().all()
        if not run_rows:
            break

        for run in run_rows:
            snapshot = _mapping(run["target_snapshot_json"])
            results_document = _mapping(run["target_results_json"])
            sources: list[Any] = []
            for key in ("targets", "preflight_results"):
                value = snapshot.get(key)
                if isinstance(value, list):
                    sources.extend(value)
            value = results_document.get("targets")
            if isinstance(value, list):
                sources.extend(value)
            # 後面的來源覆寫前面同一個目標，和 tjrec01 回填的規則相同
            by_key: dict[str, dict[str, Any]] = {}
            for item in sources:
                if isinstance(item, dict):
                    by_key[_target_key(item)] = item
            if not by_key:
                continue

            pending = (
                connection.execute(
                    sa.select(targets.c.id, targets.c.target_key)
                    .where(targets.c.run_id == run["id"])
                    .where(targets.c.exit_code.is_(None))
                )
                .mappings()
                .all()
            )
            target_ids = [
                row["id"]
                for row in pending
                if _is_zero_exit_code(
                    (by_key.get(row["target_key"]) or {}).get("exit_code")
                )
            ]
            if target_ids:
                connection.execute(
                    sa.update(targets)
                    .where(targets.c.id == sa.bindparam("p_target_id", type_=sa.Uuid()))
                    .values(exit_code=0),
                    [{"p_target_id": target_id} for target_id in target_ids],
                )
                restored += len(target_ids)
        last_id = run_rows[-1]["id"]
    return restored


def upgrade() -> None:
    _recreate_composite_fk_after_single_column()
    restored = _restore_zero_exit_codes()
    logger.info(
        "tjrec02: restored exit_code 0 for %s teacher_judge_run_targets rows",
        restored,
    )


def downgrade() -> None:
    # 沒有東西要拆：複合外鍵的定義不變，降版不改回舊的建立順序；
    # 補回的 exit_code 0 是歷史原始資料，降版也不改回 NULL。
    pass


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
