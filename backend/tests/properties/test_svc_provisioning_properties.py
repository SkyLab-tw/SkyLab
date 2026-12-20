"""建機流程（``services/proxmox/provisioning_service``）裡純判斷的不變量。

主要是登入密碼在 plan 與 resources 之間怎麼保存：系統代發的密碼加密存回給擁有者看，
使用者自訂的只留雜湊；寫進機器了記成「已套用」，還沒寫進去的記成「待補設」。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.security import decrypt_value, encrypt_value
from app.services.proxmox import provisioning_service as ps
from app.utils import login_password as lp
from app.utils import sha512_crypt as sc

plain_passwords = st.text(
    alphabet=st.characters(exclude_categories=("Cs",), exclude_characters="\x00"),
    min_size=1,
    max_size=16,
)
# 雜湊本身怎麼算不是這裡的重點，用固定的一組合法雜湊即可（不必每個案例都算一次）
_SAMPLE_HASH = sc.sha512_crypt("Sample-pass1", "abcdefgh")
applied_flags = st.sampled_from([True, False, None])


@st.composite
def plans(draw: st.DrawFn) -> dict:
    """plan 裡會出現的四種密碼組合（見 request_password_plan）。"""
    shape = draw(st.sampled_from(["generated", "custom_hash", "custom_windows", "none"]))
    plan: dict = {
        "generated": {"password": draw(plain_passwords), "password_hash": None, "password_custom": False},
        "custom_hash": {"password": None, "password_hash": _SAMPLE_HASH, "password_custom": True},
        "custom_windows": {"password": draw(plain_passwords), "password_hash": None, "password_custom": True},
        "none": {"password": None, "password_hash": None, "password_custom": draw(st.booleans())},
    }[shape]  # fmt: skip
    applied = draw(applied_flags)
    if applied is not None:
        plan["login_password_applied"] = applied
    return plan


def _outputs(plan: dict) -> dict[str, str | None]:
    return {
        "applied_encrypted": ps.applied_login_password_encrypted(plan),
        "pending_encrypted": ps.pending_login_password_encrypted(plan),
        "applied_hash": ps.applied_login_password_hash(plan),
        "pending_hash": ps.pending_login_password_hash(plan),
    }


@settings(max_examples=80)
@given(plan=plans())
def test_a_login_password_lands_in_exactly_one_place(plan: dict) -> None:
    """有密碼的 plan，建完後密碼剛好記在一個欄位：代發的進加密欄、自訂的進雜湊欄，
    寫進機器了是「已套用」、還沒寫進去是「待補設」；沒有密碼就哪裡都不記。

    Regression: 539b9d1c 有排程的班級 LXC 建立時是關機的，代發的密碼只能等開機後
    ``pct exec`` 才寫得進去，原本直接丟掉：整班沿用母範本的密碼、憑證卡片寫「未記錄」。
    """
    out = _outputs(plan)
    has_password = bool(plan["password"] or plan["password_hash"])
    filled = [name for name, value in out.items() if value is not None]
    if not has_password:
        assert filled == []
        return
    assert len(filled) == 1
    applied = bool(plan.get("login_password_applied"))
    custom = plan["password_custom"]
    assert filled[0] == ("applied" if applied else "pending") + (
        "_hash" if custom else "_encrypted"
    )


@settings(max_examples=60)
@given(plan=plans())
def test_custom_passwords_are_never_kept_recoverable(plan: dict) -> None:
    """使用者自訂的密碼（含 Windows 的明文）絕不加密存回；留下的雜湊驗得過原密碼。

    Regression: 7684c4c8 Windows 只收明文，建機前加密暫存在申請單，建完不得留在
    resources；其餘自訂密碼一律只存 SHA-512 crypt 雜湊。
    """
    out = _outputs(plan)
    if plan["password_custom"]:
        assert out["applied_encrypted"] is None and out["pending_encrypted"] is None
        stored = out["applied_hash"] or out["pending_hash"]
        if stored is not None:
            assert lp.is_login_password_hash(stored)
            if plan["password"]:
                salt = stored.split("$")[2]
                assert sc.sha512_crypt(plan["password"], salt) == stored
    else:
        assert out["applied_hash"] is None and out["pending_hash"] is None
        stored = out["applied_encrypted"] or out["pending_encrypted"]
        if stored is not None:
            assert decrypt_value(stored) == plan["password"]


@settings(max_examples=60)
@given(
    password=st.one_of(st.none(), plain_passwords),
    password_hash=st.one_of(st.none(), st.just(_SAMPLE_HASH)),
    request_kind=st.sampled_from(["quick_template", "course", "custom", "template", ""]),
    applied=st.booleans(),
)
def test_request_kind_decides_whether_a_password_is_shown_to_the_owner(
    password: str | None, password_hash: str | None, request_kind: str, applied: bool
) -> None:
    """只有快速練習與課程（系統代發）的密碼會加密存回給擁有者看；其餘申請單的密碼
    都是申請人自己填的，只留雜湊。申請單上的加密明文會原樣解回 plan。"""
    db_request = SimpleNamespace(
        password=encrypt_value(password) if password else None,
        password_hash=password_hash,
        request_kind=request_kind,
    )
    plan = ps.request_password_plan(db_request)
    assert plan["password"] == (password or None)
    assert plan["password_hash"] == password_hash
    generated = request_kind in {"quick_template", "course"}
    assert plan["password_custom"] == (not generated)
    plan["login_password_applied"] = applied
    out = _outputs(plan)
    if not generated:
        assert out["applied_encrypted"] is None and out["pending_encrypted"] is None


@given(maxdisk=st.one_of(st.none(), st.just(0), st.integers(1, 10 * 1024**4)))
def test_template_disk_size_rounds_up_to_whole_gib(maxdisk: int | None) -> None:
    """範本磁碟換算成 GB 無條件進位（克隆出來的磁碟不能比範本小）；缺值回 0。"""
    gb = ps._template_disk_gb({"maxdisk": maxdisk})
    if not maxdisk:
        assert gb == 0
        return
    assert gb * 1024**3 >= maxdisk > (gb - 1) * 1024**3


PVE_OSTYPES = {
    "wxp": True, "w2k": True, "w2k3": True, "w2k8": True, "wvista": True,
    "win7": True, "win8": True, "win10": True, "win11": True,
    "l24": False, "l26": False, "solaris": False, "other": False,
}  # fmt: skip


@pytest.mark.parametrize(("ostype", "windows"), sorted(PVE_OSTYPES.items()))
def test_windows_ostype_matches_the_pve_list(ostype: str, windows: bool) -> None:
    """PVE 的每一種 ostype 都分得對：Windows 系列是 Windows，其餘不是。"""
    assert ps._is_windows_ostype(ostype) is windows


@given(ostype=st.one_of(st.none(), st.just(""), st.text(max_size=8)))
def test_windows_ostype_is_total(ostype: str | None) -> None:
    """任何值都回 bool，不拋例外；空值不是 Windows。"""
    result = ps._is_windows_ostype(ostype)
    assert isinstance(result, bool)
    if not ostype:
        assert result is False


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
offsets = st.integers(-3 * 86400, 3 * 86400).map(lambda s: NOW + timedelta(seconds=s))


@given(
    start=st.one_of(st.none(), offsets),
    end=st.one_of(st.none(), offsets),
    naive=st.booleans(),
)
def test_should_start_now_respects_the_window(
    start: datetime | None, end: datetime | None, naive: bool
) -> None:
    """有開始時間時：時段已開始且還沒結束才立刻建；沒有時區的時間當 UTC。"""
    def strip(value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=None) if (value and naive) else value

    request = SimpleNamespace(start_at=strip(start), end_at=strip(end))
    with mock.patch.object(ps, "_utc_now", return_value=NOW):
        result = ps.should_start_now(request)
    if start is None:
        assert result is True
    elif end is not None and end <= NOW:
        assert result is False
    else:
        assert result == (start <= NOW)
