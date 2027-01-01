"""克隆 hostname：範本名稱（自由文字）當預設值時必須轉成合法 DNS label。"""

from __future__ import annotations

import re

import pytest

from app.exceptions import BadRequestError
from app.services.template.clone_service import _build_hostnames
from app.utils.hostname import from_punycode_hostname, to_punycode_hostname

_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


@pytest.mark.parametrize("count", [1, 2])
def test_long_template_name_is_truncated_to_label_limit(count: int) -> None:
    hostnames = _build_hostnames(None, "x" * 200, count)
    assert len(hostnames) == count
    for hostname in hostnames:
        assert len(hostname) <= 63
        assert _LABEL.match(hostname)


def test_template_name_without_usable_characters_falls_back_to_vm() -> None:
    assert _build_hostnames(None, "!!! ___ ???", 1) == ["vm"]
    assert _build_hostnames(None, "---", 2) == ["vm-01", "vm-02"]


def test_unencodable_hostname_is_bad_request() -> None:
    with pytest.raises(BadRequestError):
        _build_hostnames("a..b", "ignored", 1)


def test_chinese_dotted_hostname_suffixes_first_label_and_round_trips() -> None:
    hostnames = _build_hostnames("資料庫.lab", "ignored", 2)
    assert [from_punycode_hostname(h) for h in hostnames] == [
        "資料庫-01.lab",
        "資料庫-02.lab",
    ]


def test_long_ace_first_label_truncates_by_converted_ace_length() -> None:
    # 挑一個 ACE 形式剛好 ≤ 63、接上序號就超過的名稱：截短要照轉換後的
    # ACE 長度算（先轉回 Unicode 再截），不能直接砍 ACE 字串。
    name = ""
    for codepoint in range(0x4E00, 0x9FFF, 997):
        candidate = name + chr(codepoint)
        try:
            to_punycode_hostname(candidate)
        except ValueError:
            break  # candidate 本身已超過 63，name 是最後一個能編的
        name = candidate
    with pytest.raises(ValueError):
        to_punycode_hostname(name + "-01")  # 沒截短的話接序號會爆掉
    hostnames = _build_hostnames(to_punycode_hostname(name), "ignored", 2)
    for hostname, suffix in zip(hostnames, ("-01", "-02"), strict=True):
        assert len(hostname) <= 63
        decoded = from_punycode_hostname(hostname)
        assert decoded.endswith(suffix)
        assert name.startswith(decoded[: -len(suffix)])
        assert decoded != name + suffix  # 確實截短過
