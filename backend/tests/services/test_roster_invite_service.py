"""班級名單先加入還沒註冊的學生：替信箱留一個待註冊帳號。

第一堂課學生還沒有帳號，老師卻要先把機器建好。帳號沿用自行註冊「還沒點驗證信」
的狀態（停用、沒有人知道密碼），學生之後用同一個信箱完成註冊才接手；平台沒有
任何註冊途徑開著時不能留，否則會留下誰都啟用不了的帳號。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from app.core.config import settings
from app.exceptions import BadRequestError
from app.models import LdapConfig, User, UserRole
from app.models.registration_policy import RegistrationPolicy
from app.services.user import roster_csv
from app.services.user import roster_invite_service as svc

ACTOR = uuid.uuid4()
CLASS_ID = uuid.uuid4()


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    for model in (User, RegistrationPolicy, LdapConfig):
        model.__table__.create(engine)  # type: ignore[attr-defined]
    # 預設：三條註冊途徑都關著，各測試自己打開要的那一條
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    with Session(engine) as session:
        session.add(
            RegistrationPolicy(id=1, signup_enabled=False, google_signup_enabled=False)
        )
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def audits(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(
        svc.audit_service, "log_action", lambda **kwargs: calls.append(kwargs)
    )
    return calls


def _policy(db: Session, **fields: bool) -> None:
    policy = db.get(RegistrationPolicy, 1)
    for key, value in fields.items():
        setattr(policy, key, value)
    db.add(policy)
    db.commit()


def _open_google(db: Session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
    _policy(db, google_signup_enabled=True)


def _invite(db: Session, emails: list[str]):
    return svc.invite_students(
        session=db, emails=emails, actor_id=ACTOR, class_id=CLASS_ID
    )


# ── 學生之後有沒有辦法自己完成註冊 ─────────────────────────────────────────


def test_unavailable_when_no_registration_path_is_open(db):
    assert svc.invite_available(db) is False


def test_available_with_email_signup(db, monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.test")
    _policy(db, signup_enabled=True)

    assert svc.invite_available(db) is True


def test_email_signup_without_mail_server_does_not_count(db):
    # 開關存成開，但寄不出驗證信：學生註冊會被擋，不能算一條路
    _policy(db, signup_enabled=True)

    assert svc.invite_available(db) is False


def test_available_with_google_first_login(db, monkeypatch):
    _open_google(db, monkeypatch)

    assert svc.invite_available(db) is True


def test_google_switch_without_client_id_does_not_count(db):
    _policy(db, google_signup_enabled=True)

    assert svc.invite_available(db) is False


def test_available_with_ldap_auto_create(db):
    db.add(LdapConfig(id=1, enabled=True, auto_create_users=True))
    db.commit()

    assert svc.invite_available(db) is True


def test_ldap_without_auto_create_does_not_count(db):
    db.add(LdapConfig(id=1, enabled=True, auto_create_users=False))
    db.commit()

    assert svc.invite_available(db) is False


# ── 留帳號 ─────────────────────────────────────────────────────────────────


def test_reserved_account_waits_for_the_student(db, monkeypatch, audits):
    _open_google(db, monkeypatch)

    users, invalid, wrong_role = _invite(db, ["s1@school.edu.tw"])
    db.commit()

    (user,) = users
    assert (invalid, wrong_role) == ([], [])
    stored = db.exec(select(User).where(User.email == "s1@school.edu.tw")).one()
    assert stored.id == user.id
    assert stored.role == UserRole.student
    # 跟自行註冊「還沒點驗證信」同一個狀態：不能登入，等學生用這個信箱完成註冊
    assert stored.is_active is False
    assert stored.registration_status == "pending_email"
    assert stored.auth_source == "local"
    assert svc.is_unregistered(stored) is True


def test_refused_when_students_could_never_register(db, audits):
    with pytest.raises(BadRequestError):
        _invite(db, ["s1@school.edu.tw"])

    assert db.exec(select(User)).all() == []
    assert audits == []


def test_duplicates_and_blanks_collapse_to_one_account(db, monkeypatch, audits):
    _open_google(db, monkeypatch)

    users, invalid, _ = _invite(
        db, ["s1@school.edu.tw", "", "S1@School.edu.tw", "s2@school.edu.tw"]
    )
    db.commit()

    assert sorted(user.email for user in users) == [
        "s1@school.edu.tw",
        "s2@school.edu.tw",
    ]
    assert invalid == []
    assert len(db.exec(select(User)).all()) == 2


def test_values_that_are_not_emails_are_reported_not_created(db, monkeypatch, audits):
    _open_google(db, monkeypatch)

    users, invalid, _ = _invite(db, ["11056001", "a@b", "ok@school.edu.tw"])
    db.commit()

    assert [user.email for user in users] == ["ok@school.edu.tw"]
    assert invalid == ["11056001", "a@b"]
    assert len(db.exec(select(User)).all()) == 1


def test_email_registered_in_the_meantime_is_handed_back(db, monkeypatch, audits):
    """查帳號和寫入之間學生剛好自己註冊了：不另外留帳號，交回名單規則判斷，不能整批失敗。"""
    _open_google(db, monkeypatch)
    existing = User(email="s1@school.edu.tw", hashed_password="x")
    db.add(existing)
    db.commit()

    users, invalid, taken = _invite(db, ["s1@school.edu.tw", "s2@school.edu.tw"])
    db.commit()

    assert [user.email for user in users] == ["s2@school.edu.tw"]
    assert (invalid, taken) == ([], ["s1@school.edu.tw"])
    assert len(db.exec(select(User)).all()) == 2
    # 只有真的新建的那一個算進稽核
    assert "Reserved 1 unregistered" in audits[0]["details"]


def test_account_of_any_role_is_handed_back_not_judged_here(db, monkeypatch, audits):
    """撞到的帳號能不能進名單由名單規則決定（其他老師可以當學生），這裡不另外只收學生。"""
    _open_google(db, monkeypatch)
    db.add(User(email="t1@school.edu.tw", hashed_password="x", role=UserRole.teacher))
    db.commit()

    users, invalid, taken = _invite(db, ["t1@school.edu.tw"])

    assert (users, invalid, taken) == ([], [], ["t1@school.edu.tw"])
    assert audits == []


# ── 信箱的讀法：和名單找帳號同一套 ─────────────────────────────────────────


@pytest.mark.parametrize(
    "value",
    [
        "s1@school.edu.tw",
        "S1@School.EDU.TW",
        " <s1@school.edu.tw> ",
        "Wang <s1@school.edu.tw>",
        "王小明 <S1@school.edu.tw>",
    ],
)
def test_every_way_of_writing_an_address_reads_the_same(value):
    assert roster_csv.normalize_email(value) == "s1@school.edu.tw"
    assert svc.can_reserve("s1@school.edu.tw") is True


@pytest.mark.parametrize(
    "value",
    ["", "11056001", "a@", "@b.edu", "a@b@c.edu", "a b@c.edu", "x <y> <a@b.edu>"],
)
def test_values_that_are_not_shaped_like_an_address_are_not_read(value):
    assert roster_csv.normalize_email(value) is None


def test_the_address_inside_the_angle_brackets_is_trimmed():
    assert roster_csv.normalize_email("Wang < s1@school.edu.tw >") == "s1@school.edu.tw"


@pytest.mark.parametrize(
    "value",
    [
        # 角括號後面還有字
        "Wang <s1@school.edu.tw> x",
        # 名字裡有另一個角括號
        "a>b <s1@school.edu.tw>",
        "Wang <<s1@school.edu.tw>",
    ],
)
def test_only_one_pair_of_angle_brackets_at_the_end_is_the_address_book_form(value):
    """通訊錄格式只認「結尾是一對角括號、整格沒有別的角括號」，其餘不當成信箱。"""
    assert roster_csv.normalize_email(value) is None


def test_ldap_style_local_domains_are_found_but_never_reserved():
    """LDAP 帳號的 *.local 信箱要找得到，但不能拿來替還沒註冊的人留帳號。"""
    assert roster_csv.normalize_email("S1@School.local") == "s1@school.local"
    assert svc.can_reserve("s1@school.local") is False


def test_display_name_form_reserves_the_plain_address(db, monkeypatch, audits):
    _open_google(db, monkeypatch)

    users, invalid, taken = _invite(db, ["王小明 <S1@school.edu.tw>"])
    db.commit()

    assert [user.email for user in users] == ["s1@school.edu.tw"]
    assert (invalid, taken) == ([], [])


def test_account_stored_in_another_case_is_not_reserved_again(db, monkeypatch, audits):
    """唯一索引分大小寫，LDAP 又照目錄原樣存信箱：寫入前要不分大小寫再確認一次。"""
    _open_google(db, monkeypatch)
    db.add(User(email="S1@School.edu.tw", hashed_password="x", auth_source="ldap"))
    db.commit()

    users, invalid, taken = _invite(db, ["s1@school.edu.tw"])
    db.commit()

    assert (users, invalid, taken) == ([], [], ["s1@school.edu.tw"])
    assert [user.email for user in db.exec(select(User)).all()] == ["S1@School.edu.tw"]
    assert audits == []


def test_account_created_between_the_check_and_the_insert_is_handed_back(
    db, monkeypatch, audits
):
    """確認沒有帳號之後、寫入之前才出現的帳號：唯一索引擋下，同樣交回名單規則。"""
    _open_google(db, monkeypatch)
    db.add(User(email="s1@school.edu.tw", hashed_password="x"))
    db.commit()
    real_lookup = svc.user_repo.users_by_email_ignoring_case
    lookups: list[list[str]] = []

    def lookup_misses_once(*, session, emails):
        emails = list(emails)
        lookups.append(emails)
        if len(lookups) == 1:
            return {}
        return real_lookup(session=session, emails=emails)

    monkeypatch.setattr(
        svc.user_repo, "users_by_email_ignoring_case", lookup_misses_once
    )

    users, invalid, taken = _invite(db, ["s1@school.edu.tw"])

    assert (users, invalid, taken) == ([], [], ["s1@school.edu.tw"])
    assert len(lookups) == 2
    assert len(db.exec(select(User)).all()) == 1


def test_one_request_cannot_reserve_an_unbounded_number(db, monkeypatch, audits):
    _open_google(db, monkeypatch)
    monkeypatch.setattr(svc, "MAX_INVITES_PER_REQUEST", 2)

    with pytest.raises(BadRequestError):
        _invite(db, [f"s{n}@school.edu.tw" for n in range(3)])

    assert db.exec(select(User)).all() == []


def test_audit_names_the_class_and_the_emails(db, monkeypatch, audits):
    _open_google(db, monkeypatch)

    _invite(db, ["s1@school.edu.tw", "s2@school.edu.tw"])

    (entry,) = audits
    assert entry["user_id"] == ACTOR
    assert entry["action"] == "user_create"
    assert str(CLASS_ID) in entry["details"]
    assert "s1@school.edu.tw, s2@school.edu.tw" in entry["details"]
    # 跟名單異動同一筆交易，由呼叫端送出
    assert entry["commit"] is False
