"""申請佔用容量的時段。

沒有結束時間（無期限）的申請從開始時間起一直佔著容量。容量計算都是「某個
時段內放不放得下」，所以需要一個迄點：用開始時間往後 ``OPEN_ENDED_WINDOW_DAYS``
天，和申請時段的長度上限（``vm_request_availability_service.MAX_REQUEST_WINDOW_DAYS``）
同一個數字，比這更晚才開始的預約不存在。
"""

from datetime import datetime, timedelta

from app.utils.timeutil import normalize_datetime

OPEN_ENDED_WINDOW_DAYS = 3650


def open_ended_window_end(start_at: datetime) -> datetime:
    """無期限申請在時段計算裡用的迄點。"""
    return start_at + timedelta(days=OPEN_ENDED_WINDOW_DAYS)


def occupancy_window(
    start_at: datetime | None, end_at: datetime | None
) -> tuple[datetime | None, datetime | None]:
    """申請佔用容量的時段（naive 時間視為 UTC）。

    有開始、沒有結束的申請（無期限）迄點用 ``open_ended_window_end``：選點要看
    開始那一刻、以及之後每筆預約開始時都放得下，不能只看現在。連開始時間都
    沒有的回 ``(None, None)``，由呼叫端照現在的容量選點。
    """
    start = normalize_datetime(start_at)
    end = normalize_datetime(end_at)
    if start is not None and end is None:
        end = open_ended_window_end(start)
    return start, end
