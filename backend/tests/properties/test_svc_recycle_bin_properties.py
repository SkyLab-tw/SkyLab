"""資源回收桶保留期計算（``services/recycle_bin/core``）的不變量。

排程清除用 ``trashed_at <= expiry_cutoff(now)``（見 ``rows.py``／``handlers/accounts.py``），
畫面與 API 顯示的是 ``TrashEntry.expires_at``；兩條路徑對「過期了沒」必須一致。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

from hypothesis import given
from hypothesis import strategies as st

from app.services.recycle_bin import core

# 遠離 datetime 的上下限，加減 30 天不會溢位
naive_times = st.datetimes(
    min_value=datetime(2000, 1, 1), max_value=datetime(2200, 1, 1)
)
offsets = st.integers(-14 * 60, 14 * 60).map(lambda m: timezone(timedelta(minutes=m)))
aware_times = st.builds(lambda dt, tz: dt.replace(tzinfo=tz), naive_times, offsets)


def _entry(trashed_at: datetime) -> core.TrashEntry:
    return core.TrashEntry(
        kind=core.TrashKind.resource,
        item_id="101",
        name="vm",
        trashed_at=trashed_at,
        trashed_by_id=None,
    )


@given(trashed_at=aware_times, now=aware_times)
def test_purge_cutoff_agrees_with_the_displayed_expiry(
    trashed_at: datetime, now: datetime
) -> None:
    """排程判定「過期」（早於截止點）與畫面上的到期時間已到，對任何時間都一致。"""
    purged = trashed_at <= core.expiry_cutoff(now)
    assert purged == (_entry(trashed_at).expires_at <= now)
    assert purged == (core.expiry_of(trashed_at) <= now)


@given(
    trashed_at=aware_times,
    later=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=3650)),
)
def test_retention_is_exactly_the_fixed_number_of_days(
    trashed_at: datetime, later: timedelta
) -> None:
    """到期時間剛好是放進回收桶後 RETENTION_DAYS 天；越晚放進來越晚到期。"""
    assert core.expiry_of(trashed_at) - trashed_at == timedelta(days=core.RETENTION_DAYS)
    assert core.expiry_of(trashed_at + later) >= core.expiry_of(trashed_at)


@given(trashed_at=naive_times, now=aware_times)
def test_sqlite_naive_times_compare_as_utc(trashed_at: datetime, now: datetime) -> None:
    """SQLite 讀回的無時區時間經 ``aware`` 當成 UTC，牆上時間不變、可以與現在相比。"""
    fixed = core.aware(trashed_at)
    assert fixed.tzinfo is not None
    assert fixed.replace(tzinfo=None) == trashed_at
    assert fixed.utcoffset() == timedelta(0)
    assert core.aware(fixed) is fixed
    # 不會拋 TypeError（naive 與 aware 不能比較）
    assert (fixed <= core.expiry_cutoff(now)) in (True, False)


@given(value=aware_times)
def test_aware_leaves_zoned_times_alone(value: datetime) -> None:
    """已經帶時區的時間原封不動（不會被改成 UTC 的牆上時間）。"""
    assert core.aware(value) is value


@given(actor=st.one_of(st.none(), st.uuids()))
def test_mark_then_clear_round_trips(actor: uuid.UUID | None) -> None:
    """標進回收桶寫入現在時間與刪除者；拿掉標記後兩欄都清空。"""
    row = SimpleNamespace(trashed_at=None, trashed_by_id=None)
    before = datetime.now(UTC)
    stamped = core.mark_trashed(row, actor_id=actor)
    after = datetime.now(UTC)
    assert row.trashed_at == stamped
    assert before <= stamped <= after
    assert row.trashed_by_id == actor
    # 剛放進來的東西不會被當成過期
    assert not stamped <= core.expiry_cutoff(after)
    core.clear_trashed(row)
    assert (row.trashed_at, row.trashed_by_id) == (None, None)
