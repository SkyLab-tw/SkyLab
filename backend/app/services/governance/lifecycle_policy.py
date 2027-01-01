"""TTL 與閒置回收的決策純函式。

不碰 DB / PVE / SMTP — 輸入資源狀態與 now，輸出單一動作，
由 ``lifecycle_service`` 負責 I/O。
"""

from __future__ import annotations

import enum
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.infrastructure.proxmox.rrd import window_cpu_percentages


class TtlAction(str, enum.Enum):
    warn = "warn"      # 到期前通知擁有者
    stop = "stop"      # 已到期：排程自動關機
    delete = "delete"  # 寬限期滿：進刪除佇列
    # 從資源回收桶還原回來時已過期：告訴擁有者最快哪時會刪、要申請延期
    restored_notice = "restored_notice"
    none = "none"


class IdleAction(str, enum.Enum):
    mark = "mark"      # 首次偵測到閒置：只記 idle_since，不通知
    notify = "notify"  # 持續閒置達通知時數：通知擁有者
    stop = "stop"      # 閒置寬限期滿：排程自動關機
    clear = "clear"    # 恢復活躍或重開機：清除閒置標記
    none = "none"


def expiry_datetime(expiry_date: date) -> datetime:
    """回傳既有生命週期政策使用的到期日 00:00 UTC 界線。"""
    return datetime(
        expiry_date.year, expiry_date.month, expiry_date.day, tzinfo=timezone.utc
    )


# 排過刪除卻沒成功時，隔多久才重排一次
DELETION_RETRY_AFTER_HOURS = 24


def restored_deletion_at(
    *,
    expiry_date: date | None,
    now: datetime,
    warn_days: int,
    grace_delete_days: int,
) -> datetime | None:
    """機器從資源回收桶還原給使用者時，最早什麼時候才可以被 TTL 刪除。

    在回收桶期間 TTL 看不到這台，到期通知、關機與寬限期都沒有發生過，所以已經到期
    的機器從還原這一刻重新給一段完整的寬限期；不這樣做的話，過了原本寬限期的機器
    一還原，下一輪就被永久刪除。

    寬限天數可以設成 0（到期即刪），平常靠到期前 ``warn_days`` 天的通知讓使用者有
    時間反應；還原時那段時間已經過了（或只剩一部分），所以至少給 ``warn_days`` 天。

    回 None 表示照原本的到期日走就好：還沒進入到期前通知的期間，或到期日加寬限期
    本來就還有 ``warn_days`` 天以上。
    """
    if expiry_date is None:
        return None
    expiry_at = expiry_datetime(expiry_date)
    if now >= expiry_at:
        return now + timedelta(days=max(grace_delete_days, warn_days))
    # 先減再比：到期日可以遠到 9999 年，往後加會溢位
    notice = timedelta(days=warn_days)
    if expiry_at - now >= notice - timedelta(days=grace_delete_days):
        return None
    return now + notice


def granted_deletion_at(
    *,
    expiry_date: date | None,
    scheduled_deletion_at: datetime | None,
    now: datetime,
) -> datetime | None:
    """還原時由 ``restored_deletion_at`` 定的最早可刪除時間；沒有定過或已經過了回 None。

    不管現在到期了沒：還沒到期、但還原時被補足時間的機器也有值。

    ``scheduled_deletion_at`` 有兩個寫入來源：還原寫的是未來的時間，這之前不可以刪；
    TTL 把機器排進刪除佇列時寫的是當下，之後看起來一定是過去。
    """
    if expiry_date is None or scheduled_deletion_at is None:
        return None
    scheduled_at = _as_utc(scheduled_deletion_at)
    return scheduled_at if scheduled_at > now else None


def held_until(
    *,
    expiry_date: date | None,
    scheduled_deletion_at: datetime | None,
    now: datetime,
) -> datetime | None:
    """已到期、但刪除時間還沒到（見 ``granted_deletion_at``）就回那個時間。"""
    if expiry_date is None or now < expiry_datetime(expiry_date):
        return None
    return granted_deletion_at(
        expiry_date=expiry_date,
        scheduled_deletion_at=scheduled_deletion_at,
        now=now,
    )


def decide_ttl_action(
    *,
    expiry_date: date | None,
    expiry_notified_at: datetime | None,
    scheduled_deletion_at: datetime | None,
    is_running: bool,
    now: datetime,
    warn_days: int,
    grace_delete_days: int,
    deletion_pending: bool = False,
    deletion_retry_after_hours: int = DELETION_RETRY_AFTER_HOURS,
) -> TtlAction:
    """``deletion_pending``：這台機器目前有 pending/running 的刪除單。"""
    if expiry_date is None:
        return TtlAction.none

    expiry_at = expiry_datetime(expiry_date)

    # 從資源回收桶還原回來、重新給了寬限期的機器：時間到之前不刪，和一般寬限期一樣
    # 只關機；停著的不會走到關機那封信，所以另外通知一次（已經排進刪除的不用再通知）。
    # 時間到了還沒延期，就接到下面「排過刪除卻沒成功」的重排規則去刪。
    if (
        held_until(
            expiry_date=expiry_date,
            scheduled_deletion_at=scheduled_deletion_at,
            now=now,
        )
        is not None
    ):
        if is_running:
            return TtlAction.stop
        if not deletion_pending and ttl_stop_email_due(
            expiry_date=expiry_date, expiry_notified_at=expiry_notified_at
        ):
            return TtlAction.restored_notice
        return TtlAction.none

    # 寬限期滿：進刪除佇列（優先於 stop — 即使還在跑，刪除流程會處理）
    if now >= expiry_at + timedelta(days=grace_delete_days):
        if scheduled_deletion_at is None:
            # 還沒排過刪除：刪除前必須先寄過這次到期的「將自動關機」通知，
            # 並從通知時間起算寬限期。TTL 停用期間到期、或寬限期被調短時，
            # 到期日加寬限期可能早已過去，但擁有者從未收到通知也不能直接刪。
            if grace_delete_days == 0:
                # 到期即刪：靠到期前 warn_days 天的通知讓使用者反應
                return TtlAction.delete
            if expiry_notified_at is not None and _as_utc(
                expiry_notified_at
            ) >= expiry_at and now >= _as_utc(
                expiry_notified_at
            ) + timedelta(days=grace_delete_days):
                return TtlAction.delete
            if ttl_stop_email_due(
                expiry_date=expiry_date, expiry_notified_at=expiry_notified_at
            ):
                # 還沒寄過關機通知：先走通知與關機（即使已停著也要寄通知），
                # 通知送出後 expiry_notified_at 會被蓋成通知時間，之後才會刪
                return TtlAction.stop
            # 已寄過通知、但通知後寬限期還沒過：停著就等、還在跑就先關機
            return TtlAction.stop if is_running else TtlAction.none
        # 排程過但刪除單已 failed/cancelled（或當時 PVE 查不到而只記了時間），
        # 機器就這樣永遠留著 —— scheduled_deletion_at 有值會讓後續每個 tick
        # 都判成「已處理」。隔一段時間重排一次，直到真的有刪除單在跑。
        scheduled_at = (
            scheduled_deletion_at
            if scheduled_deletion_at.tzinfo is not None
            else scheduled_deletion_at.replace(tzinfo=timezone.utc)
        )
        if (
            not deletion_pending
            and now - scheduled_at >= timedelta(hours=deletion_retry_after_hours)
        ):
            return TtlAction.delete
        return TtlAction.none

    # 已到期：自動關機（冪等 — 已停止就不再動作）
    if now >= expiry_at:
        return TtlAction.stop if is_running else TtlAction.none

    # 到期前 warn_days 內：通知一次
    if now >= expiry_at - timedelta(days=warn_days) and expiry_notified_at is None:
        return TtlAction.warn

    return TtlAction.none


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def ttl_stop_email_due(
    *, expiry_date: date | None, expiry_notified_at: datetime | None
) -> bool:
    """這次到期的「已到期，將自動關機」信是否還沒寄過。

    寄出時把 ``expiry_notified_at`` 蓋成寄信時間（必然晚於到期時刻），之後
    VM 沒關成（guest 不理 ACPI）而每 tick 重排關機時，就不會每分鐘再寄一封。
    延期會把 ``expiry_notified_at`` 清成 None，新的到期日照常通知。
    """
    if expiry_date is None or expiry_notified_at is None:
        return True
    return _as_utc(expiry_notified_at) < expiry_datetime(expiry_date)


def idle_stop_email_due(
    *,
    idle_since: datetime | None,
    idle_notified_at: datetime | None,
    grace_hours: int,
) -> bool:
    """這段閒置（同一個 ``idle_since``）的「將自動關機」信是否還沒寄過。

    排程閒置關機時把 ``idle_notified_at`` 蓋成當下（必然不早於
    ``idle_since + grace_hours``）；通知階段的時間戳一定早於寬限期滿，
    兩者因此分得開。VM 沒關成而每次重掃又判 stop 時，只重排關機、不再寄信。
    """
    if idle_since is None or idle_notified_at is None:
        return True
    return _as_utc(idle_notified_at) < _as_utc(idle_since) + timedelta(
        hours=grace_hours
    )


def average_cpu_percent(
    rrd: list[dict[str, Any]], *, window_hours: int, now: datetime
) -> float | None:
    """RRD（PVE rrddata 格式）在時間視窗內的平均 CPU（percent）。

    無有效資料點回傳 None（不可據此判斷閒置）。
    """
    values = window_cpu_percentages(rrd, window_hours=window_hours, now=now)
    if not values:
        return None
    return sum(values) / len(values)


def decide_idle_action(
    *,
    avg_cpu: float | None,
    idle_since: datetime | None,
    idle_notified_at: datetime | None,
    now: datetime,
    threshold_percent: float,
    notify_after_hours: int,
    grace_hours: int,
    window_hours: int,
    uptime_seconds: int | None,
) -> IdleAction:
    """閒置狀態機：mark（靜默標記）→ notify（持續 notify_after_hours）
    → stop（持續 grace_hours）；三者都從 ``idle_since`` 起算。

    ``uptime_seconds`` 為 PVE 回報的本次開機秒數（未知則傳 None）。
    """
    if uptime_seconds is not None:
        # 標記閒置後曾重開機：舊標記失效，重新起算（否則重開後會因寬限期
        # 早已過而立刻再被排關機）。
        if idle_since is not None and now - idle_since > timedelta(
            seconds=uptime_seconds
        ):
            return IdleAction.clear
        # 開機時間還沒蓋滿觀察視窗：關機期間 RRD 沒有 cpu 值，平均只代表
        # 這段短暫開機時間，不構成「長期」閒置，不判斷。
        if uptime_seconds < window_hours * 3600:
            return IdleAction.none

    if avg_cpu is None:
        # 無數據不做任何判斷（也不清標記 — 避免 PVE 抖動反覆清除）
        return IdleAction.none

    if avg_cpu >= threshold_percent:
        return IdleAction.clear if idle_since is not None else IdleAction.none

    if idle_since is None:
        return IdleAction.mark
    idle_for = now - idle_since
    if idle_for >= timedelta(hours=grace_hours):
        return IdleAction.stop
    if idle_notified_at is None and idle_for >= timedelta(hours=notify_after_hours):
        return IdleAction.notify
    return IdleAction.none
