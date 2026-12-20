"""app/utils 純函式的不變量：TOTP、密碼重設 token、CSV、hostname、嚴格 YAML、圖片類型、時間。"""

import base64
import string
import unicodedata
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit

import jwt
import pytest
import yaml
from hypothesis import example, given, settings
from hypothesis import strategies as st

from app.core import security
from app.core.config import settings as app_settings
from app.utils import csv as csv_util
from app.utils import hostname as hn
from app.utils import image_type, strict_yaml, timeutil, totp
from app.utils import token as tk

# ── TOTP ──────────────────────────────────────────────────────────────────

secrets_b32 = st.binary(min_size=10, max_size=32).map(
    lambda raw: base64.b32encode(raw).decode("ascii").rstrip("=")
)
# 實際的時間（2001 年以後）；step 從 0 起算，視窗往前一格在 epoch 附近會變成負數
instants = st.floats(1_000_000_000, 4_000_000_000, allow_nan=False)
step_offsets = st.integers(-4, 4)


@given(secret=secrets_b32, now=instants)
def test_current_code_is_accepted_at_its_own_step(secret: str, now: float) -> None:
    """當下的驗證碼一定通過，回傳的 step 落在視窗內且它的碼就是輸入的碼。"""
    code = totp.totp_code(secret, now)
    step = totp.current_step(now)
    matched = totp.verify_totp(secret, code, now=now)
    assert matched is not None
    assert step <= matched <= step + totp.TOTP_WINDOW
    assert totp.hotp_code(secret, matched) == code


@given(secret=secrets_b32, now=instants, offset=step_offsets)
def test_codes_outside_the_window_are_rejected(secret: str, now: float, offset: int) -> None:
    """前後一個時間窗內的碼通過；更遠的碼不通過（除非剛好和視窗內某個碼相同）。"""
    step = totp.current_step(now)
    code = totp.hotp_code(secret, step + offset)
    window_codes = {
        totp.hotp_code(secret, step + o)
        for o in range(-totp.TOTP_WINDOW, totp.TOTP_WINDOW + 1)
    }
    matched = totp.verify_totp(secret, code, now=now)
    if abs(offset) <= totp.TOTP_WINDOW:
        assert matched is not None and matched >= step + offset
    else:
        assert (matched is None) == (code not in window_codes)


@given(secret=secrets_b32, now=instants)
def test_a_used_code_cannot_be_replayed(secret: str, now: float) -> None:
    """用過的 step（或更早的）一律拒絕；上次用的是更早的 step 時照常通過。"""
    code = totp.totp_code(secret, now)
    matched = totp.verify_totp(secret, code, now=now)
    assert matched is not None
    assert totp.verify_totp(secret, code, now=now, last_used_step=matched) is None
    assert totp.verify_totp(secret, code, now=now, last_used_step=matched + 5) is None
    assert totp.verify_totp(secret, code, now=now, last_used_step=matched - 1) == matched


@given(secret=secrets_b32, now=instants, code=st.text(max_size=20))
def test_any_typed_code_is_handled_without_errors(secret: str, now: float, code: str) -> None:
    """使用者輸入什麼都不會讓驗證拋例外；正規化後只剩 ASCII 數字。

    Regression: c8abfb2b ``normalize_code`` 原本用 ``str.isdigit``，全形「１」、
    上標「²」也被留下來，``hmac.compare_digest`` 對非 ASCII 字串直接拋
    TypeError（500）。
    """
    normalized = totp.normalize_code(code)
    assert set(normalized) <= set(string.digits)
    assert normalized == "".join(ch for ch in code if ch in string.digits)
    result = totp.verify_totp(secret, code, now=now)
    assert result is None or isinstance(result, int)


@given(secret=secrets_b32, now=instants, data=st.data())
def test_spaces_and_dashes_in_the_code_do_not_matter(
    secret: str, now: float, data: st.DataObject
) -> None:
    """App 顯示的 ``123 456``、``123-456`` 和 ``123456`` 驗證結果相同；全形數字不算數。"""
    code = totp.totp_code(secret, now)
    separators = data.draw(
        st.lists(st.sampled_from(["", " ", "-", "  ", "\t"]), min_size=7, max_size=7)
    )
    decorated = "".join(sep + ch for sep, ch in zip(separators[:-1], code, strict=True))
    decorated += separators[-1]
    expected = totp.verify_totp(secret, code, now=now)
    assert totp.verify_totp(secret, decorated, now=now) == expected
    fullwidth = "".join(chr(ord(ch) + 0xFEE0) for ch in code)
    assert totp.verify_totp(secret, fullwidth, now=now) is None


@given(secret=secrets_b32, counter=st.integers(0, 2**63 - 1), data=st.data())
def test_hotp_is_six_digits_and_ignores_secret_formatting(
    secret: str, counter: int, data: st.DataObject
) -> None:
    """HOTP 一律 6 位 ASCII 數字；金鑰大小寫、空白、前後空白不影響結果。"""
    code = totp.hotp_code(secret, counter)
    assert len(code) == totp.TOTP_DIGITS
    assert set(code) <= set(string.digits)
    spaces = data.draw(st.lists(st.sampled_from(["", " "]), min_size=len(secret), max_size=len(secret)))
    messy = "  " + "".join(s + c.lower() for s, c in zip(spaces, secret, strict=True)) + " "
    assert totp.hotp_code(messy, counter) == code


@given(earlier=instants, later=instants)
def test_time_steps_are_monotone_thirty_second_buckets(earlier: float, later: float) -> None:
    """step 隨時間不減，且 step×30 ≤ 時間 < (step+1)×30。"""
    if earlier > later:
        earlier, later = later, earlier
    assert totp.current_step(earlier) <= totp.current_step(later)
    step = totp.current_step(later)
    assert step * totp.TOTP_PERIOD_SECONDS <= later < (step + 1) * totp.TOTP_PERIOD_SECONDS


def test_generated_secrets_are_160_bit_base32() -> None:
    """產生的金鑰是 32 個 Base32 字元（20 bytes），沒有 padding。"""
    for _ in range(300):
        secret = totp.generate_secret()
        assert len(secret) == 32
        assert set(secret) <= set(string.ascii_uppercase + "234567")
        assert len(totp._decode_secret(secret)) == 20


printable = st.text(
    alphabet=st.characters(exclude_categories=("Cs",)), min_size=1, max_size=30
)


@given(secret=secrets_b32, account=printable, issuer=printable)
def test_otpauth_uri_round_trips_account_and_issuer(secret: str, account: str, issuer: str) -> None:
    """otpauth URI 解析回來的帳號、發行者、金鑰與參數都和輸入相同（任何字元都正確跳脫）。"""
    uri = totp.build_otpauth_uri(secret, account=account, issuer=issuer)
    parts = urlsplit(uri)
    assert parts.scheme == "otpauth"
    assert parts.netloc == "totp"
    assert unquote(parts.path[1:]) == f"{issuer}:{account}"
    query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    assert query == {
        "secret": [secret],
        "issuer": [issuer],
        "algorithm": ["SHA1"],
        "digits": [str(totp.TOTP_DIGITS)],
        "period": [str(totp.TOTP_PERIOD_SECONDS)],
    }


# ── 密碼重設 token ────────────────────────────────────────────────────────

emails = st.text(max_size=40) | st.emails()
versions = st.integers(0, 2**40)


@settings(max_examples=60)
@given(email=emails, version=versions)
def test_reset_token_round_trips_email_and_version(email: str, version: int) -> None:
    """產生的重設 token 解得回同一個 email 與 token_version。"""
    token = tk.generate_password_reset_token(email, token_version=version)
    assert tk.decode_password_reset_token(token) == (email, version)


@settings(max_examples=60)
@given(subject=st.text(min_size=1, max_size=40), version=versions, refresh=st.booleans())
def test_login_tokens_are_never_accepted_as_reset_tokens(
    subject: str, version: int, refresh: bool
) -> None:
    """同一把金鑰簽的 access／refresh token 不能拿來重設密碼。

    Regression: 3324ccdc 重設 token 原本沒有 ``type`` claim，驗證時也不看用途，
    登入拿到的 access token 可以直接當重設連結用。
    """
    create = security.create_refresh_token if refresh else security.create_access_token
    token = create(subject, timedelta(minutes=5), token_version=version)
    assert tk.decode_password_reset_token(token) is None


@settings(max_examples=60)
@given(email=emails, version=versions, data=st.data())
def test_tampered_reset_tokens_never_change_identity(
    email: str, version: int, data: st.DataObject
) -> None:
    """改動 token 的任何一個字元，結果不是 None 就是原本的 (email, 版本)，不會變成別人。

    （base64url 最後一個字元有沒用到的位元，改那幾個位元解碼結果不變，所以
    不能要求一律 None。）
    """
    token = tk.generate_password_reset_token(email, token_version=version)
    # token 長度隨簽發時間變動，不能拿它當產生器的上限（否則 Hypothesis 重播時抽法不一致）
    index = data.draw(st.integers(0, 10**6)) % len(token)
    replacement = data.draw(
        st.sampled_from(string.ascii_letters + string.digits + "-_.").filter(
            lambda ch: ch != token[index]
        )
    )
    tampered = token[:index] + replacement + token[index + 1 :]
    assert tk.decode_password_reset_token(tampered) in (None, (email, version))


@given(text=st.text(max_size=200))
def test_garbage_is_rejected_without_errors(text: str) -> None:
    """任意字串都回 None，不拋例外。"""
    assert tk.decode_password_reset_token(text) is None


@settings(max_examples=40)
@given(
    email=emails,
    version=versions,
    key=st.text(alphabet=st.characters(exclude_categories=("Cs",)), min_size=1, max_size=40),
)
def test_tokens_signed_with_another_key_are_rejected(email: str, version: int, key: str) -> None:
    """不是用 SECRET_KEY 簽的重設 token 一律不收。"""
    if key == app_settings.SECRET_KEY:
        return
    payload = {
        "exp": datetime.now(UTC) + timedelta(hours=1),
        "sub": email,
        "type": "reset",
        "ver": version,
    }
    forged = jwt.encode(payload, key, algorithm=security.ALGORITHM)
    assert tk.decode_password_reset_token(forged) is None


claim_values = st.none() | st.booleans() | st.integers() | st.text(max_size=8) | st.lists(st.integers(), max_size=2)


@example(claims={})
@settings(max_examples=60)
@given(
    claims=st.dictionaries(
        st.sampled_from(["sub", "ver", "nbf", "jti", "extra"]), claim_values, max_size=4
    )
)
def test_reset_decoder_never_raises_on_signed_payloads(claims: dict) -> None:
    """用正確金鑰簽、type=reset 的 token，不論其他 claim 長怎樣，只回 None 或 (str, int)。

    ``decode_password_reset_token`` 的說明：「無效時回傳 None」。少了 ``sub`` 的
    token 卻在 ``decoded_token["sub"]`` 拋 KeyError（500）。只有拿到 SECRET_KEY
    才簽得出這種 token，屬於健壯性問題而不是可被利用的漏洞。
    """
    payload = {"exp": datetime.now(UTC) + timedelta(hours=1), "type": "reset", **claims}
    token = jwt.encode(payload, app_settings.SECRET_KEY, algorithm=security.ALGORITHM)
    result = tk.decode_password_reset_token(token)
    assert result is None or (isinstance(result[0], str) and isinstance(result[1], int))


# ── CSV ───────────────────────────────────────────────────────────────────

cells = st.none() | st.text(max_size=20) | st.builds(
    lambda pad, prefix, rest: pad + prefix + rest,
    st.text(alphabet=" ", max_size=3),
    st.sampled_from(csv_util.CSV_FORMULA_PREFIXES),
    st.text(max_size=10),
)


@given(value=cells)
def test_csv_cells_never_start_a_formula(value: str | None) -> None:
    """輸出的儲存格（忽略前導空白）不會以公式字元開頭；只會在前面加一個單引號。"""
    out = csv_util.csv_safe(value)
    assert not out.lstrip(" ").startswith(csv_util.CSV_FORMULA_PREFIXES)
    if not value:
        assert out == ""
    else:
        assert out in (value, "'" + value)
        risky = value.lstrip(" ").startswith(csv_util.CSV_FORMULA_PREFIXES)
        assert (out != value) == risky


@given(value=cells)
def test_csv_escaping_is_idempotent(value: str | None) -> None:
    """跳脫過的值再跳脫一次不變（重複匯出不會一直疊單引號）。"""
    once = csv_util.csv_safe(value)
    assert csv_util.csv_safe(once) == once


# ── hostname ──────────────────────────────────────────────────────────────

label_chars = st.characters(categories=("L", "N")) | st.sampled_from(string.ascii_lowercase)
labels = st.builds(
    lambda head, middle, tail: head + middle + tail,
    label_chars.map(str),
    st.text(alphabet=label_chars | st.just("-"), max_size=30),
    st.just("") | label_chars.map(str),
).filter(lambda label: not label.endswith("-"))


def _ascii_ace_lookalike(label: str) -> bool:
    return label.isascii() and label.lower().startswith("xn--")


@given(label=labels)
def test_hostname_validation_agrees_with_punycode_conversion(label: str) -> None:
    """單一 label：通過驗證 ⇔ 轉得成 Punycode；轉出來是 ASCII、不超過 63 字。"""
    try:
        hn.validate_unicode_hostname(label)
        valid = True
    except ValueError:
        valid = False
    try:
        encoded = hn.to_punycode_hostname(label)
        converted = True
    except ValueError:
        converted = False
    assert valid == converted
    if converted:
        assert encoded.isascii()
        assert len(encoded) <= 63


@given(parts=st.lists(labels, min_size=1, max_size=4))
def test_punycode_round_trips_unicode_hostnames(parts: list[str]) -> None:
    """Unicode hostname 轉成 Punycode 再轉回來和原本一樣；純 ASCII 的不變。"""
    hostname = ".".join(parts)
    try:
        encoded = hn.to_punycode_hostname(hostname)
    except ValueError:
        return  # 太長，轉換拒絕
    assert encoded.isascii()
    assert len(encoded) <= 253
    assert all(0 < len(label) <= 63 for label in encoded.split("."))
    if hostname.isascii():
        assert encoded == hostname
    if not any(_ascii_ace_lookalike(p) for p in parts):
        assert hn.from_punycode_hostname(encoded) == hostname


@given(text=st.text(max_size=60) | st.lists(st.text(alphabet=string.ascii_letters + string.digits + "-", max_size=12), max_size=4).map(lambda ls: ".".join("xn--" + x for x in ls)))
def test_punycode_display_never_raises_and_keeps_label_count(text: str) -> None:
    """轉回 Unicode 顯示時任何輸入都不拋例外，label 數量不變。"""
    shown = hn.from_punycode_hostname(text)
    assert shown.count(".") == text.count(".")


@given(text=st.text(max_size=20))
def test_hostname_validation_only_raises_value_error(text: str) -> None:
    """驗證只會通過或拋 ValueError；通過的只含字母、數字、連字號。"""
    try:
        assert hn.validate_unicode_hostname(text) == text
    except ValueError:
        return
    assert text and not text.startswith("-") and not text.endswith("-")
    assert all(
        ch == "-" or unicodedata.category(ch)[0] in "LN" for ch in text
    )


# ── 嚴格 YAML ─────────────────────────────────────────────────────────────

# 控制字元、行／段分隔字元在 PyYAML 讀回來會變成別的字（兩個不同的鍵可能讀成同一個），
# 那是 PyYAML 的行為；這裡只產生人會寫進設定檔的字元
yaml_text = st.text(
    alphabet=st.characters(exclude_categories=("Cs", "Cc", "Zl", "Zp", "Cf")), max_size=12
)
yaml_scalars = (
    st.none()
    | st.booleans()
    | st.integers(-(10**12), 10**12)
    | st.floats(allow_nan=False, allow_infinity=False, width=32)
    | yaml_text
)
yaml_docs = st.recursive(
    yaml_scalars,
    lambda inner: st.lists(inner, max_size=4)
    | st.dictionaries(yaml_text, inner, max_size=4),
    max_leaves=12,
)


@given(doc=yaml_docs)
def test_strict_loader_agrees_with_safe_load_without_duplicates(doc: object) -> None:
    """沒有重複鍵的文件，嚴格載入的結果和 ``yaml.safe_load`` 完全相同。

    （不比對原本的資料：PyYAML 自己在 allow_unicode 時會把 ``\\x85`` 之類的換行字元
    讀成空白，那是 PyYAML 的行為，不是嚴格載入器的。）
    """
    text = yaml.safe_dump(doc, allow_unicode=True)
    assert strict_yaml.load_unique_yaml(text) == yaml.safe_load(text)


@given(
    mapping=st.dictionaries(yaml_text, yaml_scalars, min_size=1, max_size=5),
    data=st.data(),
    nested=st.booleans(),
)
def test_duplicate_keys_are_rejected_at_any_depth(
    mapping: dict, data: st.DataObject, nested: bool
) -> None:
    """同一個 mapping 裡同一個鍵寫兩次一定報錯（巢狀的也一樣），不默默用後面的。"""
    key = data.draw(st.sampled_from(sorted(mapping)))
    duplicate_line = yaml.safe_dump({key: "again"}, allow_unicode=True, width=10**6)
    body = yaml.safe_dump(mapping, allow_unicode=True, width=10**6) + duplicate_line
    if nested:
        # 用 split("\n")：splitlines 也會在 \x85、\u2028 這類字元切開，弄壞縮排
        body = "outer:\n" + "".join("  " + line + "\n" for line in body.split("\n") if line)
    assert yaml.safe_load(body) is not None  # safe_load 會默默接受
    with pytest.raises(strict_yaml.DuplicateYamlKeyError):
        strict_yaml.load_unique_yaml(body)


@given(key=st.lists(st.integers(0, 9), min_size=1, max_size=3) | st.dictionaries(st.sampled_from("abc"), st.integers(0, 9), min_size=1, max_size=2))
def test_non_scalar_keys_raise_the_documented_error(key: object) -> None:
    """mapping 的鍵是序列或 mapping 時拋 DuplicateYamlKeyError（ValueError），不是 TypeError。"""
    text = "? " + yaml.safe_dump(key, default_flow_style=True).strip() + "\n: value\n"
    with pytest.raises(strict_yaml.DuplicateYamlKeyError):
        strict_yaml.load_unique_yaml(text)


@given(text=st.text(alphabet="ab1:- \n[]{},?'\"#!.<|>", max_size=40))
def test_strict_loader_is_never_more_lenient_than_safe_load(text: str) -> None:
    """任意文字：safe_load 失敗時嚴格載入也失敗；safe_load 成功時結果相同或因重複鍵報錯。"""
    try:
        expected = yaml.safe_load(text)
    except yaml.YAMLError:
        with pytest.raises((yaml.YAMLError, ValueError)):
            strict_yaml.load_unique_yaml(text)
        return
    try:
        got = strict_yaml.load_unique_yaml(text)
    except strict_yaml.DuplicateYamlKeyError:
        return
    assert got == expected


# ── 圖片類型 ──────────────────────────────────────────────────────────────

SIGNATURES = {
    "image/png": [b"\x89PNG\r\n\x1a\n"],
    "image/jpeg": [b"\xff\xd8\xff"],
    "image/gif": [b"GIF87a", b"GIF89a"],
}


@given(kind=st.sampled_from(sorted(SIGNATURES)), data=st.data(), tail=st.binary(max_size=64))
def test_known_signatures_are_recognised_whatever_follows(
    kind: str, data: st.DataObject, tail: bytes
) -> None:
    """檔頭是 PNG／JPEG／GIF 簽章，後面接什麼都認得；類型都有對應的副檔名。"""
    signature = data.draw(st.sampled_from(SIGNATURES[kind]))
    assert image_type.sniff_image_content_type(signature + tail) == kind
    assert kind in image_type.IMAGE_EXTENSIONS


@given(size=st.binary(min_size=4, max_size=4), tail=st.binary(max_size=64))
def test_webp_is_recognised_by_its_riff_header(size: bytes, tail: bytes) -> None:
    """RIFF＋4 位元組長度＋WEBP 一律是 WebP，不管長度欄位寫什麼。"""
    assert image_type.sniff_image_content_type(b"RIFF" + size + b"WEBP" + tail) == "image/webp"


@given(data=st.binary(max_size=64), tail=st.binary(max_size=32))
def test_sniffing_is_total_and_only_looks_at_the_head(data: bytes, tail: bytes) -> None:
    """任何位元組都不拋例外，結果只有四種類型或 None；認出來的再接任何資料仍是同一類。"""
    kind = image_type.sniff_image_content_type(data)
    assert kind is None or kind in image_type.IMAGE_EXTENSIONS
    if kind is not None:
        assert image_type.sniff_image_content_type(data + tail) == kind


@given(kind=st.sampled_from(sorted(SIGNATURES)), data=st.data())
def test_truncated_signatures_are_not_images(kind: str, data: st.DataObject) -> None:
    """只有簽章的一部分（上傳被截斷）不算圖片。"""
    signature = data.draw(st.sampled_from(SIGNATURES[kind]))
    cut = data.draw(st.integers(0, len(signature) - 1))
    assert image_type.sniff_image_content_type(signature[:cut]) is None


@given(text=st.text(max_size=40))
def test_markup_is_never_taken_for_an_image(text: str) -> None:
    """以 ``<`` 開頭的文字（SVG／HTML）一律不是圖片。"""
    assert image_type.sniff_image_content_type(("<" + text).encode("utf-8", "surrogatepass")) is None


# ── 時間 ──────────────────────────────────────────────────────────────────

offsets = st.integers(-14 * 60, 14 * 60).map(lambda m: timezone(timedelta(minutes=m)))
naive = st.datetimes()
aware = st.datetimes(timezones=offsets)


@given(value=st.none() | naive | aware)
def test_normalize_datetime_is_idempotent_and_always_aware(value: datetime | None) -> None:
    """naive 視為 UTC（牆上時間不變）；aware 原樣回傳；再套一次結果不變。"""
    out = timeutil.normalize_datetime(value)
    if value is None:
        assert out is None
        return
    assert out is not None and out.tzinfo is not None
    if value.tzinfo is None:
        assert out.replace(tzinfo=None) == value
        assert out.utcoffset() == timedelta(0)
    else:
        assert out is value
    assert timeutil.normalize_datetime(out) is out
