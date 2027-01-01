"""顯卡調整的實際動手：對一台已經關機的 VM 拔卡、（需要時）整台搬到目標節點、
掛卡，失敗時盡量復原。

呼叫端（規格調整的套用流程）先把機器關機，套用完再決定要不要開機；這裡只動
``hostpci`` 設定與機器所在的節點。流程：

1. 讀設定，順便確認機器真的在 ``node`` 上（不在時 PVE 拋錯，原樣往上，這時
   什麼都還沒寫）。
2. 這台背後那張申請的節點欄位同步成 ``node``（每次都跑，重試時補上上次沒寫成
   的）。PVE 上有 lock 就不做。
3. 要搬：先算好足跡與目標儲存（會拋錯的準備都在動設定之前做完），關機後
   再跑一次 PVE 預檢，拔掉所有平台管的卡，離線搬移。搬移失敗時把卡掛回來源
   節點；PVE 還鎖著（搬移任務還在跑）就不動設定。
4. 沒搬：拔掉這次不要的卡（多重集合差）。
5. 依申請的順序掛上缺的卡；名額與 vGPU 規格在掛之前再確認一次。
6. 第 4、5 步失敗：沒搬過就還原成原本的卡；搬過就留在目標節點，不搬回去。

每次寫設定或搬移之前都先確認機器還是關機；被開機了就停下來，之後不再動設定。

呼叫端的約定（``apply_gpu_change``）
------------------------------------

- 機器要先關機；這裡不開機也不關機，套用完開不開機由呼叫端決定。
- **``node`` 必須是呼叫當下機器實際所在的節點**（呼叫前用
  ``proxmox_service.find_resource(vmid)["node"]`` 取），不可沿用申請單上記的節點。
- 稽核：機器換節點時這裡寫 ``resource_node_move``；套用結果（``gpu_change``）由
  呼叫端寫。
- 會拋的例外：

  1. ``NotFoundError``：機器在資源回收桶裡。沒有呼叫任何 PVE API。
  2. ``GpuApplyError``：其餘所有已處理的失敗。訊息是給使用者看的在地化文字，
     ``node`` 是機器現在所在的節點，一律以它為準（下次重試要用的 ``node``）。
     各情況：

     - ``pve_locked``：PVE 上什麼都沒動（節點紀錄已同步成 ``node``），機器在
       原本的 ``node``。
     - ``started_during_apply``：機器在套用途中被開機。已經拔掉或掛上的卡維持
       當下的樣子，不還原；``node`` 是當時所在的節點（已搬過就是目標節點）。
     - ``migrate_failed``，後面沒有接說明：機器在來源節點、卡和原本一樣。可能
       是搬移的準備（足跡、目標儲存、結束資料庫交易）或拔卡本身失敗（都還沒
       動設定），或拔卡之後的電源檢查、搬移失敗而卡已掛回。
     - ``migrate_failed`` 接 ``reattach_failed``：被拔掉的卡沒有掛回去。通常
       機器在來源節點；但搬移失敗後讀不到來源節點上的設定時（``reattach_failed``
       裡接的是讀取錯誤），``node`` 是 PVE 叢集清單上查到的節點，可能是目標
       節點。
     - ``migrate_failed`` 接讀取錯誤（沒拔過卡時）：搬移失敗後讀不到來源節點上
       的設定；``node`` 同上，取 PVE 叢集清單上查到的節點，查不到才是來源節點。
     - ``migrate_failed`` 接 ``migrate_still_running``：搬移等到逾時、PVE 還鎖著
       這台（搬移任務還在跑）。卡已拔掉、設定沒再動；``node`` 回報來源節點，
       但任務跑完後機器可能會在目標節點，重試前要用 PVE 叢集清單重新確認。
     - ``moved_but_attach_failed``：已經搬到目標節點（``node`` 是目標），卡沒有
       全部掛上；不搬回去。用 ``node=target_node=目標`` 重試會只掛缺的卡。
     - 沒搬移時拔卡或掛卡失敗（``slot_taken``、``no_free_slot``、PVE 的錯誤）：
       已還原成原本的卡；還原失敗時訊息接 ``reattach_failed``。機器在 ``node``。
     - 其他文字（PVE 錯誤原文）：套用已完成，只是最後讀回顯卡失敗（搬過節點時
       ``node`` 是目標節點）。``node`` 換成 ``GpuApplyError.node``、其餘參數不變
       重試，不會再動設定、直接成功。

     搬移回報失敗、但機器其實在別的節點時，會盡力把 ``vm_requests`` 的節點紀錄
     改成 ``node``；這一步失敗只記 ERROR，所以不保證，下次以正確的 ``node``
     呼叫時會補上。

  3. 其他例外原樣往上（``ProxmoxError``、proxmoxer 的 ``ResourceException``、
     資料庫錯誤）：只會發生在改任何 PVE 設定之前。開頭讀設定失敗（包括機器
     不在 ``node`` 上）時什麼都還沒寫；之後同步節點紀錄（資料庫）失敗時，
     機器在 ``node``、設定沒變。

- 重試是冪等的：已經掛著的卡不重掛、不要的卡才拔。``node`` 換成上一次的
  ``GpuApplyError.node``（``migrate_still_running`` 時先用 PVE 叢集清單重新確認），
  其餘參數（含 ``target_node``）不變。機器已經在目標節點時不會再搬，只掛缺的卡
  並補寫節點紀錄。

回滾之後恢復顯卡（``restore_intended_gpus``）
---------------------------------------------

重置、快照回滾、備份還原會把機器的設定整個換回舊的，``hostpci`` 也一起被換回
去：顯卡調整等於被蓋掉，搬過節點的機器還可能指向別的節點的卡而開不了機。
這三個操作在 PVE 做完之後、開機之前呼叫它，把顯卡恢復成最近一次已套用的顯卡
調整（它的 ``requested``）。共用上面第 4、5 步的拔卡與掛卡（含名額與 vGPU 規格
的確認），只在機器現在的節點上做，不搬移。回傳給使用者看的警告，不拋例外；
各情況見函式說明。

這裡不可匯入 ``spec_change_service``（它會匯入這裡）。匯入這裡的模組會經
``gpu_move_check`` 匯入 ``backup_service``，而 ``backup_service`` 匯入
``reset_service``：那一側要用函式內匯入。
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlmodel import Session

from app.core.config import settings
from app.core.db import end_read_transaction, engine
from app.core.i18n import t
from app.exceptions import BadRequestError
from app.infrastructure.proxmox import operations as proxmox_service
from app.models import AuditAction, SpecChangeGpuSide
from app.repositories import spec_change_request as spec_change_repo
from app.services.proxmox import gpu_assignment_service, gpu_service
from app.services.proxmox.gpu_assignment_service import (
    GpuSpec,
    MachineFootprint,
    VmGpu,
)
from app.services.resource import access, expiry_service, operation_lease_service
from app.services.user import audit_service
from app.services.vm import (
    gpu_change_planner,
    gpu_move_check,
    pending_capacity,
    placement_support,
)

logger = logging.getLogger(__name__)

# 錯誤訊息後面接補充說明的方式（和其他服務的 "；".join 一致）
_SEPARATOR = "；"

GpuKey = tuple[str, str | None]


@dataclass(frozen=True)
class GpuApplyResult:
    """套用完成。

    ``node`` 是機器現在的節點，``gpus`` 是 PVE 上實際掛的卡，``changes`` 是英文
    摘要，``moved_from`` 是搬移前的節點（沒搬是 None）。
    """

    node: str
    gpus: list[VmGpu]
    changes: list[str]
    moved_from: str | None


class GpuApplyError(Exception):
    """套用失敗；訊息是給使用者看的在地化文字，``node`` 是機器現在所在的節點。"""

    def __init__(self, message: str, *, node: str) -> None:
        super().__init__(message)
        self.node = node


class _MachineStarted(Exception):
    """套用途中機器被開機：之後不再動設定。"""


class _Refused(Exception):
    """掛卡前的檢查沒過；訊息是給使用者看的在地化文字。"""


@dataclass
class _Run:
    """一次套用的狀態；``node`` 跟著機器走（搬移成功後改成目標節點）。"""

    session: Session
    vmid: int
    node: str
    user_id: uuid.UUID
    request_id: uuid.UUID | None
    target_storage: str | None = None
    changes: list[str] = field(default_factory=list)
    # 這次寫過 hostpci（拔或掛）：結束時要清顯卡用量的快取
    wrote_hostpci: bool = False
    # 沒搬移時這次拔掉的卡與新掛上的位置，失敗時照著還原
    detached: list[VmGpu] = field(default_factory=list)
    attached_slots: list[int] = field(default_factory=list)
    # 套用前機器實際掛的卡：還原時重讀 PVE 設定，和這份差異比對，不依賴寫入是否回報成功
    original_gpus: list[VmGpu] = field(default_factory=list)
    # 名額計算要排除的申請（預設用 request_id）：恢復已套用申請時，排除這台自己
    # 已核准未套用的那張，否則它被算成別人的預留
    exclude_request_id: uuid.UUID | None = None
    # 還原前 rollback 失敗時換上的新 session，結束時由呼叫端關掉
    replacement_sessions: list[Session] = field(default_factory=list)
    window: tuple[datetime, datetime] | None = None
    free: dict[Any, dict[str, int]] = field(default_factory=dict)


def _open_session() -> Session:
    """獨立的 DB session（測試可替換成自己的 engine）。"""
    return Session(engine)


def apply_gpu_change(
    *,
    node: str,
    vmid: int,
    requested: Sequence[GpuSpec],
    target_node: str | None,
    user_id: uuid.UUID,
    request_id: uuid.UUID | None = None,
    target_storage: str | None = None,
) -> GpuApplyResult:
    """Apply GPUs while holding the per-VM operation lease."""
    with _open_session() as session:
        with operation_lease_service.lease(
            session,
            vmid,
            "gpu_apply",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            return _apply_gpu_change_unlocked(
                node=node,
                vmid=vmid,
                requested=requested,
                target_node=target_node,
                user_id=user_id,
                request_id=request_id,
                target_storage=target_storage,
            )


def _apply_gpu_change_unlocked(
    *,
    node: str,
    vmid: int,
    requested: Sequence[GpuSpec],
    target_node: str | None,
    user_id: uuid.UUID,
    request_id: uuid.UUID | None = None,
    target_storage: str | None = None,
) -> GpuApplyResult:
    """把機器（在 ``node`` 上、已關機）掛的卡換成 ``requested``；``target_node``
    有值而且不是 ``node`` 時先整台搬過去。

    ``node`` 必須是呼叫當下機器實際所在的節點（用 ``find_resource`` 取），不可
    沿用申請單上記的節點。``request_id`` 是這張顯卡調整，它自己的預留不算進
    名額。會拋哪些例外、各自代表機器在什麼狀態，見模組說明的「呼叫端的約定」：
    資源回收桶裡的機器拋 ``NotFoundError``；改任何 PVE 設定之前讀不到設定（含
    機器不在 ``node`` 上）或資料庫出錯時例外原樣往上；其餘失敗拋
    ``GpuApplyError``，``node`` 是機器現在所在的節點，重試時把 ``node`` 換成它、
    其餘參數不變。
    """
    wanted = list(requested)
    with _open_session() as session:
        # 不經資料列拿 vmid 動 PVE：回收桶裡的機器要自己擋
        access.ensure_not_in_recycle_bin(session=session, vmid=vmid)
        run = _Run(
            session=session,
            vmid=vmid,
            node=node,
            user_id=user_id,
            request_id=request_id,
            target_storage=target_storage,
        )
        try:
            return _apply(run, wanted, target_node)
        except _MachineStarted as exc:
            logger.warning(
                "VM %s on %s was started while its GPU change was being applied; "
                "stopped without touching its config again: %s",
                vmid,
                run.node,
                exc,
            )
            raise GpuApplyError(
                t("gpu_change.started_during_apply"), node=run.node
            ) from exc
        finally:
            for replacement in run.replacement_sessions:
                try:
                    replacement.close()
                except Exception:
                    logger.error(
                        "Closing the replacement session for VM %s failed",
                        run.vmid,
                        exc_info=True,
                    )
            if run.wrote_hostpci:
                # 顯卡管理頁與申請表單馬上看到新的用量
                gpu_service.invalidate_caches()


def _apply(
    run: _Run, requested: list[GpuSpec], target_node: str | None
) -> GpuApplyResult:
    # 先讀設定：機器不在 node 上時 PVE 在這裡拋錯，節點紀錄還沒被寫成錯的
    config = proxmox_service.get_config(run.node, run.vmid, "qemu")
    run.original_gpus = gpu_assignment_service.parse_vm_gpus(config)
    _sync_node_records(run, run.node)
    _ensure_unlocked(run, config)
    moved_from: str | None = None
    if target_node and target_node != run.node:
        moved_from = run.node
        _move(run, config, target_node)
    try:
        if moved_from is None:
            _detach_unwanted(run, config, requested)
        else:
            _sync_node_records(run, run.node)
            config = proxmox_service.get_config(run.node, run.vmid, "qemu")
        _attach_missing(run, config, requested)
    except _MachineStarted:
        raise
    except Exception as exc:
        raise _attach_failure(run, exc, moved=moved_from is not None) from exc
    try:
        gpus = gpu_assignment_service.list_vm_gpus(run.node, run.vmid)
    except Exception as exc:
        logger.error(
            "GPU change of VM %s on %s was applied, but reading its GPUs back failed",
            run.vmid,
            run.node,
            exc_info=True,
        )
        raise GpuApplyError(_error_text(exc), node=run.node) from exc
    logger.info(
        "Applied GPU change to VM %s on %s: %s",
        run.vmid,
        run.node,
        "; ".join(run.changes) or "no change",
    )
    return GpuApplyResult(
        node=run.node, gpus=gpus, changes=list(run.changes), moved_from=moved_from
    )


# ---------------------------------------------------------------------------
# 共用的小步驟
# ---------------------------------------------------------------------------


def _key(gpu: GpuSpec | VmGpu) -> GpuKey:
    return gpu.mapping_id, gpu.mdev_profile or None


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, _MachineStarted):
        return t("gpu_change.started_during_apply")
    return str(exc) or type(exc).__name__


def _ensure_unlocked(run: _Run, config: dict[str, Any]) -> None:
    lock = config.get("lock")
    if lock:
        raise GpuApplyError(t("gpu_change.pve_locked", lock=lock), node=run.node)


def _power_state(run: _Run) -> str:
    """PVE 回報的電源狀態（小寫；沒有時是空字串）。"""
    status = proxmox_service.get_status(run.node, run.vmid, "qemu")
    return str(status.get("status") or "").lower()


def _require_stopped(run: _Run) -> None:
    state = _power_state(run)
    if state != "stopped":
        raise _MachineStarted(f"VM {run.vmid} on {run.node} is {state or 'unknown'}")


def _assert_lease(run: _Run) -> None:
    """Fail closed before PVE I/O if the attempt lost its lease or was trashed."""
    operation_lease_service.ensure_current_owner(run.session, run.vmid)
    access.ensure_not_in_recycle_bin(session=run.session, vmid=run.vmid)
    # Do not leave a read transaction (or a pooled connection) open across a
    # Proxmox call.  Dirty caller work is never committed by this helper.
    end_read_transaction(run.session)


def _reset_session_for_restore(run: _Run) -> None:
    """還原前把 session 的交易狀態清乾淨。

    拔卡或掛卡前若資料庫查詢已拋錯（連線中斷、語句錯誤），同一個 session
    的交易處於失敗狀態，之後再查回收桶會拋 PendingRollbackError，卡掛不回去。
    先 rollback；rollback 本身也失敗時記 ERROR，換一個新的 session 繼續還原。
    """
    try:
        run.session.rollback()
    except Exception:
        logger.error(
            "Rolling back the session for VM %s before restoring its GPUs failed; "
            "opening a fresh session",
            run.vmid,
            exc_info=True,
        )
        try:
            run.session.close()
        except Exception:
            logger.error(
                "Closing the broken session for VM %s failed", run.vmid, exc_info=True
            )
        run.session = _open_session()
        run.replacement_sessions.append(run.session)


def _write_config(run: _Run, params: dict[str, str]) -> None:
    """寫 hostpci 設定；寫之前確認 lease 與機器還是關機。"""
    _assert_lease(run)
    _require_stopped(run)
    # The status call is PVE I/O too; recheck immediately before the write.
    _assert_lease(run)
    run.wrote_hostpci = True
    proxmox_service.update_config(run.node, run.vmid, "qemu", **params)


def _detach(run: _Run, config: dict[str, Any], gpus: Sequence[VmGpu]) -> None:
    """一次拔掉這些卡（沒有就不呼叫 PVE）。"""
    if not gpus:
        return
    _write_config(run, {"delete": ",".join(f"hostpci{gpu.slot}" for gpu in gpus)})
    for gpu in gpus:
        config.pop(f"hostpci{gpu.slot}", None)
        run.changes.append(f"Detached {gpu.mapping_id}")


def _reattach(run: _Run, gpus: Sequence[VmGpu]) -> str | None:
    """用原本的值把卡掛回原本的位置；失敗記 ERROR 並回傳錯誤文字。"""
    if not gpus:
        return None
    try:
        _write_config(run, {f"hostpci{gpu.slot}": gpu.raw for gpu in gpus})
    except Exception as exc:
        logger.error(
            "Reattaching GPUs %s to VM %s on %s failed",
            ", ".join(f"hostpci{gpu.slot}={gpu.raw}" for gpu in gpus),
            run.vmid,
            run.node,
            exc_info=True,
        )
        return _error_text(exc)
    return None


def _reattach_missing(run: _Run, original_gpus: Sequence[VmGpu]) -> str | None:
    """重讀 PVE 設定，只把實際缺的卡掛回原本的位置。

    拔卡的寫入已在 PVE 套用、但回應逾時或連線中斷時，呼叫端會收到例外：
    不可依賴「寫入回報成功才記錄」，要以重讀到的 hostpci 為準。讀不到設定時
    回傳狀態不明的錯誤文字，不猜哪些卡還在。
    """
    if not original_gpus:
        return None
    try:
        config = proxmox_service.get_config(run.node, run.vmid, "qemu")
    except Exception as exc:
        logger.error(
            "Reading the config of VM %s on %s after a failed detach failed; "
            "not reattaching its GPUs",
            run.vmid,
            run.node,
            exc_info=True,
        )
        return t("gpu_change.gpu_state_unknown", error=_error_text(exc))
    present = Counter(
        gpu.raw for gpu in gpu_assignment_service.parse_vm_gpus(config)
    )
    missing: list[VmGpu] = []
    for gpu in original_gpus:
        if present[gpu.raw] > 0:
            present[gpu.raw] -= 1
        else:
            missing.append(gpu)
    return _reattach(run, missing)


def _forget_cluster_state() -> None:
    """機器可能換了節點：叢集清單、placement 與顯卡用量的快取都不可信。"""
    proxmox_service.invalidate_cluster_resources_cache()
    placement_support.invalidate_cluster_cache()
    gpu_service.invalidate_caches()


# ---------------------------------------------------------------------------
# 節點紀錄
# ---------------------------------------------------------------------------


def _sync_node_records(run: _Run, node: str) -> None:
    """這台背後那張申請的節點欄位改成 ``node``。

    申請用 ``expiry_service.machine_request`` 找（VMID 會被回收再用，已刪除機器
    的舊申請不會被找到）。``assigned_node``、``actual_node`` 一律改，
    ``desired_node`` 原本有值才改。原本是空的只補值；原本是別的節點才算搬移，
    寫一筆稽核 ``resource_node_move``。
    """
    request = expiry_service.machine_request(run.session, run.vmid)
    if request is None:
        return
    names = ["assigned_node", "actual_node"]
    if request.desired_node:
        names.append("desired_node")
    previous: set[str] = set()
    changed = False
    for name in names:
        old = getattr(request, name)
        if old == node:
            continue
        if old:
            previous.add(str(old))
        setattr(request, name, node)
        changed = True
    if not changed:
        return
    run.session.add(request)
    if previous:
        details = (
            f"VM {run.vmid} moved from {', '.join(sorted(previous))} to {node} "
            f"(VM request {request.id})"
        )
        if run.request_id is not None:
            details += f" for GPU change request {run.request_id}"
        audit_service.log_action(
            session=run.session,
            user_id=run.user_id,
            vmid=run.vmid,
            action=AuditAction.resource_node_move,
            details=details,
            commit=False,
        )
    run.session.commit()


# ---------------------------------------------------------------------------
# 搬移
# ---------------------------------------------------------------------------


def _prepare_move(run: _Run, target_node: str) -> tuple[MachineFootprint, str | None]:
    """搬移要帶的足跡與目標節點放本機磁碟的儲存；還沒動任何設定。"""
    # 選 storage 與再檢查 ledger 必須在同一個 allocation transaction 內；
    # _release_connection 會在進入長時間 PVE 搬移前 commit，釋放這把 xact lock。
    pending_capacity.lock_allocation(run.session)
    try:
        # Approval／review 已負責 backfill；runner 再做一次，避免背景任務使用
        # 舊 snapshot 或舊資料直接重新挑 pool。重新讀取當前 request，確保使用
        # backfill 後的持久化值，而不是 call site 的舊 snapshot。
        gpu_move_check.backfill_gpu_move_storage_requests(run.session)
        if run.request_id is not None:
            request = spec_change_repo.get_spec_change_request_by_id(
                session=run.session, request_id=run.request_id
            )
            if request is None:
                raise BadRequestError(
                    t("gpu_change.move_blocked_storage", node=target_node)
                )
            run.target_storage = request.target_storage

        footprint = gpu_assignment_service.machine_footprint(
            run.node, run.vmid, session=run.session
        )
        storage = None
        if footprint.local_storages:
            if run.target_storage is None:
                # NULL 表示舊資料尚未 backfill；不能在 runner 再 silently 選 best pool。
                raise BadRequestError(
                    t("gpu_change.move_blocked_storage", node=target_node)
                )
            if run.target_storage == "":
                # 共用磁碟的 sentinel 後來變成本機磁碟時，必須重新選 pool；
                # 這不是 NULL 的 fallback，而是 topology 變更的明確轉換。
                storage = gpu_move_check.pick_target_storage(
                    run.session, footprint=footprint, target_node=target_node
                )
            else:
                # 非空的既有預留必須重新驗證，不能 silently 換成 best pool。
                storage = gpu_move_check.pick_target_storage(
                    run.session,
                    footprint=footprint,
                    target_node=target_node,
                    required_storage=run.target_storage,
                )
        gpu_move_check._ensure_target_storage_capacity(
            run.session,
            footprint=footprint,
            target_node=target_node,
            storage=storage,
            exclude_request_id=run.request_id,
        )
        desired_storage = storage if footprint.local_storages else ""
        if run.target_storage != desired_storage:
            # Legacy retry 或 topology 變更都在同一個 allocation transaction
            # 補寫；_release_connection 會一並 commit，之後其他申請單看得到它。
            if run.request_id is not None:
                spec_change_repo.set_spec_change_target_storage(
                    session=run.session,
                    request_id=run.request_id,
                    target_storage=desired_storage,
                    commit=False,
                )
            run.target_storage = desired_storage
    except Exception as exc:
        if not isinstance(exc, BadRequestError):
            logger.error(
                "Preparing to move VM %s from %s to %s failed",
                run.vmid,
                run.node,
                target_node,
                exc_info=True,
            )
        raise GpuApplyError(
            t("gpu_change.migrate_failed", node=target_node, error=_error_text(exc)),
            node=run.node,
        ) from exc
    return footprint, storage


def _release_connection(run: _Run, target_node: str) -> None:
    """結束目前的（唯讀）交易：之後到搬移結束都不碰資料庫，而搬移可能要好幾個
    小時，不讓這個 session 一直佔著連線（PgBouncer transaction pooling）。

    這時還沒動任何設定；失敗就不搬。資料庫的錯誤原文（SQL、主機名稱）只進
    ERROR log，給使用者看的訊息只放例外的類別名稱。
    """
    try:
        run.session.commit()
    except Exception as exc:
        logger.error(
            "Ending the database transaction before moving VM %s from %s to %s failed",
            run.vmid,
            run.node,
            target_node,
            exc_info=True,
        )
        raise GpuApplyError(
            t("gpu_change.migrate_failed", node=target_node, error=type(exc).__name__),
            node=run.node,
        ) from exc


def _failed_before_migrate(
    run: _Run, target_node: str, exc: Exception, original_gpus: Sequence[VmGpu]
) -> GpuApplyError:
    """拔卡或搬移前的電源檢查失敗：把已經拔掉的卡掛回來源節點，機器留在原地。"""
    logger.error(
        "Preparing VM %s on %s for the move to %s failed",
        run.vmid,
        run.node,
        target_node,
        exc_info=exc,
    )
    message = t("gpu_change.migrate_failed", node=target_node, error=_error_text(exc))
    _reset_session_for_restore(run)
    error = _reattach_missing(run, original_gpus)
    if error:
        message += _SEPARATOR + t("gpu_change.reattach_failed", error=error)
    return GpuApplyError(message, node=run.node)


def _precheck_move(
    run: _Run, config: dict[str, Any], footprint: MachineFootprint, target_node: str
) -> None:
    """機器已關機後、拔卡前再跑一次 PVE 預檢。

    先前的預檢都在機器還沒關機時做，舊版 PVE 執行中的 VM 不回報缺少的
    mapping／節點限定的儲存；這裡擋下來時還沒動任何設定，呼叫端會把機器
    開回來，不用先停機、拔卡再失敗。
    """
    try:
        detail = gpu_move_check.move_precheck_detail(
            run.node,
            run.vmid,
            target_node,
            config=config,
            footprint=footprint,
        )
    except Exception as exc:
        logger.error(
            "Re-checking the PVE migrate precheck of VM %s from %s to %s failed",
            run.vmid,
            run.node,
            target_node,
            exc_info=True,
        )
        raise GpuApplyError(
            t("gpu_change.migrate_failed", node=target_node, error=_error_text(exc)),
            node=run.node,
        ) from exc
    if detail is not None:
        raise GpuApplyError(
            t("gpu_change.move_blocked_pve", node=target_node, detail=detail),
            node=run.node,
        )


def _move(run: _Run, config: dict[str, Any], target_node: str) -> None:
    """拔掉所有平台管的卡，把機器離線搬到 ``target_node``；成功後 ``run.node`` 改成目標。"""
    source = run.node
    footprint, storage = _prepare_move(run, target_node)
    _release_connection(run, target_node)
    _assert_lease(run)
    _precheck_move(run, config, footprint, target_node)
    gpus = gpu_assignment_service.parse_vm_gpus(config)
    try:
        _detach(run, config, gpus)
    except _MachineStarted:
        raise
    except Exception as exc:
        # 拔卡回應遺失時 PVE 可能已套用：重讀設定，只掛回實際缺的卡
        raise _failed_before_migrate(run, target_node, exc, gpus) from exc
    try:
        _require_stopped(run)
        _assert_lease(run)
    except _MachineStarted:
        raise
    except Exception as exc:
        raise _failed_before_migrate(run, target_node, exc, gpus) from exc
    try:
        proxmox_service.migrate_vm(
            source,
            run.vmid,
            target_node,
            with_local_disks=bool(footprint.local_storages),
            targetstorage=storage,
            timeout_seconds=settings.GPU_MIGRATE_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.error(
            "Migrating VM %s from %s to %s failed",
            run.vmid,
            source,
            target_node,
            exc_info=True,
        )
        # 逾時不會取消 PVE 端的任務，機器可能已經到了目標節點
        _forget_cluster_state()
        node_now, detail = _recover_failed_move(run, gpus)
        message = t(
            "gpu_change.migrate_failed", node=target_node, error=_error_text(exc)
        )
        if detail:
            message += _SEPARATOR + detail
        if node_now != source:
            _sync_after_failed_move(run, node_now)
        raise GpuApplyError(message, node=node_now) from exc
    # 下一步的名額要看到搬移後的用量
    _forget_cluster_state()
    run.node = target_node
    run.changes.append(f"Moved {source} -> {target_node}")


def _recover_failed_move(run: _Run, gpus: Sequence[VmGpu]) -> tuple[str, str | None]:
    """搬移失敗後把拔掉的卡掛回來源節點；回傳 (機器現在的節點, 要接在訊息後的說明)。

    PVE 還鎖著（搬移任務還在跑）就不動設定。設定讀不到時（機器可能已經不在
    來源節點）不嘗試掛回，節點以 PVE 叢集清單為準。
    """
    try:
        config = proxmox_service.get_config(run.node, run.vmid, "qemu")
    except Exception as exc:
        logger.error(
            "Reading the config of VM %s on %s after the failed migration failed; "
            "not reattaching its GPUs",
            run.vmid,
            run.node,
            exc_info=True,
        )
        read_error = _error_text(exc)
        detail = (
            t("gpu_change.reattach_failed", error=read_error) if gpus else read_error
        )
        return _locate(run), detail
    lock = config.get("lock")
    if lock:
        logger.error(
            "VM %s on %s is still locked (%s) after the failed migration; "
            "leaving its config alone",
            run.vmid,
            run.node,
            lock,
        )
        return run.node, t("gpu_change.migrate_still_running")
    error = _reattach(run, gpus)
    return run.node, (t("gpu_change.reattach_failed", error=error) if error else None)


def _sync_after_failed_move(run: _Run, node: str) -> None:
    """搬移回報失敗、機器卻在 ``node``：節點紀錄跟著改，呼叫端不重試也不會和 PVE
    不一致。這一步失敗只記 ERROR，要拋的仍是原本搬移失敗的錯誤。"""
    try:
        _sync_node_records(run, node)
    except Exception:
        logger.error(
            "Recording that VM %s is now on %s after the failed migration failed",
            run.vmid,
            node,
            exc_info=True,
        )


def _locate(run: _Run) -> str:
    """機器現在所在的節點（PVE 叢集清單）；查不到時記 ERROR、用原本的節點。"""
    try:
        return str(proxmox_service.find_resource(run.vmid)["node"])
    except Exception:
        logger.error(
            "Locating VM %s after the failed migration failed; reporting it on %s",
            run.vmid,
            run.node,
            exc_info=True,
        )
        return run.node


# ---------------------------------------------------------------------------
# 拔、掛、復原
# ---------------------------------------------------------------------------


def _detach_unwanted(
    run: _Run, config: dict[str, Any], requested: Sequence[GpuSpec]
) -> None:
    """拔掉不在 ``requested`` 裡的卡（同 mapping、同規格依多重集合保留）。"""
    keep = Counter(_key(spec) for spec in requested)
    unwanted: list[VmGpu] = []
    for gpu in gpu_assignment_service.parse_vm_gpus(config):
        key = _key(gpu)
        if keep[key] > 0:
            keep[key] -= 1
        else:
            unwanted.append(gpu)
    # 寫入前就記下打算拔的卡：寫入已在 PVE 套用、但回應遺失時，失敗路徑也要
    # 知道哪些卡可能已經不在（_restore 仍會重讀 PVE 設定確認）
    run.detached = unwanted
    _detach(run, config, unwanted)


def _attach_missing(
    run: _Run, config: dict[str, Any], requested: Sequence[GpuSpec]
) -> None:
    """依 ``requested`` 的順序掛上機器還沒掛的卡。"""
    present = Counter(_key(gpu) for gpu in gpu_assignment_service.parse_vm_gpus(config))
    needed = Counter(spec.mapping_id for spec in requested)
    for spec in requested:
        key = _key(spec)
        if present[key] > 0:
            present[key] -= 1
            continue
        _ensure_available(run, spec, needed[spec.mapping_id], requested=requested)
        slot = gpu_assignment_service.first_free_slot(config)
        if slot is None:
            raise _Refused(t("gpu_change.no_free_slot"))
        value = gpu_assignment_service.hostpci_value(
            spec, machine=config.get("machine")
        )
        # 寫入前就記下打算掛的位置：回應遺失但 PVE 已套用時還原要拔掉它
        run.attached_slots.append(slot)
        _write_config(run, {f"hostpci{slot}": value})
        config[f"hostpci{slot}"] = value
        profile = f" ({spec.mdev_profile})" if spec.mdev_profile else ""
        run.changes.append(f"Attached {spec.mapping_id}{profile} at hostpci{slot}")


def _free_slots(
    run: _Run, mapping_id: str, requested: Sequence[GpuSpec] | None = None
) -> dict[str, int]:
    key: Any = mapping_id
    if requested is not None:
        key = (
            mapping_id,
            tuple((spec.mapping_id, spec.mdev_profile or None) for spec in requested),
        )
    if key not in run.free:
        if run.window is None:
            run.window = gpu_change_planner.occupancy_window(run.session, run.vmid)
        run.free[key] = gpu_assignment_service.free_slots_by_node(
            mapping_id,
            session=run.session,
            node=run.node,
            vmid=run.vmid,
            window=run.window,
            exclude_request_id=(
                run.exclude_request_id
                if run.exclude_request_id is not None
                else run.request_id
            ),
            requested=requested,
        )
    return run.free[key]


def _ensure_available(
    run: _Run,
    spec: GpuSpec,
    count: int,
    *,
    requested: Sequence[GpuSpec] | None = None,
) -> None:
    """掛卡前重新檢查整組需求的容量與 vGPU 可建立規格。

    requested 存在時，回傳值是扣掉整組需求後的剩餘量，負數代表容量不足；
    否則沿用舊的單一 mapping 張數檢查。空 profile catalog 不得落回 raw mapping。
    """
    remaining = _free_slots(run, spec.mapping_id, requested).get(run.node, 0)
    if (requested is None and remaining < count) or (
        requested is not None and remaining < 0
    ):
        if run.node in gpu_assignment_service.usage_unreadable_nodes(run.node):
            raise _Refused(t("gpu_change.usage_unreadable", node=run.node))
        raise _Refused(t("gpu_change.slot_taken", mapping_id=spec.mapping_id))

    creatable = gpu_assignment_service.creatable_profiles_on(
        run.node, spec.mapping_id
    )
    if creatable is None:
        if spec.mdev_profile:
            raise _Refused(t("gpu_change.slot_taken", mapping_id=spec.mapping_id))
    elif spec.mdev_profile:
        if spec.mdev_profile not in creatable:
            raise _Refused(t("gpu_change.slot_taken", mapping_id=spec.mapping_id))
    elif not creatable:
        raise _Refused(t("gpu_change.slot_taken", mapping_id=spec.mapping_id))


def _attach_failure(run: _Run, exc: Exception, *, moved: bool) -> GpuApplyError:
    """第 4、5 步失敗：沒搬過就還原成原本的卡；搬過就留在目標節點。"""
    error = _error_text(exc)
    if not isinstance(exc, _Refused):
        logger.error(
            "Changing the GPUs of VM %s on %s failed",
            run.vmid,
            run.node,
            exc_info=exc,
        )
    if moved:
        return GpuApplyError(
            t("gpu_change.moved_but_attach_failed", node=run.node, error=error),
            node=run.node,
        )
    _reset_session_for_restore(run)
    restore_error = _restore(run)
    if restore_error:
        error += _SEPARATOR + t("gpu_change.reattach_failed", error=restore_error)
    return GpuApplyError(error, node=run.node)


def _restore(run: _Run) -> str | None:
    """把設定還原成套用前的樣子；盡力而為，失敗記 ERROR 並回傳錯誤文字。

    先重讀 PVE 設定，再和套用前的卡比對：寫入已在 PVE 套用、但回應遺失或
    連線中斷時，``detached``／``attached_slots`` 沒有記錄的卡也要處理。讀不到
    設定時不猜，說明狀態不明。
    """
    try:
        config = proxmox_service.get_config(run.node, run.vmid, "qemu")
    except Exception as exc:
        logger.error(
            "Reading the config of VM %s on %s while restoring its GPUs failed; "
            "not changing its config",
            run.vmid,
            run.node,
            exc_info=True,
        )
        return t("gpu_change.gpu_state_unknown", error=_error_text(exc))
    present = gpu_assignment_service.parse_vm_gpus(config)
    original = Counter(gpu.raw for gpu in run.original_gpus)
    slots_to_delete: list[int] = []
    for gpu in present:
        if original[gpu.raw] > 0:
            original[gpu.raw] -= 1
        else:
            slots_to_delete.append(gpu.slot)
    present_raw = Counter(gpu.raw for gpu in present)
    missing: list[VmGpu] = []
    for gpu in run.original_gpus:
        if present_raw[gpu.raw] > 0:
            present_raw[gpu.raw] -= 1
        else:
            missing.append(gpu)
    errors: list[str] = []
    if slots_to_delete:
        slots = ",".join(f"hostpci{slot}" for slot in slots_to_delete)
        try:
            _write_config(run, {"delete": slots})
        except _MachineStarted as exc:
            logger.error(
                "VM %s on %s was started; not restoring its GPUs", run.vmid, run.node
            )
            return _error_text(exc)
        except Exception as exc:
            logger.error(
                "Detaching %s from VM %s on %s while restoring failed",
                slots,
                run.vmid,
                run.node,
                exc_info=True,
            )
            errors.append(_error_text(exc))
    error = _reattach(run, missing)
    if error:
        errors.append(error)
    return _SEPARATOR.join(errors) or None


# ---------------------------------------------------------------------------
# 回滾之後恢復顯卡
# ---------------------------------------------------------------------------


def restore_intended_gpus(node: str, vmid: int) -> str | None:
    """Restore GPUs without dropping the snapshot/reset operation's lease.

    不拋例外：取得 lease 或開 session 失敗時也只回警告，呼叫端的重置、
    還原或快照回滾照樣完成。資料庫例外只放類別名稱，原文不給使用者看。
    """
    try:
        with _open_session() as session:
            with operation_lease_service.lease(
                session,
                vmid,
                "gpu_restore",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                return _restore_intended_gpus_unlocked(node, vmid)
    except Exception as exc:
        logger.error(
            "Restoring the GPUs of VM %s on %s could not start",
            vmid,
            node,
            exc_info=True,
        )
        return t("gpu_change.restore_failed", error=type(exc).__name__)


def _restore_intended_gpus_unlocked(node: str, vmid: int) -> str | None:
    """重置、快照回滾、備份還原把設定換回舊的之後，把機器（在 ``node`` 上）掛的
    卡恢復成最近一次已套用的顯卡調整的 ``requested``。

    呼叫端在 PVE 的回滾或還原做完之後、開機之前呼叫，只有 QEMU 要呼叫。回傳給
    使用者看的警告文字，``None`` 是沒事或已恢復；不拋例外，警告不讓呼叫端的
    操作失敗：

    - 這台沒有已套用的顯卡調整：``None``，不打 PVE。
    - 目前掛的和應該掛的相同（不看 slot 與順序）：``None``，不動設定。
    - 機器不是關機的（回滾到含記憶體狀態的快照之後會是執行中）：
      ``gpu_change.restore_skipped_running``，不動設定。恢復途中被開機也是這個
      警告，那時已經拔掉或掛上的卡維持當下的樣子。
    - 其餘失敗（資料庫、PVE、名額不夠、vGPU 規格建不出來、機器在資源回收桶
      裡）：記 ERROR，回 ``gpu_change.restore_failed``。已經拔掉的卡不掛回去
      （它們是被換回來的舊設定，不是這台該有的卡）。

    寫過 ``hostpci`` 就清顯卡用量的快取（和 ``apply_gpu_change`` 一致）。
    """
    run: _Run | None = None
    try:
        with _open_session() as session:
            request = spec_change_repo.get_latest_applied_gpu_request(
                session=session, vmid=vmid
            )
            if request is None:
                return None
            # 不經資料列拿 vmid 動 PVE：回收桶裡的機器要自己擋（拋 NotFoundError，
            # 和其他失敗一樣算成「沒恢復」）
            access.ensure_not_in_recycle_bin(session=session, vmid=vmid)
            wanted = [
                GpuSpec(mapping_id, profile or None)
                for mapping_id, profile in spec_change_repo.gpu_rows(
                    request, SpecChangeGpuSide.requested
                )
            ]
            # 不搬移，user_id 不會用到（只有節點紀錄的稽核用）。這次恢復的是
            # 已套用的申請（本來就不在預留裡），但同一台機器可能另有一張已核准
            # 未套用的顯卡調整，它的預留會被算成別人的、把最後一個名額擋掉；
            # 建立端保證一台機器至多一張未結申請，恢復時排除它，待套用的那張
            # 套用時仍會自己排除自己
            pending = [
                item
                for item in spec_change_repo.get_approved_unapplied_gpu_requests(
                    session=session
                )
                if item.resource_vmid == vmid
            ]
            run = _Run(
                session=session,
                vmid=vmid,
                node=node,
                user_id=request.user_id,
                request_id=request.id,
                exclude_request_id=pending[0].id if pending else None,
            )
            return _restore_intended(run, wanted)
    except _MachineStarted:
        logger.error(
            "VM %s on %s was started while its GPUs were being restored; "
            "stopped without touching its config again (done so far: %s)",
            vmid,
            node,
            _done_so_far(run),
            exc_info=True,
        )
        return t("gpu_change.restore_skipped_running")
    except Exception as exc:
        logger.error(
            "Restoring the GPUs of VM %s on %s after a rollback failed "
            "(done so far: %s)",
            vmid,
            node,
            _done_so_far(run),
            exc_info=True,
        )
        return t("gpu_change.restore_failed", error=_error_text(exc))
    finally:
        if run is not None and run.wrote_hostpci:
            # 顯卡管理頁與申請表單馬上看到新的用量
            gpu_service.invalidate_caches()


def _restore_intended(run: _Run, wanted: list[GpuSpec]) -> str | None:
    config = proxmox_service.get_config(run.node, run.vmid, "qemu")
    current = gpu_assignment_service.parse_vm_gpus(config)
    if gpu_assignment_service.same_gpus(current, wanted):
        return None
    state = _power_state(run)
    if state != "stopped":
        logger.warning(
            "VM %s on %s is %s after the rollback; not restoring its GPUs "
            "(attached %s, last applied GPU change %s wants %s)",
            run.vmid,
            run.node,
            state or "unknown",
            ", ".join(gpu.raw for gpu in current) or "none",
            run.request_id,
            ", ".join(_spec_text(spec) for spec in wanted) or "none",
        )
        return t("gpu_change.restore_skipped_running")
    _detach_unwanted(run, config, wanted)
    _attach_missing(run, config, wanted)
    logger.info(
        "Restored the GPUs of VM %s on %s to GPU change %s after a rollback: %s",
        run.vmid,
        run.node,
        run.request_id,
        "; ".join(run.changes),
    )
    return None


def _spec_text(spec: GpuSpec) -> str:
    if spec.mdev_profile:
        return f"{spec.mapping_id} ({spec.mdev_profile})"
    return spec.mapping_id


def _done_so_far(run: _Run | None) -> str:
    if run is None or not run.changes:
        return "nothing"
    return "; ".join(run.changes)


__all__ = [
    "GpuApplyError",
    "GpuApplyResult",
    "apply_gpu_change",
    "restore_intended_gpus",
]
