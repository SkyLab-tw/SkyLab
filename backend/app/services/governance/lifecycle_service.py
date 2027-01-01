"""TTL 漸進回收與閒置偵測的 I/O 協調層。

決策由 ``lifecycle_policy`` 純函式產生；本模組負責 PVE 查詢、DB 更新、
排程既有 auto-stop 管線、進刪除佇列與 Email 通知。
Email 寄送失敗不得使排程 task 崩潰；失敗時記 ERROR 並帶例外資訊，
呼叫端不把該次通知寫成已寄出，下一輪再試（寄信功能未啟用或沒有
收件人時沒有可重試的對象，視為不必再寄）。
"""

from __future__ import annotations

import logging
import smtplib
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlmodel import Session, col, select

from app.core.db import engine
from app.core.i18n import t
from app.exceptions import NotFoundError
from app.infrastructure.proxmox.rrd import timeframe_for_window
from app.models import (
    DeletionRequest,
    DeletionRequestStatus,
    Resource,
)
from app.repositories import governance as governance_repo
from app.repositories import resource as resource_repo
from app.services.governance.lifecycle_policy import (
    IdleAction,
    TtlAction,
    average_cpu_percent,
    decide_idle_action,
    decide_ttl_action,
    held_until,
    idle_stop_email_due,
    ttl_stop_email_due,
)
from app.services.proxmox import proxmox_service
from app.utils import send_email

logger = logging.getLogger(__name__)

# 每台資源最短重掃間隔 — 限制 RRD 呼叫頻率（閒置狀態變化以小時計）。
IDLE_RESCAN_MINUTES = 30

# 寄信失敗後的退避（行程記憶體即可，重啟後重來）：SMTP 故障時不能每輪
# （60 秒）就對同一台重寄一次，否則逾時會拖慢整個排程迴圈。第一次失敗
# 後等 15 分鐘，之後逐次加倍，上限 6 小時；寄出成功就清掉。
_EMAIL_BACKOFF_INITIAL = timedelta(minutes=15)
_EMAIL_BACKOFF_MAX = timedelta(hours=6)
_email_backoff_until: dict[int, datetime] = {}
_email_backoff_attempts: dict[int, int] = {}
# 本輪 process_ttl_lifecycle 或 process_idle_detection 是否已遇到連線類
# 寄信錯誤；遇到後這一輪剩下的機器先不寄信，避免逐台等逾時。
_email_connection_error_seen = False


def _is_connection_email_error(exc: Exception) -> bool:
    """寄信例外是否代表連線本身壞了，值得讓這一輪剩下的機器都不寄。

    ``smtplib.SMTPException`` 是 ``OSError`` 的子類別，所以不能只用
    ``isinstance(exc, OSError)``：像 ``SMTPDataError`` 這類只跟單一封信
    有關的錯誤不該停掉整輪，其餘的 SMTP 例外同理。連線類的只有
    ``SMTPServerDisconnected`` 與 ``SMTPConnectError``，以及非 SMTP 的
    ``OSError``（例如連線被拒）。
    """
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError)):
        return True
    if isinstance(exc, smtplib.SMTPException):
        return False
    return isinstance(exc, OSError)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _owner_email(resource: Resource) -> str | None:
    user = resource.user
    if user is None or not user.email:
        return None
    return str(user.email)


def _record_email_backoff(vmid: int, now: datetime) -> None:
    attempt = _email_backoff_attempts.get(vmid, 0) + 1
    _email_backoff_attempts[vmid] = attempt
    delay = min(
        _EMAIL_BACKOFF_INITIAL * (2 ** (attempt - 1)), _EMAIL_BACKOFF_MAX
    )
    _email_backoff_until[vmid] = now + delay


def _clear_email_backoff(vmid: int) -> None:
    _email_backoff_until.pop(vmid, None)
    _email_backoff_attempts.pop(vmid, None)


def _send_owner_email(
    resource: Resource,
    subject: str,
    html: str,
    now: datetime | None = None,
    *,
    suppress: bool = False,
) -> bool:
    """寄通知信；回傳是否已寄出（或沒有可寄的對象，不必重試）。

    寄信功能未啟用時 ``send_email`` 會以 ``AssertionError`` 拒絕，這不是
    暫時故障：視為不必再寄，呼叫端照常記為已通知，避免每輪重試。
    收件人被伺服器永久拒收（5xx）也沒有重試的意義，比照沒有收件人處理：
    記 ERROR 並回傳 ``True``。
    其他例外是真故障：記 ERROR 並帶例外內容，回傳 ``False``，呼叫端
    不寫通知時間戳；並依退避時間暫時不再重寄（見 ``_record_email_backoff``）。
    連線類錯誤另外記下，本輪剩下的機器先不寄信。
    ``suppress`` 為 True 時（本輪已遇連線錯誤）直接不寄，回傳 ``False``。
    """
    global _email_connection_error_seen
    if suppress:
        return False
    if now is None:
        now = _utc_now()
    email = _owner_email(resource)
    if email is None:
        return True
    next_attempt = _email_backoff_until.get(resource.vmid)
    if next_attempt is not None and now < next_attempt:
        return False
    try:
        send_email(email_to=email, subject=subject, html_content=html)
    except AssertionError:
        logger.warning(
            "Lifecycle email not enabled; skipping notification for vmid=%s to %s",
            resource.vmid,
            email,
        )
        return True
    except smtplib.SMTPRecipientsRefused as exc:
        codes = [code for code, _msg in exc.recipients.values()] if exc.recipients else []
        if codes and all(isinstance(code, int) and 500 <= code < 600 for code in codes):
            logger.error(
                "Lifecycle email permanently refused for vmid=%s to %s",
                resource.vmid,
                email,
                exc_info=True,
            )
            _clear_email_backoff(resource.vmid)
            return True
        logger.error(
            "Failed to send lifecycle email for vmid=%s to %s",
            resource.vmid,
            email,
            exc_info=True,
        )
        _record_email_backoff(resource.vmid, now)
        return False
    except Exception as exc:
        if _is_connection_email_error(exc):
            _email_connection_error_seen = True
        logger.error(
            "Failed to send lifecycle email for vmid=%s to %s",
            resource.vmid,
            email,
            exc_info=True,
        )
        _record_email_backoff(resource.vmid, now)
        return False
    _clear_email_backoff(resource.vmid)
    return True


# ── TTL 漸進回收 ──────────────────────────────────────────────────────────


def _apply_ttl_warn(
    session: Session, resource: Resource, now: datetime, *, suppress: bool = False
) -> None:
    if _send_owner_email(
        resource,
        f"[SkyLab] 您的資源 VMID {resource.vmid} 即將到期",
        (
            f"<p>您的資源（VMID {resource.vmid}）將於 "
            f"<b>{resource.expiry_date}</b> 到期。</p>"
            "<p>到期後系統會自動關機，寬限期過後將自動刪除。"
            "如需延長，請聯絡管理員或提出規格調整申請。</p>"
        ),
        now,
        suppress=suppress,
    ):
        resource.expiry_notified_at = now
        session.add(resource)


def _restored_deadline_html(resource: Resource, now: datetime) -> str:
    """從資源回收桶還原、重新給了寬限期的機器：信裡要寫最快哪時會刪；其他機器是空字串。"""
    deadline = held_until(
        expiry_date=resource.expiry_date,
        scheduled_deletion_at=resource.scheduled_deletion_at,
        now=now,
    )
    if deadline is None:
        return ""
    text = t(
        "recycleBin.restoredExpiredEmailDeadline",
        deletion_at=deadline.strftime("%Y-%m-%d %H:%M UTC"),
    )
    return f"<p>{text}</p>"


def _apply_restored_notice(
    session: Session, resource: Resource, now: datetime, *, suppress: bool = False
) -> None:
    """還原回來時已過期、又停著的機器：不會有「將自動關機」那封信，單獨通知一次。"""
    intro = t(
        "recycleBin.restoredExpiredEmailIntro",
        vmid=resource.vmid,
        expiry_date=resource.expiry_date,
    )
    if _send_owner_email(
        resource,
        f"[SkyLab] {t('recycleBin.restoredExpiredEmailSubject', vmid=resource.vmid)}",
        f"<p>{intro}</p>{_restored_deadline_html(resource, now)}",
        now,
        suppress=suppress,
    ):
        resource.expiry_notified_at = now
        session.add(resource)


def _apply_ttl_stop(
    session: Session,
    resource: Resource,
    now: datetime,
    *,
    is_running: bool = True,
    suppress: bool = False,
) -> None:
    # 已停著的機器不需要再排關機；已排程過同因關機就不重排（等待
    # process_auto_stops 執行），但上一輪寄信失敗時通知時間戳沒寫，
    # 仍要重試寄信；寄出成功後才不會再寄。
    if is_running and not (
        resource.auto_stop_reason == "ttl_expired" and resource.auto_stop_at is not None
    ):
        resource_repo.set_auto_stop(
            session=session,
            vmid=resource.vmid,
            auto_stop_at=now,
            auto_stop_reason="ttl_expired",
            commit=False,
        )
    # process_auto_stops 會把排程留到確認機器已停止（或關機後又被開回來）才清掉，
    # guest 不理 ACPI 時會在寬限期後強制斷電；之後機器若又被開起來且仍過期，
    # 會再走到這裡重排關機，但同一次到期只寄一封信
    if is_running:
        subject = f"[SkyLab] 資源 VMID {resource.vmid} 已到期，將自動關機"
        html = (
            f"<p>您的資源（VMID {resource.vmid}）已於 "
            f"{resource.expiry_date} 到期，系統即將自動關機。</p>"
            "<p>寬限期過後資源將被刪除，請儘速備份需要的資料。</p>"
            f"{_restored_deadline_html(resource, now)}"
        )
    else:
        # 已停著就不要說系統即將關機：這封信只是通知已到期，
        # 寬限期從這封信寄出起算（刪除時也要過到期日加寬限期）
        subject = f"[SkyLab] 資源 VMID {resource.vmid} 已到期，將在寬限期後刪除"
        html = (
            f"<p>您的資源（VMID {resource.vmid}）已於 "
            f"{resource.expiry_date} 到期，目前已停止。</p>"
            "<p>寬限期過後資源將被刪除，請儘速備份需要的資料。</p>"
            f"{_restored_deadline_html(resource, now)}"
        )
    if ttl_stop_email_due(
        expiry_date=resource.expiry_date,
        expiry_notified_at=resource.expiry_notified_at,
    ) and _send_owner_email(
        resource,
        subject,
        html,
        now,
        suppress=suppress,
    ):
        resource.expiry_notified_at = now
        session.add(resource)
    if is_running:
        logger.info("TTL expiry auto-stop scheduled for vmid=%s", resource.vmid)
    else:
        logger.info("TTL expiry: vmid=%s already stopped", resource.vmid)


def _apply_ttl_delete(
    session: Session,
    resource: Resource,
    now: datetime,
    pve_info: dict[str, Any] | None,
    *,
    suppress: bool = False,
) -> None:
    from app.services.resource import (
        deletion_service,
    )

    if pve_info is None:
        # PVE 上已不存在（或對照表把重複 VMID 排除）— 不入刪除佇列，
        # 只記錄避免每 tick 重試。
        logger.warning(
            "TTL delete skipped: vmid=%s not found on Proxmox (stale DB row?)",
            resource.vmid,
        )
        resource.scheduled_deletion_at = now
        session.add(resource)
        return

    # 對照表可能在建立刪除單前就過時；用 find_resource 重新確認身分。
    # 同一 VMID 出現在多個連線時它會拋 ProxmoxError（不可猜），
    # 由 process_ttl_lifecycle 的單台 try 接住並回滾，不建刪除單。
    try:
        verified = proxmox_service.find_resource(resource.vmid)
    except NotFoundError:
        logger.warning(
            "TTL delete skipped: vmid=%s vanished from Proxmox before queuing",
            resource.vmid,
        )
        resource.scheduled_deletion_at = now
        session.add(resource)
        return

    # 先寫 scheduled_deletion_at 並 flush：create_deletion_request 內部
    # 就 commit，所以兩者會在同一筆交易提交，延期流程不會在「單已建立、
    # scheduled 還看不到」的窗口裡誤判沒有刪除單可收。寄信留在 commit 之後。
    resource.scheduled_deletion_at = now
    session.add(resource)
    session.flush()
    deletion_service.create_deletion_request(
        session=session,
        user_id=resource.user_id,
        vmid=resource.vmid,
        resource_info={
            "name": verified.get("name"),
            "node": verified.get("node"),
            "type": verified.get("type"),
        },
        purge=True,
        force=True,
    )
    # create_deletion_request 已有 pending 單時不會 commit（或在衝突時
    # 回滾），重新寫一次讓外層 commit 一定帶到 scheduled_deletion_at。
    resource.scheduled_deletion_at = now
    session.add(resource)
    _send_owner_email(
        resource,
        f"[SkyLab] 資源 VMID {resource.vmid} 已進入刪除佇列",
        (
            f"<p>您的資源（VMID {resource.vmid}）到期寬限期已滿，"
            "系統已將其加入自動刪除佇列。</p>"
        ),
        now,
        suppress=suppress,
    )
    logger.warning("TTL grace elapsed: vmid=%s queued for deletion", resource.vmid)


def _vmids_with_open_deletion(session: Session) -> set[int]:
    """目前有 pending/running 刪除單的 vmid（單次查詢）。

    刪除單失敗或被取消後，``scheduled_deletion_at`` 仍留著值，TTL 會誤以為
    這台已經處理過而永遠不再動它；用這份清單區分「真的排在佇列裡」與
    「排過但沒成功」。
    """
    rows = session.exec(
        select(DeletionRequest.vmid).where(
            col(DeletionRequest.status).in_(
                [DeletionRequestStatus.pending, DeletionRequestStatus.running]
            )
        )
    ).all()
    return {int(vmid) for vmid in rows if vmid is not None}


def _vmids_with_open_mining_incident(session: Session) -> set[int]:
    """有未結案挖礦事件（detected／suspended）的 vmid（單次查詢）。

    這些機器可能被反挖礦模組暫停（paused 在 PVE 仍回報 running、CPU 趨近 0），
    自動關機會毀掉待審的記憶體狀態，事後 dismiss 也 resume 不回來；
    交由管理員審核處置，TTL 關機與刪除、閒置偵測都先跳過。
    """
    from app.services.security import mining_service

    return mining_service.open_incident_vmids(session)


def _lock_and_reload(session: Session, resource: Resource) -> Resource | None:
    """鎖住資源列並重讀最新狀態；列已不存在回 None。

    PVE 列舉可能花數十秒，期間管理員延期會改 expiry_date；用載入時的
    舊值決定 stop／delete 會把已延期的機器關掉或刪掉。鎖住列後重讀
    （populate_existing 蓋掉 session 裡的舊值），再用新值重算動作。
    """
    return session.exec(
        select(Resource)
        .where(Resource.vmid == resource.vmid)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def _decide_ttl_action(
    resource: Resource,
    *,
    is_running: bool,
    now: datetime,
    config: Any,
    deletion_pending: bool,
) -> TtlAction:
    """對一台資源算 TTL 動作；極端到期日（例如 9999-12-31）加寬限期會
    溢位，此時只跳過這一台並記 ERROR，不讓整輪排程中斷。"""
    try:
        return decide_ttl_action(
            expiry_date=resource.expiry_date,
            expiry_notified_at=resource.expiry_notified_at,
            scheduled_deletion_at=resource.scheduled_deletion_at,
            is_running=is_running,
            now=now,
            warn_days=config.expiry_warn_days,
            grace_delete_days=config.expiry_grace_delete_days,
            deletion_pending=deletion_pending,
        )
    except OverflowError:
        logger.error(
            "TTL decision skipped for vmid=%s: expiry_date=%s exceeds the "
            "representable range when the grace period is added",
            resource.vmid,
            resource.expiry_date,
            exc_info=True,
        )
        return TtlAction.none


def process_ttl_lifecycle() -> int:
    """Scheduler tick：TTL 漸進回收（通知 → 關機 → 寬限期 → 刪除佇列）。"""
    global _email_connection_error_seen
    _email_connection_error_seen = False
    actions = 0
    now = _utc_now()
    with Session(engine) as session:
        config = governance_repo.get_governance_config(session=session)
        if not config.ttl_enabled:
            return 0
        resources = resource_repo.list_resources_with_expiry(session=session)
        if not resources:
            return 0
        pve_map, unreachable_connections = (
            proxmox_service.list_all_resources_by_vmid_with_unreachable()
        )
        open_deletions = _vmids_with_open_deletion(session)
        open_mining = _vmids_with_open_mining_incident(session)
        # 進迴圈前先把 vmid 存成純值：前一台 commit 會讓 batch 裡
        # 尚未處理的 ORM 物件過期，列又被別的行程刪掉時，之後再讀
        # resource.vmid 會拋 ObjectDeletedError，連例外處理一起跳出
        # 逐台隔離。逐台用 session.get 重讀，查不到就跳過。
        batch_vmids = [int(resource.vmid) for resource in resources]

        for vmid in batch_vmids:
            try:
                resource = session.get(Resource, vmid, populate_existing=True)
                if resource is None:
                    continue
                pve_info = pve_map.get(vmid)
                if pve_info is None and unreachable_connections:
                    # 有連線沒答上來：沒列到不代表機器不在 PVE 上，
                    # 這一輪直接略過，不寫 scheduled_deletion_at 也不排關機，
                    # 等連線恢復後再判斷。
                    continue
                is_running = (
                    pve_info is not None
                    and str(pve_info.get("status") or "") == "running"
                )
                action = _decide_ttl_action(
                    resource,
                    is_running=is_running,
                    now=now,
                    config=config,
                    deletion_pending=vmid in open_deletions,
                )
                if action is TtlAction.none:
                    continue
                if action in (TtlAction.stop, TtlAction.delete) and (
                    vmid in open_mining
                ):
                    continue
                # 鎖列重讀並重算：PVE 列舉期間延期若已提交，舊值
                # 不能再決定關機或刪除；stop／delete 尤其不能用舊值。
                locked = _lock_and_reload(session, resource)
                if locked is None:
                    continue
                resource = locked
                action = _decide_ttl_action(
                    resource,
                    is_running=is_running,
                    now=now,
                    config=config,
                    deletion_pending=vmid in open_deletions,
                )
                if action is TtlAction.none:
                    continue
                if action in (TtlAction.stop, TtlAction.delete) and (
                    vmid in open_mining
                ):
                    continue
                if action is TtlAction.warn:
                    _apply_ttl_warn(
                        session, resource, now, suppress=_email_connection_error_seen
                    )
                elif action is TtlAction.stop:
                    _apply_ttl_stop(
                        session,
                        resource,
                        now,
                        is_running=is_running,
                        suppress=_email_connection_error_seen,
                    )
                elif action is TtlAction.restored_notice:
                    _apply_restored_notice(
                        session, resource, now, suppress=_email_connection_error_seen
                    )
                elif action is TtlAction.delete:
                    _apply_ttl_delete(
                        session,
                        resource,
                        now,
                        pve_info,
                        suppress=_email_connection_error_seen,
                    )
                actions += 1
                session.commit()
            except Exception:
                session.rollback()
                logger.exception("TTL lifecycle failed for vmid=%s", vmid)
    return actions


# ── 閒置偵測 ──────────────────────────────────────────────────────────────


def _fetch_avg_cpu(
    resource: Resource,
    pve_info: dict[str, Any],
    *,
    window_hours: int,
    now: datetime,
) -> float | None:
    node = str(pve_info.get("node") or "")
    rtype: Literal["qemu", "lxc"] = (
        "lxc" if str(pve_info.get("type") or "") == "lxc" else "qemu"
    )
    if not node:
        return None
    timeframe = timeframe_for_window(window_hours)
    try:
        rrd = proxmox_service.get_rrd_data(node, resource.vmid, rtype, timeframe)
    except Exception:
        logger.warning("Failed to fetch RRD for vmid=%s", resource.vmid)
        return None
    return average_cpu_percent(rrd, window_hours=window_hours, now=now)


def _uptime_seconds(pve_info: dict[str, Any]) -> int | None:
    """cluster/resources 條目的本次開機秒數；缺欄位或非數字回 None。"""
    raw = pve_info.get("uptime")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _apply_idle_action(
    session: Session,
    resource: Resource,
    action: IdleAction,
    now: datetime,
    *,
    grace_hours: int,
    suppress: bool = False,
) -> None:
    if action is IdleAction.mark:
        # 靜默標記：通知留到持續閒置達 idle_notify_after_hours 時再寄
        resource.idle_since = now
        resource.idle_notified_at = None
        session.add(resource)
        logger.info("Idle detected: vmid=%s marked (silent)", resource.vmid)
    elif action is IdleAction.notify:
        idle_hours = 0
        if resource.idle_since is not None:
            idle_hours = int((now - resource.idle_since).total_seconds() // 3600)
        remaining_hours = max(grace_hours - idle_hours, 0)
        if _send_owner_email(
            resource,
            f"[SkyLab] 資源 VMID {resource.vmid} 疑似閒置",
            (
                f"<p>您的資源（VMID {resource.vmid}）CPU 使用率已持續約 "
                f"{idle_hours} 小時低於閾值，被判定為閒置。</p>"
                f"<p>若持續閒置，系統將在約 {remaining_hours} 小時後自動關機"
                "（資料保留，可隨時重新開機）。"
                "若您仍在使用，請忽略此信 — 有實際負載後標記會自動解除。</p>"
            ),
            now,
            suppress=suppress,
        ):
            resource.idle_notified_at = now
            session.add(resource)
            logger.info(
                "Idle persisted %sh: vmid=%s owner notified", idle_hours, resource.vmid
            )
    elif action is IdleAction.stop:
        resource_repo.set_auto_stop(
            session=session,
            vmid=resource.vmid,
            auto_stop_at=now,
            auto_stop_reason="idle",
            commit=False,
        )
        # idle_since 在排程關機後仍保留；VM 沒關成時每次重掃都會再判 stop，
        # 只重排關機、同一段閒置只寄一封信（以 idle_notified_at 記錄）
        if idle_stop_email_due(
            idle_since=resource.idle_since,
            idle_notified_at=resource.idle_notified_at,
            grace_hours=grace_hours,
        ) and _send_owner_email(
            resource,
            f"[SkyLab] 閒置資源 VMID {resource.vmid} 將自動關機",
            (
                f"<p>您的資源（VMID {resource.vmid}）閒置寬限期已滿，"
                "系統即將自動關機。資料保留，可隨時重新開機。</p>"
            ),
            now,
            suppress=suppress,
        ):
            resource.idle_notified_at = now
            session.add(resource)
        logger.info("Idle grace elapsed: vmid=%s auto-stop scheduled", resource.vmid)
    elif action is IdleAction.clear:
        resource.idle_since = None
        resource.idle_notified_at = None
        session.add(resource)
        logger.info("Idle cleared: vmid=%s (active again or rebooted)", resource.vmid)


def _clear_idle_marks(session: Session) -> None:
    """清除所有個人資源的閒置標記。

    閒置偵測停用期間沒有人看負載，保留舊的 ``idle_since`` 會讓重新開啟後
    依停用前的標記起算閒置時數，未經通知就直接排關機。停用時先清掉，
    重新開啟後每台都要重新經過觀察視窗、標記與通知。
    """
    rows = session.exec(
        select(Resource).where(
            Resource.allocation_scope == "personal",  # type: ignore[union-attr]
            Resource.idle_since.isnot(None)  # type: ignore[union-attr]
            | Resource.idle_notified_at.isnot(None),  # type: ignore[union-attr]
        )
    ).all()
    for resource in rows:
        resource.idle_since = None
        resource.idle_notified_at = None
        session.add(resource)
    if rows:
        session.commit()


def process_idle_detection() -> int:
    """Scheduler tick：閒置偵測（每 tick 至多掃 idle_scan_batch_size 台）。

    狀態機（皆從 ``idle_since`` 起算）：連續開機滿觀察視窗且平均 CPU 低於閾值
    → 靜默標記 → 持續 ``idle_notify_after_hours`` 通知擁有者
    → 持續 ``idle_grace_hours`` 排程自動關機。有負載或重開機即清除標記。
    """
    global _email_connection_error_seen
    _email_connection_error_seen = False
    actions = 0
    now = _utc_now()
    with Session(engine) as session:
        config = governance_repo.get_governance_config(session=session)
        if not config.idle_detection_enabled:
            _clear_idle_marks(session)
            return 0

        pve_map = proxmox_service.list_all_resources_by_vmid()
        running_vmids = [
            vmid
            for vmid, info in pve_map.items()
            if str(info.get("status") or "") == "running"
        ]
        candidates = resource_repo.list_idle_scan_candidates(
            session=session,
            vmids=running_vmids,
            checked_before=now - timedelta(minutes=IDLE_RESCAN_MINUTES),
            limit=config.idle_scan_batch_size,
        )
        open_mining = (
            _vmids_with_open_mining_incident(session) if candidates else set()
        )

        # 進迴圈前先把 vmid 存成純值，逐台用 session.get 重讀：
        # 前一台 commit 後物件過期、列又被別的行程刪掉時，在 try 外
        # 讀 resource.vmid 或在 finally 寫入該列都會拋
        # ObjectDeletedError／StaleDataError，跳出逐台隔離。
        batch_vmids = [int(resource.vmid) for resource in candidates]

        for vmid in batch_vmids:
            try:
                resource = session.get(Resource, vmid, populate_existing=True)
                if resource is None:
                    continue
                pve_info = pve_map.get(vmid)
                if pve_info is None:
                    continue
                if vmid in open_mining:
                    # 被反挖礦暫停的 VM 看起來是 running 且 CPU 趨近 0：不判閒置，
                    # 並清掉舊標記，避免事件 dismiss 恢復後立刻被排關機
                    resource.idle_since = None
                    resource.idle_notified_at = None
                    resource.idle_checked_at = now
                    session.add(resource)
                    session.commit()
                    continue
                try:
                    avg_cpu = _fetch_avg_cpu(
                        resource,
                        pve_info,
                        window_hours=config.idle_window_hours,
                        now=now,
                    )
                    action = decide_idle_action(
                        avg_cpu=avg_cpu,
                        idle_since=resource.idle_since,
                        idle_notified_at=resource.idle_notified_at,
                        now=now,
                        threshold_percent=config.idle_cpu_threshold_percent,
                        notify_after_hours=config.idle_notify_after_hours,
                        grace_hours=config.idle_grace_hours,
                        window_hours=config.idle_window_hours,
                        uptime_seconds=_uptime_seconds(pve_info),
                    )
                    if action is not IdleAction.none:
                        _apply_idle_action(
                            session,
                            resource,
                            action,
                            now,
                            grace_hours=config.idle_grace_hours,
                            suppress=_email_connection_error_seen,
                        )
                        actions += 1
                except Exception:
                    session.rollback()
                    logger.exception("Idle detection failed for vmid=%s", vmid)
                finally:
                    # 無論成敗都推進游標，避免故障資源卡死輪替；
                    # 推進失敗（例如列已刪除）只回滾並記 ERROR，
                    # 不可讓 finally 的例外跳出逐台隔離。
                    try:
                        resource.idle_checked_at = now
                        session.add(resource)
                        session.commit()
                    except Exception:
                        session.rollback()
                        logger.exception(
                            "Idle detection cursor update failed for vmid=%s",
                            vmid,
                        )
            except Exception:
                session.rollback()
                logger.exception("Idle detection failed for vmid=%s", vmid)
    return actions
