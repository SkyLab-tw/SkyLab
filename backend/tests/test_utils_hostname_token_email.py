"""Coverage tests for app.utils.hostname, app.utils.token and app.utils.email."""

import email
import encodings.punycode
import logging
import smtplib
import ssl
from email.header import decode_header, make_header

import jwt
import pytest

from app.core import security
from app.core.config import settings
from app.core.request_context import RequestContext, set_request_context
from app.utils import email as email_utils
from app.utils import hostname as hostname_utils
from app.utils import token as token_utils

# ---------------------------------------------------------------------------
# hostname
# ---------------------------------------------------------------------------


def _boom_punycode(_text):
    raise UnicodeError("synthetic punycode failure")


def test_validate_unicode_hostname_rejects_long_ace_label() -> None:
    with pytest.raises(ValueError, match="exceeds 63 characters"):
        hostname_utils.validate_unicode_hostname("a" * 64)


def test_validate_unicode_hostname_wraps_punycode_error(monkeypatch) -> None:
    monkeypatch.setattr(encodings.punycode, "punycode_encode", _boom_punycode)
    with pytest.raises(ValueError, match="cannot be encoded as valid Punycode"):
        hostname_utils.validate_unicode_hostname("測試")


def test_to_punycode_hostname_rejects_non_str(caplog) -> None:
    with caplog.at_level(logging.ERROR, logger=hostname_utils.logger.name):
        with pytest.raises(TypeError, match="hostname must be str"):
            hostname_utils.to_punycode_hostname(123)  # type: ignore[arg-type]
    assert "Expected str for hostname" in caplog.text


def test_to_punycode_hostname_wraps_encode_error(monkeypatch) -> None:
    monkeypatch.setattr(encodings.punycode, "punycode_encode", _boom_punycode)
    with pytest.raises(ValueError, match="Cannot encode hostname label"):
        hostname_utils.to_punycode_hostname("測試.example")


def test_to_punycode_hostname_rejects_long_total() -> None:
    hostname = ".".join(["a" * 60] * 5)
    with pytest.raises(ValueError, match="exceeds 253 characters"):
        hostname_utils.to_punycode_hostname(hostname)


def test_validate_unicode_hostname_rejects_xn_label_decoding_to_surrogate() -> None:
    # xn--ab-zd9k 解碼得到 'a\ud800b'：Python 的 punycode codec 不會丟例外，
    # 但這種字串無法編成 UTF-8，會讓整份回應序列化失敗。
    with pytest.raises(ValueError, match="valid Punycode"):
        hostname_utils.validate_unicode_hostname("xn--ab-zd9k")


def test_validate_unicode_hostname_rejects_xn_label_decoding_to_format_char() -> None:
    # xn--ab-g4t 解碼得到 'a\u202eb'，U+202E 是驗證器本來不准的字元。
    with pytest.raises(ValueError, match="valid Punycode"):
        hostname_utils.validate_unicode_hostname("xn--ab-g4t")


def test_validate_unicode_hostname_accepts_valid_xn_label() -> None:
    assert hostname_utils.validate_unicode_hostname("xn--fsq") == "xn--fsq"


def test_to_punycode_hostname_rejects_invalid_xn_label() -> None:
    with pytest.raises(ValueError, match="invalid xn-- label"):
        hostname_utils.to_punycode_hostname("xn--ab-zd9k.example")


def test_from_punycode_hostname_keeps_surrogate_decoding_label_original() -> None:
    shown = hostname_utils.from_punycode_hostname("xn--ab-zd9k.example")
    assert shown == "xn--ab-zd9k.example"
    shown.encode("utf-8")  # 回應序列化需要能編成 UTF-8


def test_from_punycode_hostname_keeps_format_char_decoding_label_original() -> None:
    assert (
        hostname_utils.from_punycode_hostname("xn--ab-g4t.example")
        == "xn--ab-g4t.example"
    )


def test_from_punycode_hostname_decodes_valid_xn_label() -> None:
    decoded = hostname_utils.from_punycode_hostname("xn--fsq.com")
    first = decoded.split(".")[0]
    assert len(first) == 1 and ord(first) > 127
    assert hostname_utils.to_punycode_hostname(decoded) == "xn--fsq.com"


# ---------------------------------------------------------------------------
# token
# ---------------------------------------------------------------------------


def _encode(payload: dict) -> str:
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=security.ALGORITHM)


def test_decode_password_reset_token_rejects_bad_version() -> None:
    assert (
        token_utils.decode_password_reset_token(
            _encode({"sub": "a@example.com", "type": "reset", "ver": "abc"})
        )
        is None
    )


# ---------------------------------------------------------------------------
# email
# ---------------------------------------------------------------------------


class _FakeSMTPClient:
    instances: list["_FakeSMTPClient"] = []
    raise_on_sendmail = False
    raise_on_quit = False

    def __init__(self, host, port, **kwargs) -> None:
        self.host = host
        self.port = port
        self.kwargs = kwargs
        self.ehlo_calls = 0
        self.starttls_calls: list[dict] = []
        self.login_calls: list[tuple] = []
        self.sendmail_calls: list[tuple] = []
        self.quit_calls = 0
        self.close_calls = 0
        type(self).instances.append(self)

    def ehlo(self):
        self.ehlo_calls += 1
        return (250, b"OK")

    def starttls(self, context=None, **kwargs):
        self.starttls_calls.append({"context": context, **kwargs})
        return (220, b"OK")

    def login(self, user, password):
        self.login_calls.append((user, password))

    def sendmail(self, from_addr, to_addrs, msg):
        self.sendmail_calls.append((from_addr, to_addrs, msg))
        if type(self).raise_on_sendmail:
            raise smtplib.SMTPServerDisconnected("timed out waiting for 250")
        return {}

    def quit(self):
        self.quit_calls += 1
        if type(self).raise_on_quit:
            raise smtplib.SMTPServerDisconnected("disconnected while quitting")
        return (221, b"Bye")

    def close(self):
        self.close_calls += 1


@pytest.fixture
def fake_smtp(monkeypatch):
    _FakeSMTPClient.instances = []
    _FakeSMTPClient.raise_on_sendmail = False
    _FakeSMTPClient.raise_on_quit = False
    monkeypatch.setattr(email_utils.smtplib, "SMTP", _FakeSMTPClient)
    monkeypatch.setattr(email_utils.smtplib, "SMTP_SSL", _FakeSMTPClient)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 2525)
    monkeypatch.setattr(settings, "SMTP_TLS", False)
    monkeypatch.setattr(settings, "SMTP_SSL", False)
    monkeypatch.setattr(settings, "SMTP_USER", None)
    monkeypatch.setattr(settings, "SMTP_PASSWORD", None)
    monkeypatch.setattr(settings, "SMTP_CA_CERT_FILE", None)
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.com")
    monkeypatch.setattr(settings, "EMAILS_FROM_NAME", "SkyLab")
    return _FakeSMTPClient


def _assert_verified_context(context) -> None:
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def _decode_header(value: str) -> str:
    return str(make_header(decode_header(value)))


def test_generate_new_account_email_escapes_password_special_characters() -> None:
    set_request_context(RequestContext(language="en"))
    try:
        data = email_utils.generate_new_account_email(
            email_to="new@example.com",
            username="new@example.com",
            password="Ab1<x&b9",
        )
    finally:
        set_request_context(RequestContext())
    assert "Password: Ab1&lt;x&amp;b9" in data.html_content
    assert "Ab1<x" not in data.html_content


def test_generate_reset_password_email_strips_trailing_slash(monkeypatch) -> None:
    monkeypatch.setattr(settings, "FRONTEND_HOST", "https://skylab.example.edu/")
    data = email_utils.generate_reset_password_email(
        email_to="a@example.com", email="a@example.com", token="tok123"
    )
    assert "https://skylab.example.edu//reset-password" not in data.html_content
    # token 放 URL 片段，不會送到伺服器；不要再用查詢字串
    assert "https://skylab.example.edu/reset-password#token=tok123" in data.html_content
    assert "reset-password?token=" not in data.html_content


def test_generate_reset_password_email_says_link_expires(monkeypatch) -> None:
    # valid_hours 是重設 token 的有效時間，過期的是連結、不是密碼本身；
    # 信上不該寫密碼會過期，否則收件者會誤以為新密碼有期限。
    monkeypatch.setattr(settings, "EMAIL_RESET_TOKEN_EXPIRE_HOURS", 12)
    set_request_context(RequestContext(language="en"))
    try:
        data = email_utils.generate_reset_password_email(
            email_to="a@example.com", email="a@example.com", token="tok123"
        )
    finally:
        set_request_context(RequestContext())
    assert "This link will expire in 12 hours." in data.html_content
    assert "This password will expire" not in data.html_content


def test_reset_password_mjml_source_uses_translated_expiry() -> None:
    # build/ 由 src/ 匯出，來源改好之後重新匯出才不會再把舊說法帶回來。
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "email-templates"
        / "src"
        / "reset_password.mjml"
    ).read_text(encoding="utf-8")
    assert "{{ reset_expiry }}" in source
    assert "password will expire" not in source.lower()
    assert "Password Recovery" not in source


def test_reset_password_email_body_follows_request_language() -> None:
    set_request_context(RequestContext(language="zh-TW"))
    try:
        data = email_utils.generate_reset_password_email(
            email_to="a@example.com", email="a@example.com", token="tok123"
        )
    finally:
        set_request_context(RequestContext())
    assert f"{settings.PROJECT_NAME}－密碼重設" in data.html_content
    assert "重設密碼" in data.html_content
    assert "此連結將在" in data.html_content
    assert "Password Recovery" not in data.html_content
    assert "We've received" not in data.html_content


def test_new_account_email_body_follows_request_language() -> None:
    set_request_context(RequestContext(language="ja"))
    try:
        data = email_utils.generate_new_account_email(
            email_to="new@example.com",
            username="new@example.com",
            password="Passw0rd!",
        )
    finally:
        set_request_context(RequestContext())
    assert "新しいアカウントへようこそ！" in data.html_content
    assert "ユーザー名: new@example.com" in data.html_content
    assert "パスワード: Passw0rd!" in data.html_content
    assert "Welcome to your new account" not in data.html_content


def test_reset_password_email_subject_follows_request_language() -> None:
    set_request_context(RequestContext(language="en"))
    try:
        data = email_utils.generate_reset_password_email(
            email_to="a@example.com", email="a@example.com", token="tok123"
        )
    finally:
        set_request_context(RequestContext())
    assert (
        data.subject
        == f"{settings.PROJECT_NAME} - Password recovery for user a@example.com"
    )


def test_new_account_email_subject_follows_request_language() -> None:
    set_request_context(RequestContext(language="ja"))
    try:
        data = email_utils.generate_new_account_email(
            email_to="new@example.com",
            username="new@example.com",
            password="Passw0rd!",
        )
    finally:
        set_request_context(RequestContext())
    assert (
        data.subject
        == f"{settings.PROJECT_NAME} - new@example.com 様の新しいアカウント"
    )


def test_generate_new_account_email_strips_trailing_slash(monkeypatch) -> None:
    monkeypatch.setattr(settings, "FRONTEND_HOST", "https://skylab.example.edu/")
    data = email_utils.generate_new_account_email(
        email_to="new@example.com",
        username="new@example.com",
        password="Passw0rd!",
    )
    assert 'href="https://skylab.example.edu"' in data.html_content


def test_send_email_with_starttls_uses_verified_context_and_timeout(
    monkeypatch, fake_smtp
) -> None:
    monkeypatch.setattr(settings, "SMTP_TLS", True)
    monkeypatch.setattr(settings, "SMTP_SSL", False)
    monkeypatch.setattr(settings, "SMTP_USER", "user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "secret")

    email_utils.send_email(email_to="to@example.com", subject="Hi", html_content="<p/>")

    [client] = fake_smtp.instances
    assert client.host == "smtp.example.com"
    assert client.port == 2525
    assert client.kwargs == {"timeout": 30.0}
    assert len(client.starttls_calls) == 1
    _assert_verified_context(client.starttls_calls[0]["context"])
    assert client.ehlo_calls == 2
    assert client.login_calls == [("user", "secret")]
    assert len(client.sendmail_calls) == 1
    from_addr, to_addrs, raw = client.sendmail_calls[0]
    assert from_addr == "noreply@example.com"
    assert to_addrs == ["to@example.com"]
    assert b"Hi" in raw
    assert client.quit_calls == 1
    assert client.close_calls == 1


def test_send_email_with_ssl_uses_verified_context(monkeypatch, fake_smtp) -> None:
    monkeypatch.setattr(settings, "SMTP_TLS", False)
    monkeypatch.setattr(settings, "SMTP_SSL", True)

    email_utils.send_email(email_to="to@example.com", subject="Hi", html_content="<p/>")

    [client] = fake_smtp.instances
    assert client.kwargs["timeout"] == 30.0
    _assert_verified_context(client.kwargs["context"])
    assert client.starttls_calls == []
    assert client.login_calls == []
    assert len(client.sendmail_calls) == 1


def test_send_email_plain_when_tls_and_ssl_disabled(fake_smtp) -> None:
    email_utils.send_email(email_to="to@example.com", subject="Hi", html_content="<p/>")

    [client] = fake_smtp.instances
    assert client.kwargs == {"timeout": 30.0}
    assert client.starttls_calls == []
    assert len(client.sendmail_calls) == 1


def test_send_email_rejects_tls_and_ssl_together(monkeypatch, fake_smtp) -> None:
    monkeypatch.setattr(settings, "SMTP_TLS", True)
    monkeypatch.setattr(settings, "SMTP_SSL", True)
    with pytest.raises(ValueError, match="mutually exclusive"):
        email_utils.send_email(email_to="to@example.com")
    assert fake_smtp.instances == []


def _write_test_ca(tmp_path, name: str = "campus-ca") -> str:
    """產生一張沒有 keyUsage 擴充的測試 CA 憑證，寫成 PEM 檔並回傳路徑。"""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "smtp-ca.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(path)


def _ca_subjects(context: ssl.SSLContext) -> list[tuple]:
    return [cert["subject"] for cert in context.get_ca_certs()]


def test_smtp_context_loads_configured_ca_alongside_system_store(
    tmp_path, monkeypatch
) -> None:
    ca_file = _write_test_ca(tmp_path)
    monkeypatch.setattr(settings, "SMTP_CA_CERT_FILE", ca_file)

    context = email_utils._smtp_context()

    _assert_verified_context(context)
    assert any("campus-ca" in str(subject) for subject in _ca_subjects(context))
    # 私有 CA 沒有 keyUsage 擴充時不該被 X509 strict 擋掉，驗鏈與主機名稱仍要做
    assert not (context.verify_flags & ssl.VERIFY_X509_STRICT)


def test_smtp_context_without_ca_file_keeps_default_strictness(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "SMTP_CA_CERT_FILE", None)

    context = email_utils._smtp_context()

    _assert_verified_context(context)
    # 預設的嚴格程度隨 Python 版本不同（3.13 起才多了 X509 strict），所以和預設的比
    assert context.verify_flags == ssl.create_default_context().verify_flags


def test_smtp_context_missing_ca_file_names_the_setting(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "SMTP_CA_CERT_FILE", str(tmp_path / "nope.pem"))

    with pytest.raises(ValueError, match="SMTP_CA_CERT_FILE"):
        email_utils._smtp_context()


def test_smtp_context_invalid_ca_file_names_the_setting(tmp_path, monkeypatch) -> None:
    bad = tmp_path / "bad.pem"
    bad.write_text("this is not a certificate\n", encoding="utf-8")
    monkeypatch.setattr(settings, "SMTP_CA_CERT_FILE", str(bad))

    with pytest.raises(ValueError, match="SMTP_CA_CERT_FILE"):
        email_utils._smtp_context()


def test_send_email_starttls_uses_configured_ca(
    tmp_path, monkeypatch, fake_smtp
) -> None:
    monkeypatch.setattr(settings, "SMTP_TLS", True)
    monkeypatch.setattr(settings, "SMTP_SSL", False)
    monkeypatch.setattr(settings, "SMTP_CA_CERT_FILE", _write_test_ca(tmp_path))

    email_utils.send_email(email_to="to@example.com", subject="Hi", html_content="<p/>")

    [client] = fake_smtp.instances
    context = client.starttls_calls[0]["context"]
    _assert_verified_context(context)
    assert any("campus-ca" in str(subject) for subject in _ca_subjects(context))


def test_send_email_does_not_retry_after_sendmail_failure(fake_smtp) -> None:
    fake_smtp.raise_on_sendmail = True
    with pytest.raises(smtplib.SMTPServerDisconnected):
        email_utils.send_email(
            email_to="to@example.com", subject="Hi", html_content="<p/>"
        )
    [client] = fake_smtp.instances
    assert len(client.sendmail_calls) == 1
    assert client.close_calls == 1


def test_send_email_sets_to_from_and_subject_headers(monkeypatch, fake_smtp) -> None:
    monkeypatch.setattr(settings, "EMAILS_FROM_NAME", "商智中心")

    email_utils.send_email(
        email_to="to@example.com",
        subject="密碼重設：請確認",
        html_content="<p>hi</p>",
    )

    [client] = fake_smtp.instances
    assert len(client.sendmail_calls) == 1
    from_addr, to_addrs, raw = client.sendmail_calls[0]
    assert from_addr == "noreply@example.com"
    assert to_addrs == ["to@example.com"]
    parsed = email.message_from_bytes(raw)
    assert _decode_header(parsed["To"]) == "to@example.com"
    assert _decode_header(parsed["From"]) == "商智中心 <noreply@example.com>"
    assert _decode_header(parsed["Subject"]) == "密碼重設：請確認"


def test_send_email_sanitizes_internationalized_envelope_addresses(
    monkeypatch, fake_smtp
) -> None:
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@學校.tw")

    email_utils.send_email(email_to="a@學校.tw", subject="Hi", html_content="<p/>")

    [client] = fake_smtp.instances
    assert len(client.sendmail_calls) == 1
    from_addr, to_addrs, raw = client.sendmail_calls[0]
    expected_domain = "學校.tw".encode("idna").decode("ascii")
    assert from_addr == f"noreply@{expected_domain}"
    assert to_addrs == [f"a@{expected_domain}"]
    assert to_addrs[0].startswith("a@xn--")
    parsed = email.message_from_bytes(raw)
    assert _decode_header(parsed["To"]) == f"a@{expected_domain}"


def test_send_email_ignores_quit_failure_after_sendmail_accepted(
    fake_smtp, caplog
) -> None:
    fake_smtp.raise_on_quit = True

    with caplog.at_level(logging.WARNING, logger=email_utils.logger.name):
        email_utils.send_email(
            email_to="to@example.com", subject="Hi", html_content="<p/>"
        )

    [client] = fake_smtp.instances
    assert len(client.sendmail_calls) == 1
    assert client.quit_calls == 1
    assert client.close_calls == 1
    assert "信已被接受，結束連線時失敗" in caplog.text


def test_send_email_requires_configuration(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", None)
    with pytest.raises(AssertionError, match="no provided configuration"):
        email_utils.send_email(email_to="to@example.com")
