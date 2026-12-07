"""班級可以上課後，老師能補加學生並立刻替他建一套機器。

Revision ID: latejoin01_class_late_join
Revises: clsslot01_schedule_slots

- ``batch_provision_jobs.late_join_node_id``：補加工作指向它要建的機器節點
  （``teaching_class_machine_nodes``）。有值＝這是替補加學生另開的已核准工作；
  一般工作反過來由節點的 ``batch_job_id`` 指過來，兩者不會同時成立。節點刪掉時
  設回空值。和 ``teaching_class_machine_nodes.batch_job_id`` 互為外鍵，所以先加
  欄位再另外建具名外鍵。補加工作指向的節點必須和工作屬於同一個班級，由複合外鍵
  ``(late_join_node_id, teaching_class_id)`` → 節點的 ``(id, class_id)`` 保證
  （參照節點新增的 ``UNIQUE (id, class_id)``）；單欄外鍵保留，是為了節點刪掉時
  把欄位設回空值。單欄外鍵要先建：PostgreSQL 依名稱順序觸發同一個事件的觸發
  程序，參照觸發程序的名稱結尾是它自己的 OID（十進位數字），所以接連建立的兩條
  約束，名稱順序通常就是建立順序，刪節點時單欄外鍵先把欄位設成空值，複合外鍵
  才不會擋下。這只在兩個 OID 位數相同時成立；實際上碰不到，因為節點只在班級
  準備中時刪除，那時已經沒有補加工作指向它（班級只有在可以上課時才會有補加
  工作，退回準備中時 ``clear_late_join_markers`` 會把標記清掉）。
  不需要檢查既有資料：新欄位全是空值，而 ``id`` 本來就是主鍵。
- ``teaching_class_students.late_join_error``：補加後網路設定（防火牆等拓樸）
  失敗時記下的內部訊息，只給重試判斷與後台排查用，不出現在 API 回應；成功後清空。
- ``governance_config.class_late_join_limit``：班級可以上課後，老師不經審核最多
  能補加幾位學生（算全班補加總人數；管理員不受限；0＝只有管理員能補加）。
  既有的設定列補預設值 5。

降版拿掉這些欄位與約束：late_join_error 與 class_late_join_limit 的值跟著消失，
建機工作與機器都留著。已經有的補加工作會失去標記，留成班級底下一般的建機
工作，但沒有任何機器節點指向它；它建好的機器照常運作（生命週期與排程開機都是
依班級找工作），只是這些學生再也認不出是補加的，所以不能再單獨替他們重試。
"""

import sqlalchemy as sa
from alembic import op

revision = "latejoin01_class_late_join"
down_revision = "clsslot01_schedule_slots"
branch_labels = None
depends_on = None

_JOBS = "batch_provision_jobs"
_NODES = "teaching_class_machine_nodes"
_NODE_COLUMN = "late_join_node_id"
_NODE_INDEX = "ix_batch_provision_jobs_late_join_node_id"
_NODE_FK = "fk_batch_provision_jobs_late_join_node"
_NODE_ID_CLASS_UNIQUE = "uq_teaching_class_machine_nodes_id_class"
_NODE_SAME_CLASS_FK = "fk_batch_provision_jobs_late_join_node_same_class"


def upgrade() -> None:
    op.add_column(_JOBS, sa.Column(_NODE_COLUMN, sa.Uuid(), nullable=True))
    op.create_index(_NODE_INDEX, _JOBS, [_NODE_COLUMN])
    op.create_foreign_key(
        _NODE_FK,
        _JOBS,
        _NODES,
        [_NODE_COLUMN],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_unique_constraint(_NODE_ID_CLASS_UNIQUE, _NODES, ["id", "class_id"])
    op.create_foreign_key(
        _NODE_SAME_CLASS_FK,
        _JOBS,
        _NODES,
        [_NODE_COLUMN, "teaching_class_id"],
        ["id", "class_id"],
    )

    op.add_column(
        "teaching_class_students",
        sa.Column("late_join_error", sa.String(500), nullable=True),
    )

    op.add_column(
        "governance_config",
        sa.Column(
            "class_late_join_limit", sa.Integer(), nullable=False, server_default="5"
        ),
    )


def downgrade() -> None:
    op.drop_column("governance_config", "class_late_join_limit")
    op.drop_column("teaching_class_students", "late_join_error")

    op.drop_constraint(_NODE_SAME_CLASS_FK, _JOBS, type_="foreignkey")
    op.drop_constraint(_NODE_ID_CLASS_UNIQUE, _NODES, type_="unique")
    op.drop_constraint(_NODE_FK, _JOBS, type_="foreignkey")
    op.drop_index(_NODE_INDEX, table_name=_JOBS)
    op.drop_column(_JOBS, _NODE_COLUMN)
