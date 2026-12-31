"""使用統計的 tz 查詢參數無效時要退回 UTC，不能讓端點變成 500。

pip 的 tzdata 套件裡 "Asia" 這類名稱是目錄，ZoneInfo 在 Windows 丟
PermissionError、在 Linux 丟 IsADirectoryError。CI 的 Linux 沒裝 pip tzdata，
直接呼叫 ZoneInfo("Asia") 只會走到 ZoneInfoNotFoundError，所以用 monkeypatch
模擬這兩種 OSError。

PostgreSQL 映像的系統時區檔與 Python 的 tzdata 來源不同：瀏覽器回傳的
舊名（例如 Asia/Calcutta）Python 認得，資料庫未必認得，送進
``timezone(name, ts)`` 會回「time zone ... not recognized」。因此
``_usage_timezone`` 在 PostgreSQL 上還要查 ``pg_timezone_names`` 確認，
不在清單就退回 UTC；查不到清單時例外要往上拋，不能假裝都認得。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timezone
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.services.llm_gateway import ai_gateway_service


class _FakeSession:
    """只實作 ``_usage_timezone``／``_pg_timezone_names`` 用到的 session 介面。"""

    def __init__(
        self,
        *,
        dialect_name: str = "sqlite",
        pg_names: Iterable[str] = (),
        pg_error: Exception | None = None,
    ) -> None:
        self._dialect_name = dialect_name
        self._pg_names = list(pg_names)
        self._pg_error = pg_error
        self.pg_queries = 0

    def get_bind(self) -> Any:
        return SimpleNamespace(dialect=SimpleNamespace(name=self._dialect_name))

    def exec(self, statement: Any) -> Any:
        self.pg_queries += 1
        if self._pg_error is not None:
            raise self._pg_error
        return SimpleNamespace(all=lambda: [(name,) for name in self._pg_names])


@pytest.fixture(autouse=True)
def _reset_pg_timezone_names_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_gateway_service, "_PG_TIMEZONE_NAMES_CACHE", None)


@pytest.mark.parametrize("error", [PermissionError, IsADirectoryError])
def test_directory_zone_name_falls_back_to_utc(
    monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    def fake_zoneinfo(key: str) -> ZoneInfo:
        raise error(13, "Permission denied", key)

    monkeypatch.setattr(ai_gateway_service, "ZoneInfo", fake_zoneinfo)

    assert (
        ai_gateway_service._usage_timezone(_FakeSession(), "Asia") is timezone.utc
    )


def test_invalid_and_missing_zone_names_fall_back_to_utc() -> None:
    session = _FakeSession()
    assert ai_gateway_service._usage_timezone(session, None) is timezone.utc
    assert ai_gateway_service._usage_timezone(session, "") is timezone.utc
    assert ai_gateway_service._usage_timezone(session, "Invalid/Zone") is timezone.utc
    assert ai_gateway_service._usage_timezone(session, "../etc/passwd") is timezone.utc
    # 無效名稱在載入 ZoneInfo 就擋下，不該去查 pg_timezone_names
    assert session.pg_queries == 0


def test_valid_zone_name_is_used() -> None:
    assert ai_gateway_service._usage_timezone(_FakeSession(), "UTC") == ZoneInfo("UTC")


def test_postgres_known_zone_name_is_used() -> None:
    session = _FakeSession(
        dialect_name="postgresql", pg_names=["UTC", "Asia/Taipei", "Asia/Kolkata"]
    )
    assert ai_gateway_service._usage_timezone(
        session, "Asia/Taipei"
    ) == ZoneInfo("Asia/Taipei")
    assert session.pg_queries == 1


def test_postgres_legacy_zone_name_falls_back_to_utc() -> None:
    # Python 的 tzdata 認得 Asia/Calcutta，但 PostgreSQL 的 pg_timezone_names
    # 只有現代名稱（Asia/Kolkata），送進 timezone() 會被拒絕 → 退回 UTC
    session = _FakeSession(
        dialect_name="postgresql", pg_names=["UTC", "Asia/Kolkata"]
    )
    assert (
        ai_gateway_service._usage_timezone(session, "Asia/Calcutta")
        is timezone.utc
    )
    # pg_queries == 1 證明真的走 pg_timezone_names 檢查，不是 ZoneInfo 載入失敗
    assert session.pg_queries == 1


def test_pg_timezone_names_are_cached() -> None:
    session = _FakeSession(dialect_name="postgresql", pg_names=["UTC"])
    assert ai_gateway_service._usage_timezone(session, "UTC") == ZoneInfo("UTC")
    assert ai_gateway_service._usage_timezone(session, "UTC") == ZoneInfo("UTC")
    assert session.pg_queries == 1


def test_pg_timezone_names_failure_propagates() -> None:
    # 查不到清單不能假裝都認得，例外要往上拋
    session = _FakeSession(dialect_name="postgresql", pg_error=RuntimeError("db down"))
    with pytest.raises(RuntimeError, match="db down"):
        ai_gateway_service._usage_timezone(session, "Asia/Taipei")
