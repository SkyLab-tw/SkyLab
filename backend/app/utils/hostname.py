import logging
import unicodedata
from typing import Annotated

from pydantic import AfterValidator

logger = logging.getLogger(__name__)


def _decode_ace_label(label: str) -> str | None:
    """解碼單一 ``xn--`` label；解不出合法的 Unicode 顯示名稱時回 ``None``。

    Python 的 punycode codec 會把代理字元、U+202E 等驗證器不准的字元
    解出來且不丟例外，所以解碼後還要再驗證：至少含一個非 ASCII 字元、
    可編成 UTF-8、只含字母／數字／連字號、不以連字號開頭或結尾，且重新
    編碼後和原 label 相同。任一項不合就回 ``None``，呼叫端保留原本的
    ``xn--`` 字串，避免解出的字串在回應序列化時丟錯。
    """
    try:
        decoded = label[4:].encode("ascii").decode("punycode")
    except Exception:
        return None
    if not decoded or decoded.startswith("-") or decoded.endswith("-"):
        return None
    if decoded.isascii():
        return None
    try:
        decoded.encode("utf-8")
    except UnicodeEncodeError:
        return None
    for ch in decoded:
        if ch == "-":
            continue
        cat = unicodedata.category(ch)
        if not (cat.startswith("L") or cat.startswith("N")):
            return None
    try:
        reencoded = "xn--" + decoded.encode("punycode").decode("ascii")
    except Exception:
        return None
    if reencoded.lower() != label.lower():
        return None
    return decoded


def validate_unicode_hostname(v: str) -> str:
    """驗證 hostname：允許 Unicode 字母/數字和連字符，並檢查 Punycode 編碼後長度。"""
    if not v:
        raise ValueError("Hostname cannot be empty")
    if v.startswith("-") or v.endswith("-"):
        raise ValueError("Hostname cannot start or end with a hyphen")
    for ch in v:
        if ch == "-":
            continue
        cat = unicodedata.category(ch)
        if not (cat.startswith("L") or cat.startswith("N")):
            raise ValueError(
                "Only Unicode letters, digits, and hyphens are allowed in hostname"
            )
    # 使用者直接填的 ASCII「xn--…」字串要真的能解出合法的顯示名稱，
    # 否則存進 PVE 後顯示時會解出代理字元等無法序列化的字串。
    if v.isascii() and v.lower().startswith("xn--") and _decode_ace_label(v) is None:
        raise ValueError(
            f"Hostname label {v!r} is not a valid Punycode (xn--) label"
        )
    # 檢查 Punycode 編碼後的長度是否仍在 DNS label 限制內（≤ 63 字元）
    try:
        encoded = v.encode("punycode").decode("ascii")
        # 如果包含非 ASCII 字元，實際 DNS label 會加上 "xn--" 前綴
        ace_label = v if v.isascii() else f"xn--{encoded}"
        if len(ace_label) > 63:
            raise ValueError(
                f"Hostname exceeds 63 characters after Punycode encoding "
                f"(encoded length: {len(ace_label)})"
            )
    except UnicodeError as e:
        raise ValueError(f"Hostname cannot be encoded as valid Punycode: {e}") from e
    return v


# resource / vm_request schema 共用的 hostname 欄位型別
UnicodeHostname = Annotated[str, AfterValidator(validate_unicode_hostname)]


def to_punycode_hostname(hostname: str) -> str:
    """將 Unicode hostname 轉換為 Punycode（ACE 格式）傳給 PVE。"""
    if not isinstance(hostname, str):
        logger.error(
            "Expected str for hostname, got %s: %r", type(hostname).__name__, hostname
        )
        raise TypeError(
            f"hostname must be str, got {type(hostname).__name__!r}: {hostname!r}"
        )

    result_labels = []
    for label in hostname.split("."):
        if not label:
            raise ValueError("Hostname labels must not be empty")
        try:
            label.encode("ascii")
            if label.lower().startswith("xn--") and _decode_ace_label(label) is None:
                raise ValueError(
                    f"Cannot encode hostname label '{label}' to Punycode: "
                    "invalid xn-- label"
                )
            ace = label
        except UnicodeEncodeError:
            try:
                ace = "xn--" + label.encode("punycode").decode("ascii")
            except Exception as exc:
                raise ValueError(
                    f"Cannot encode hostname label '{label}' to Punycode: {exc}"
                ) from exc

        if len(ace) > 63:
            raise ValueError(
                f"Encoded hostname label '{label}' exceeds 63 characters after Punycode conversion"
            )
        result_labels.append(ace)

    encoded_hostname = ".".join(result_labels)
    if len(encoded_hostname) > 253:
        raise ValueError(
            "Encoded hostname exceeds 253 characters after Punycode conversion"
        )
    return encoded_hostname


def from_punycode_hostname(hostname: str) -> str:
    """將 Punycode（xn--）hostname 轉回 Unicode 顯示；無法解碼的 label 原樣保留。"""
    result_labels = []
    for label in hostname.split("."):
        if label.lower().startswith("xn--"):
            decoded = _decode_ace_label(label)
            if decoded is None:
                logger.debug(
                    "Punycode decode rejected for label %s; keeping original", label
                )
                result_labels.append(label)
            else:
                result_labels.append(decoded)
        else:
            result_labels.append(label)
    return ".".join(result_labels)
