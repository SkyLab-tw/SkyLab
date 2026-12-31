"""TTL/閒置生命週期決策純函式測試（假時鐘，不依賴 PVE/DB）。"""

from datetime import date, datetime, timedelta, timezone

from app.services.governance.lifecycle_policy import (
    IdleAction,
    TtlAction,
    average_cpu_percent,
    decide_idle_action,
    decide_ttl_action,
    expiry_datetime,
    granted_deletion_at,
    held_until,
    restored_deletion_at,
)

NOW = datetime(2026, 7, 4, 12, 0, 0, tzinfo=timezone.utc)
WARN_DAYS = 3
GRACE_DAYS = 7


def _ttl(
    *,
    expiry: date | None,
    notified: datetime | None = None,
    scheduled: datetime | None = None,
    running: bool = True,
    now: datetime = NOW,
    deletion_pending: bool = False,
) -> TtlAction:
    return decide_ttl_action(
        expiry_date=expiry,
        expiry_notified_at=notified,
        scheduled_deletion_at=scheduled,
        is_running=running,
        now=now,
        warn_days=WARN_DAYS,
        grace_delete_days=GRACE_DAYS,
        deletion_pending=deletion_pending,
    )


class TestDecideTtlAction:
    def test_warning_and_stop_use_the_existing_expiry_boundary(self) -> None:
        expiry = date(2026, 7, 5)
        assert expiry_datetime(expiry) == datetime(2026, 7, 5, tzinfo=timezone.utc)
        assert _ttl(expiry=expiry, now=datetime(2026, 7, 4, 23, 59, tzinfo=timezone.utc)) is TtlAction.warn
        assert _ttl(expiry=expiry, now=datetime(2026, 7, 5, tzinfo=timezone.utc)) is TtlAction.stop

    def test_no_expiry(self) -> None:
        assert _ttl(expiry=None) is TtlAction.none

    def test_far_from_expiry(self) -> None:
        assert _ttl(expiry=NOW.date() + timedelta(days=30)) is TtlAction.none

    def test_warn_window_not_notified(self) -> None:
        assert _ttl(expiry=NOW.date() + timedelta(days=2)) is TtlAction.warn

    def test_warn_window_already_notified(self) -> None:
        assert (
            _ttl(
                expiry=NOW.date() + timedelta(days=2),
                notified=NOW - timedelta(days=1),
            )
            is TtlAction.none
        )

    def test_expired_running(self) -> None:
        assert _ttl(expiry=NOW.date() - timedelta(days=1)) is TtlAction.stop

    def test_expired_not_running(self) -> None:
        assert (
            _ttl(expiry=NOW.date() - timedelta(days=1), running=False)
            is TtlAction.none
        )

    def test_grace_elapsed_delete(self) -> None:
        expiry = NOW.date() - timedelta(days=GRACE_DAYS + 1)
        assert (
            _ttl(
                expiry=expiry,
                # 已寄過關機通知（到期後），且通知後寬限期也已過
                notified=expiry_datetime(expiry) + timedelta(days=1),
                running=False,
            )
            is TtlAction.delete
        )

    def test_grace_elapsed_already_scheduled(self) -> None:
        assert (
            _ttl(
                expiry=NOW.date() - timedelta(days=GRACE_DAYS + 1),
                scheduled=NOW - timedelta(hours=1),
                running=False,
            )
            is TtlAction.none
        )

    def test_scheduled_long_ago_without_pending_request_reschedules(self) -> None:
        """排過刪除但刪除單已失敗／取消：隔 24 小時重排一次，不是永遠放著。"""
        assert (
            _ttl(
                expiry=NOW.date() - timedelta(days=GRACE_DAYS + 5),
                scheduled=NOW - timedelta(hours=25),
                running=False,
            )
            is TtlAction.delete
        )

    def test_scheduled_long_ago_with_pending_request_waits(self) -> None:
        """刪除單還在佇列裡跑就不重排（避免重複入列）。"""
        assert (
            _ttl(
                expiry=NOW.date() - timedelta(days=GRACE_DAYS + 5),
                scheduled=NOW - timedelta(hours=25),
                running=False,
                deletion_pending=True,
            )
            is TtlAction.none
        )

    def test_naive_scheduled_timestamp_is_treated_as_utc(self) -> None:
        assert (
            _ttl(
                expiry=NOW.date() - timedelta(days=GRACE_DAYS + 5),
                scheduled=(NOW - timedelta(hours=25)).replace(tzinfo=None),
                running=False,
            )
            is TtlAction.delete
        )

    def test_grace_elapsed_still_running_deletes(self) -> None:
        # 寬限期滿即使還在跑也應進刪除佇列（刪除服務會處理關機）
        expiry = NOW.date() - timedelta(days=GRACE_DAYS + 1)
        assert (
            _ttl(
                expiry=expiry,
                notified=expiry_datetime(expiry) + timedelta(days=1),
            )
            is TtlAction.delete
        )


class TestGraceElapsedRequiresStopNotification:
    """到期日加寬限期已過、但這次到期還沒寄過關機通知時不可直接刪。

    例如 TTL 停用期間機器到期、重新啟用時已過寬限期：先走通知與關機，
    從通知時間起算寬限期；只有已通知且通知後寬限期也過了才進刪除佇列。
    """

    LONG_EXPIRED = NOW.date() - timedelta(days=GRACE_DAYS + 8)

    def test_never_notified_running_stops_instead_of_deleting(self) -> None:
        assert _ttl(expiry=self.LONG_EXPIRED) is TtlAction.stop

    def test_never_notified_stopped_stops_to_send_notice(self) -> None:
        # 已停著也要走 stop，呼叫端會寄「將自動關機」信並記錄通知時間
        assert _ttl(expiry=self.LONG_EXPIRED, running=False) is TtlAction.stop

    def test_only_pre_expiry_warn_does_not_count_as_stop_notice(self) -> None:
        warned = expiry_datetime(self.LONG_EXPIRED) - timedelta(days=1)
        assert _ttl(expiry=self.LONG_EXPIRED, notified=warned) is TtlAction.stop
        assert (
            _ttl(expiry=self.LONG_EXPIRED, notified=warned, running=False)
            is TtlAction.stop
        )

    def test_grace_runs_from_notification_not_expiry(self) -> None:
        # 到期日加寬限期已過，但關機通知只寄了 3 天前（寬限 7 天）
        notified = NOW - timedelta(days=3)
        assert _ttl(expiry=self.LONG_EXPIRED, notified=notified) is TtlAction.stop
        assert (
            _ttl(expiry=self.LONG_EXPIRED, notified=notified, running=False)
            is TtlAction.none
        )

    def test_delete_once_grace_since_notification_elapsed(self) -> None:
        notified = NOW - timedelta(days=GRACE_DAYS + 1)
        assert _ttl(expiry=self.LONG_EXPIRED, notified=notified) is TtlAction.delete
        assert (
            _ttl(expiry=self.LONG_EXPIRED, notified=notified, running=False)
            is TtlAction.delete
        )

    def test_grace_zero_still_deletes_immediately(self) -> None:
        assert (
            decide_ttl_action(
                expiry_date=self.LONG_EXPIRED,
                expiry_notified_at=None,
                scheduled_deletion_at=None,
                is_running=True,
                now=NOW,
                warn_days=WARN_DAYS,
                grace_delete_days=0,
            )
            is TtlAction.delete
        )


class TestRestoredFromRecycleBin:
    """還原時已過期的機器：``scheduled_deletion_at`` 是未來的時間，這之前不可以刪。"""

    LONG_EXPIRED = NOW.date() - timedelta(days=GRACE_DAYS + 8)

    def test_deletion_is_held_until_the_given_time(self) -> None:
        held = NOW + timedelta(seconds=1)
        for scheduled in (held, held.replace(tzinfo=None)):
            assert (
                _ttl(expiry=self.LONG_EXPIRED, scheduled=scheduled, running=False)
                is TtlAction.restored_notice
            )
            assert (
                _ttl(expiry=self.LONG_EXPIRED, scheduled=scheduled) is TtlAction.stop
            )

    def test_owner_is_notified_once(self) -> None:
        kwargs = {
            "expiry": self.LONG_EXPIRED,
            "scheduled": NOW + timedelta(days=3),
            "running": False,
        }
        assert _ttl(**kwargs, notified=NOW) is TtlAction.none
        # 到期前寄過的「即將到期」不算
        before_expiry = expiry_datetime(self.LONG_EXPIRED) - timedelta(days=1)
        assert _ttl(**kwargs, notified=before_expiry) is TtlAction.restored_notice
        # 已經排進刪除佇列（還原後又按了永久刪除）：不再叫人申請延期
        assert _ttl(**kwargs, deletion_pending=True) is TtlAction.none

    def test_deleted_after_the_held_time(self) -> None:
        held = NOW - timedelta(hours=24)
        assert (
            _ttl(expiry=self.LONG_EXPIRED, scheduled=held, notified=NOW, running=False)
            is TtlAction.delete
        )

    def test_unexpired_machine_ignores_a_future_deletion_time(self) -> None:
        assert (
            _ttl(
                expiry=NOW.date() + timedelta(days=30),
                scheduled=NOW + timedelta(days=3),
            )
            is TtlAction.none
        )

    def test_granted_deletion_time_covers_machines_not_expired_yet(self) -> None:
        """``held_until`` 只認已到期的；還沒到期、還原時被補足時間的要由這支看出來。"""
        soon = NOW.date() + timedelta(days=1)
        granted = NOW + timedelta(days=WARN_DAYS)
        for expiry, held in ((soon, None), (self.LONG_EXPIRED, granted)):
            kwargs = {"expiry_date": expiry, "scheduled_deletion_at": granted}
            assert granted_deletion_at(**kwargs, now=NOW) == granted
            assert held_until(**kwargs, now=NOW) == held
            # 時間到了就不算；TTL 排進刪除時寫的是當下，一樣不算
            assert granted_deletion_at(**kwargs, now=granted) is None
            assert held_until(**kwargs, now=granted) is None
        for expiry, scheduled in ((None, granted), (soon, None)):
            assert (
                granted_deletion_at(
                    expiry_date=expiry, scheduled_deletion_at=scheduled, now=NOW
                )
                is None
            )

    def test_restored_deletion_at(self) -> None:
        def at(expiry: date | None, *, grace: int = GRACE_DAYS) -> datetime | None:
            return restored_deletion_at(
                expiry_date=expiry,
                now=NOW,
                warn_days=WARN_DAYS,
                grace_delete_days=grace,
            )

        assert at(None) is None
        assert at(NOW.date() + timedelta(days=1)) is None
        assert at(date(9999, 12, 31)) is None
        assert at(NOW.date()) == NOW + timedelta(days=GRACE_DAYS)
        assert at(self.LONG_EXPIRED) == NOW + timedelta(days=GRACE_DAYS)
        assert at(self.LONG_EXPIRED, grace=0) == NOW + timedelta(days=WARN_DAYS)

    def test_restored_just_before_expiry_with_a_short_grace(self) -> None:
        """還沒到期，但到期加寬限期不到 ``warn_days`` 天：補足到 ``warn_days`` 天。"""

        def at(*, days_left: int, grace: int) -> datetime | None:
            return restored_deletion_at(
                expiry_date=NOW.date() + timedelta(days=days_left),
                now=NOW,
                warn_days=WARN_DAYS,
                grace_delete_days=grace,
            )

        # NOW 是中午 12 點，明天 00:00 到期＝剩 12 小時
        assert at(days_left=1, grace=0) == NOW + timedelta(days=WARN_DAYS)
        assert at(days_left=1, grace=2) == NOW + timedelta(days=WARN_DAYS)
        # 本來就有 WARN_DAYS 天以上，照原本的到期日走
        assert at(days_left=1, grace=3) is None
        assert at(days_left=WARN_DAYS + 1, grace=0) is None


class TestAverageCpuPercent:
    def test_window_filter_and_mean(self) -> None:
        rrd = [
            # 視窗外（3 小時前，window=2）
            {"time": (NOW - timedelta(hours=3)).timestamp(), "cpu": 1.0},
            {"time": (NOW - timedelta(hours=1)).timestamp(), "cpu": 0.02},
            {"time": (NOW - timedelta(minutes=30)).timestamp(), "cpu": 0.04},
        ]
        avg = average_cpu_percent(rrd, window_hours=2, now=NOW)
        assert avg is not None
        assert abs(avg - 3.0) < 1e-6

    def test_empty_rrd(self) -> None:
        assert average_cpu_percent([], window_hours=2, now=NOW) is None

    def test_points_without_cpu_ignored(self) -> None:
        rrd = [
            {"time": (NOW - timedelta(minutes=10)).timestamp()},
            {"time": (NOW - timedelta(minutes=5)).timestamp(), "cpu": None},
        ]
        assert average_cpu_percent(rrd, window_hours=2, now=NOW) is None


class TestDecideIdleAction:
    THRESHOLD = 1.0
    NOTIFY_HOURS = 12
    GRACE_HOURS = 24
    WINDOW_HOURS = 48

    def _idle(
        self,
        *,
        avg: float | None,
        idle_since: datetime | None = None,
        notified: datetime | None = None,
        now: datetime = NOW,
        uptime: int | None = None,
        window: int = WINDOW_HOURS,
    ) -> IdleAction:
        return decide_idle_action(
            avg_cpu=avg,
            idle_since=idle_since,
            idle_notified_at=notified,
            now=now,
            threshold_percent=self.THRESHOLD,
            notify_after_hours=self.NOTIFY_HOURS,
            grace_hours=self.GRACE_HOURS,
            window_hours=window,
            uptime_seconds=uptime,
        )

    # ── 通知延遲 ─────────────────────────────────────────────────────────

    def test_notify_after_elapsed_notifies_once(self) -> None:
        assert (
            self._idle(avg=0.5, idle_since=NOW - timedelta(hours=13))
            is IdleAction.notify
        )
        # 已通知過就等寬限期，不重複寄
        assert (
            self._idle(
                avg=0.5,
                idle_since=NOW - timedelta(hours=13),
                notified=NOW - timedelta(hours=1),
            )
            is IdleAction.none
        )

    def test_before_notify_after_stays_silent(self) -> None:
        assert (
            self._idle(avg=0.5, idle_since=NOW - timedelta(hours=11))
            is IdleAction.none
        )

    def test_grace_elapsed_without_notification_still_stops(self) -> None:
        # 掃描漏拍導致沒寄過通知：寬限期滿仍關機（關機信本身就是通知）
        assert (
            self._idle(avg=0.5, idle_since=NOW - timedelta(hours=25))
            is IdleAction.stop
        )

    def test_active_after_notification_clears(self) -> None:
        assert (
            self._idle(
                avg=5.0,
                idle_since=NOW - timedelta(hours=13),
                notified=NOW - timedelta(hours=1),
            )
            is IdleAction.clear
        )

    # ── uptime 規則 ──────────────────────────────────────────────────────

    def test_rebooted_since_mark_clears(self) -> None:
        # 標記 30 小時前、但本次只開機 1 小時 → 曾重開機，清除舊標記
        assert (
            self._idle(avg=0.5, idle_since=NOW - timedelta(hours=30), uptime=3600)
            is IdleAction.clear
        )

    def test_rebooted_since_mark_clears_even_without_data(self) -> None:
        assert (
            self._idle(avg=None, idle_since=NOW - timedelta(hours=30), uptime=600)
            is IdleAction.clear
        )

    def test_marked_not_rebooted_grace_elapsed_stops(self) -> None:
        assert (
            self._idle(
                avg=0.5,
                idle_since=NOW - timedelta(hours=25),
                uptime=100 * 3600,
            )
            is IdleAction.stop
        )

    def test_uptime_shorter_than_window_skips(self) -> None:
        # 開機未滿觀察視窗：平均只代表短暫開機時間，不標記也不清除
        assert self._idle(avg=0.5, uptime=47 * 3600) is IdleAction.none
        assert (
            self._idle(avg=0.5, idle_since=NOW - timedelta(hours=2), uptime=47 * 3600)
            is IdleAction.none
        )

    def test_uptime_covers_window_marks(self) -> None:
        assert self._idle(avg=0.5, uptime=48 * 3600) is IdleAction.mark

    def test_unknown_uptime_keeps_cpu_only_rule(self) -> None:
        assert self._idle(avg=0.5, uptime=None) is IdleAction.mark

    # ── CPU 規則（uptime 未知）────────────────────────────────────────────

    def test_below_threshold_first_time(self) -> None:
        assert self._idle(avg=0.5) is IdleAction.mark

    def test_marked_within_grace(self) -> None:
        assert (
            self._idle(avg=0.5, idle_since=NOW - timedelta(hours=2))
            is IdleAction.none
        )

    def test_marked_grace_elapsed(self) -> None:
        assert (
            self._idle(avg=0.5, idle_since=NOW - timedelta(hours=25))
            is IdleAction.stop
        )

    def test_active_again_clears(self) -> None:
        assert (
            self._idle(avg=5.0, idle_since=NOW - timedelta(hours=2))
            is IdleAction.clear
        )

    def test_active_not_marked(self) -> None:
        assert self._idle(avg=5.0) is IdleAction.none

    def test_no_data(self) -> None:
        assert self._idle(avg=None) is IdleAction.none
        assert (
            self._idle(avg=None, idle_since=NOW - timedelta(hours=30))
            is IdleAction.none
        )
