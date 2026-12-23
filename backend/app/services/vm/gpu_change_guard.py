"""顯卡調整套用中的互斥。

套用一張顯卡調整時，平台會把機器關機、拔卡、需要時整台搬到另一個節點（最長
``GPU_MIGRATE_TIMEOUT_SECONDS``）、掛卡、再開機。「套用中」是開始套用之後、還沒
成功也還沒失敗、而且還在鎖定期內（``apply_lock_minutes``：要搬移的跟著搬移上限，
不搬移的 30 分鐘）。這段期間會寫這台機器的 PVE 設定、動電源或入列背景任務的
入口都會和它搶同一台機器，一律擋下（回 409）：

- 電源：``resource_service.control``（開機、停止、關機、重開、重置）
- 直接改規格：``resource_service.direct_update_spec``
- 一鍵重置與補建初始快照：``reset_service.start_reset``、``create_init_snapshot``
  （建機流程的 ``ensure_init_snapshot`` 不經這裡，不擋）
- 備份與還原：``backup_service._enqueue_exclusive``
- 移到資源回收桶／刪除：``deletion_service.request_deletion``
- 快照：``snapshot_service.create_snapshot``、``delete_snapshot``、
  ``rollback_snapshot``
- 登入憑證：``credentials_service.reset_password``（執行中的 VM 還會重開）、
  ``regenerate_ssh_key``、``add_authorized_key``、``remove_authorized_key``
- 開機順序與掛 ISO：``settings_service.update_boot_options``
- 轉移擁有者：``sharing_service.transfer_ownership``。它不寫 PVE，但會把這台
  處理中的規格調整全部作廢（含套用中的顯卡調整）；作廢後這裡就查不到套用中，
  機器還在搬移時互斥會失效
- 定期開機：``recurrence_scheduler._boot_one``（沒有使用者可以回報，改呼叫
  ``is_applying``，套用中就略過、記一筆 info）
- 轉成範本：``template_service._prepare_create``、``_prepare_retry``
- 另一張顯卡調整開始套用：``spec_change_service._prepare_gpu_apply``

各入口在任何 PVE 寫入、重開機、資料庫寫入與入列之前呼叫 ``ensure_not_applying``。
重置、備份／還原、轉成範本與開始套用顯卡調整例外：要在拿到
``reset_service._lock_reset_enqueue`` 這把交易鎖之後才查（它們共用同一把鎖），
所以帶 ``rollback=True``，被擋下時先放鎖。
唯讀的查詢（憑證、開機選項、ISO 清單、快照清單與可用性）不擋。
套用流程自己的關機／開機直接呼叫 ``proxmox_service.control``，不經這些入口，
不會擋到自己。系統自己的刪除（到期、封存回收等）不經 ``request_deletion``，不擋。

單向相依：這裡只依賴 repository、設定、i18n 與例外，不可匯入任何 service
（``services/resource``、``services/network``、``services/scheduling`` 都會匯入這裡）。
入口要經模組屬性呼叫（``gpu_change_guard.is_applying``），測試替身才換得到。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from sqlmodel import Session

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import ConflictError
from app.repositories import spec_change_request as spec_request_repo

if TYPE_CHECKING:
    from app.models import SpecChangeRequest

# 一般規格調整與不搬移的顯卡調整：開始套用後鎖這麼久
APPLY_LOCK_MINUTES = 30
# 搬移逾時之外，再多留給關機、拔卡、掛卡與開機的時間
_EXTRA_MINUTES = 10


def lock_minutes() -> int:
    """要搬移的顯卡調整開始套用後多久內仍算「套用中」。

    搬移上限再加上關機、拔卡、掛卡與開機的時間，至少 ``APPLY_LOCK_MINUTES``。
    超過就當成中斷，不再擋其他操作。
    """
    migrate_minutes = math.ceil(settings.GPU_MIGRATE_TIMEOUT_SECONDS / 60)
    return max(APPLY_LOCK_MINUTES, migrate_minutes + _EXTRA_MINUTES)


def apply_lock_minutes(target_node: str | None) -> int:
    """一張顯卡調整開始套用後鎖多久：這張申請唯一的規則。

    ``target_node`` 是開始套用時寫進申請單的搬移目標（不搬移是空的）：要搬移
    的跟著搬移上限（``lock_minutes()``），不搬移的和一般規格調整一樣
    ``APPLY_LOCK_MINUTES``。
    """
    return lock_minutes() if target_node else APPLY_LOCK_MINUTES


def applying_request(session: Session, vmid: int) -> SpecChangeRequest | None:
    """這台機器正在套用中的顯卡調整（各自依 ``apply_lock_minutes`` 算鎖定期）。"""
    return spec_request_repo.get_applying_gpu_request_by_vmid(
        session=session, vmid=vmid, lock_minutes=apply_lock_minutes
    )


def is_applying(session: Session, vmid: int) -> bool:
    """這台機器是否有顯卡調整正在套用（只看顯卡調整，不看 CPU／記憶體／磁碟）。"""
    return applying_request(session, vmid) is not None


def ensure_not_applying(session: Session, vmid: int, *, rollback: bool = False) -> None:
    """顯卡調整套用中就回 409，請使用者等它完成。

    ``rollback=True`` 給已經在交易鎖裡檢查的呼叫端：拋錯前先 ``session.rollback()``
    放掉交易層級的 advisory lock（沒有套用中時不動呼叫端的交易）。
    """
    if is_applying(session, vmid):
        if rollback:
            session.rollback()
        raise ConflictError(t("gpu_change.applying"))


__all__ = [
    "APPLY_LOCK_MINUTES",
    "applying_request",
    "apply_lock_minutes",
    "ensure_not_applying",
    "is_applying",
    "lock_minutes",
]
