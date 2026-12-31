"""因疑似挖礦被暫停的機器，等管理員判定之前不可以被開起來。

反挖礦只負責存證、暫停與通知，是不是挖礦由管理員判定（``mining_service``）。暫停
之後如果擁有者自己按一下啟動就能恢復執行，這一步就沒有意義：事件還沒結案，之後的
偵測也會因為「已有未結事件」略過這台。所以每個會把機器開起來的入口都要先問這裡：

- 電源：``resource_service.control``（開機、重開、重置；停止與關機不擋）
- 一鍵重置：``reset_service.start_reset`` 與任務本體 ``_run_reset_unlocked``
- 快照回滾：``snapshot_service.rollback_snapshot``（含記憶體狀態的快照回滾後就是
  執行中）
- 備份還原：``backup_service.start_restore`` 與任務本體 ``_run_restore_task_unlocked``
- 申請單的自動開機（含使用者按重試）與接手中斷的建機：``coordinator``
- 定期開機（申請單的週期時段與班級上課時段）：
  ``recurrence_scheduler._boot_one_unlocked``
- 套用規格調整與顯卡調整：``spec_change_service.apply`` 與背景任務的
  ``_check_background_apply``
- 轉成範本：``template_service`` 的 ``_prepare_create``、``_prepare_retry``、
  ``_prepare_update_finish``（更新循環的暫存母機）與兩支轉換任務本體。轉換會把關機的
  母機開起來重設 cloud-init
- 回收桶的永久刪除：``recycle_bin.service`` 的 ``purge_item``／``purge_expired``
  與 ``deletion_service.purge_trashed_machine``。永久刪除會連存證快照與現場
  一起清掉；到期清除沒有操作者，一律延後。

重置、回滾、還原、套用規格與轉成範本不論會不會把機器開起來都整個擋下：它們會改動
磁碟或設定，換掉的是管理員還沒看過的現況。

還沒接上的入口（機器被扣住時不會因此恢復執行，只是回的訊息不是這裡的）：

- ``credentials_service`` 重設 VM 密碼後的重開：PVE 不接受對暫停中的 VM 重開，已經
  停止的不會重開；但密碼設定仍會寫進去
- ``vm_request_service.retry``：照樣接受重試，實際開機時才由 ``coordinator`` 擋下
- 資源頁的開機按鈕不會事先停用，按了才由 ``resource_service.control`` 回 409

不經過平台的開機（在 PVE 介面操作、PVE 主機重開機時依 ``onboot`` 自動開機）擋不到。

規則（``hold_status``）：這台機器有狀態是 ``suspended`` 的事件，或最近一次有結果的事件
是 ``banned``。後者沒有結案後的處置端點，管理員要放行時把這台設成豁免
（``mining_exempt``）。只是 ``detected``（課程機、顯卡機、沒開自動暫停、暫停失敗）
的機器本來就在跑，不擋。管理員照常可以操作；沒有操作者的系統流程（排程）一律不開。

PVE 會重用 VMID，而事件只記 vmid：偵測時間早於機器建立時間的事件屬於前一台機器，
不算在這台頭上。

檢查要放在拿到這台機器的 operation lease 之後：暫停是在同一把租約裡做完並寫進資料庫
的，租約內讀到的狀態才不會是暫停到一半的舊狀態。背景任務入列前先檢查一次（使用者
馬上看到原因），執行時要在租約內再檢查一次。

單向相依：這裡只依賴 repository、models、i18n、權限與例外，不可匯入任何 service
（``services/resource``、``services/network``、``services/scheduling`` 都會匯入這裡）。
入口要經模組屬性呼叫（``mining_guard.ensure_start_allowed``），測試替身才換得到。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlmodel import Session, col, select

from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import ConflictError
from app.models import MiningIncident, MiningIncidentStatus, User
from app.repositories import resource as resource_repo

_DECIDED = (MiningIncidentStatus.banned, MiningIncidentStatus.dismissed)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def hold_status(session: Session, vmid: int) -> MiningIncidentStatus | None:
    """這台為什麼不能開：``suspended``（等管理員審核）、``banned``（已判定挖礦）；
    沒有被扣住是 None。

    只查欄位、不取整個物件：同一個 session 已經載入過的事件不會被重新整理，拿物件
    會讀到舊狀態。
    """
    rows = session.exec(
        select(MiningIncident.status, MiningIncident.detected_at)
        .where(MiningIncident.vmid == vmid)
        .order_by(col(MiningIncident.detected_at).desc())
    ).all()
    if not rows:
        return None
    # 資源回收桶裡的機器也要讀得到：它還是同一台
    resource = resource_repo.get_resource_with_trashed(session=session, vmid=vmid)
    if resource is not None:
        created_at = _as_utc(resource.created_at)
        rows = [row for row in rows if _as_utc(row[1]) >= created_at]
    statuses = [status for status, _detected_at in rows]
    if MiningIncidentStatus.suspended in statuses:
        return MiningIncidentStatus.suspended
    latest_decided = next((s for s in statuses if s in _DECIDED), None)
    if latest_decided is not MiningIncidentStatus.banned:
        return None
    if resource is not None and resource.mining_exempt:
        return None
    return MiningIncidentStatus.banned


def is_held(session: Session, vmid: int) -> bool:
    """這台機器是否因挖礦事件被扣住、不可以被開起來（不看操作者是誰）。"""
    return hold_status(session, vmid) is not None


def ensure_start_allowed(
    session: Session, vmid: int, *, actor_id: uuid.UUID | None
) -> None:
    """機器被扣住時，除了管理員以外都回 409。

    ``actor_id`` 是發起操作的人；背景任務要傳當初按下按鈕的人，不是執行任務的行程。
    None 代表系統自己的流程，一律當成不是管理員。
    """
    status = hold_status(session, vmid)
    if status is None:
        return
    actor = session.get(User, actor_id) if actor_id is not None else None
    if actor is not None and is_admin(actor):
        return
    if status is MiningIncidentStatus.banned:
        raise ConflictError(t("mining.machine_held_banned"))
    raise ConflictError(t("mining.machine_held_pending_review"))


__all__ = ["ensure_start_allowed", "hold_status", "is_held"]
