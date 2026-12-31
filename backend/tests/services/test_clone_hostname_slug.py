"""克隆 hostname：範本名稱（自由文字）當預設值時必須轉成合法 DNS label。"""

from __future__ import annotations

import re

import pytest

from app.exceptions import BadRequestError
from app.services.template.clone_service import _build_hostnames
from app.utils.hostname import from_punycode_hostname, to_punycode_hostname

_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


def test_ascii_template_name_becomes_valid_label() -> None:
    [hostname] = _build_hostnames(None, "Ubuntu 22.04 Lab", 1)
    assert _LABEL.match(hostname)
    assert hostname == "ubuntu-22-04-lab"


def test_unicode_template_name_batch_gives_distinct_valid_labels() -> None:
    hostnames = _build_hostnames(None, "Web 開發環境", 3)
    assert len(set(hostnames)) == 3
    for hostname in hostnames:
        assert len(hostname) <= 63
        assert _LABEL.match(hostname), hostname
    # 只驗格式抓不到解不回來的 Punycode：序號要在 Unicode 形式先接好再編碼
    assert [from_punycode_hostname(h) for h in hostnames] == [
        "web-開發環境-01",
        "web-開發環境-02",
        "web-開發環境-03",
    ]


@pytest.mark.parametrize("count", [1, 2])
def test_long_template_name_is_truncated_to_label_limit(count: int) -> None:
    hostnames = _build_hostnames(None, "x" * 200, count)
    assert len(hostnames) == count
    for hostname in hostnames:
        assert len(hostname) <= 63
        assert _LABEL.match(hostname)


def test_long_unicode_template_name_fits_after_punycode() -> None:
    source = "資訊工程學系" * 20
    for count in (1, 5):
        for index, hostname in enumerate(
            _build_hostnames(None, source, count), start=1
        ):
            assert len(hostname) <= 63
            assert _LABEL.match(hostname), hostname
            decoded = from_punycode_hostname(hostname)
            # 截短後仍要解得回原名的前綴（不是保留 xn-- 原樣），批量時還要帶序號
            if count == 1:
                assert source.startswith(decoded), decoded
            else:
                assert decoded.endswith(f"-{index:02d}"), decoded
                assert source.startswith(decoded[:-3]), decoded


def test_template_name_without_usable_characters_falls_back_to_vm() -> None:
    assert _build_hostnames(None, "!!! ___ ???", 1) == ["vm"]
    assert _build_hostnames(None, "---", 2) == ["vm-01", "vm-02"]


def test_user_hostname_is_kept_and_batch_suffixes_first_label_only() -> None:
    assert _build_hostnames("my-lab", "ignored", 1) == ["my-lab"]
    # 序號加在第一段、網域段保留：PVE 只取第一段當機器內的主機名稱
    assert _build_hostnames("web.lab", "ignored", 3) == [
        "web-01.lab",
        "web-02.lab",
        "web-03.lab",
    ]
    dotted = "a" * 58 + ".bc"  # 第一欄 58 字元，接序號後仍在 63 內
    assert _build_hostnames(dotted, "ignored", 2) == [
        "a" * 58 + "-01.bc",
        "a" * 58 + "-02.bc",
    ]
    assert _build_hostnames(dotted, "ignored", 1) == [dotted]


def test_unencodable_hostname_is_bad_request() -> None:
    with pytest.raises(BadRequestError):
        _build_hostnames("a..b", "ignored", 1)


def test_chinese_batch_hostnames_round_trip_through_punycode() -> None:
    # 序號要在 Unicode 形式先接好再編碼，否則解碼會壞掉（xn--…-01）
    hostnames = _build_hostnames("資料庫", "ignored", 2)
    assert [from_punycode_hostname(h) for h in hostnames] == [
        "資料庫-01",
        "資料庫-02",
    ]
    for hostname in hostnames:
        assert len(hostname) <= 63


def test_chinese_template_name_batch_round_trips() -> None:
    hostnames = _build_hostnames(None, "資料庫", 2)
    assert [from_punycode_hostname(h) for h in hostnames] == [
        "資料庫-01",
        "資料庫-02",
    ]


def test_chinese_dotted_hostname_suffixes_first_label_and_round_trips() -> None:
    hostnames = _build_hostnames("資料庫.lab", "ignored", 2)
    assert [from_punycode_hostname(h) for h in hostnames] == [
        "資料庫-01.lab",
        "資料庫-02.lab",
    ]


def test_long_chinese_first_label_is_truncated_before_encoding() -> None:
    hostnames = _build_hostnames("資" * 30 + ".lab", "ignored", 2)
    for hostname, suffix in zip(hostnames, ("-01", "-02"), strict=True):
        first_label, domain = hostname.split(".", 1)
        assert domain == "lab"
        assert len(first_label) <= 63
        assert from_punycode_hostname(hostname).endswith(f"{suffix}.lab")


def test_ace_first_label_batch_decodes_before_suffix() -> None:
    # 使用者給的第一段已是 ACE 形式：要先轉回 Unicode 再接序號，
    # 否則序號會接在編碼段後面，解不回來、名稱也會被截壞。
    ace = to_punycode_hostname("資料庫")
    assert ace.startswith("xn--")
    hostnames = _build_hostnames(ace, "ignored", 2)
    assert [from_punycode_hostname(h) for h in hostnames] == [
        "資料庫-01",
        "資料庫-02",
    ]
    for hostname in hostnames:
        assert len(hostname) <= 63


def test_ace_dotted_hostname_suffixes_first_label_and_round_trips() -> None:
    ace = to_punycode_hostname("資料庫") + ".lab"
    hostnames = _build_hostnames(ace, "ignored", 2)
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
