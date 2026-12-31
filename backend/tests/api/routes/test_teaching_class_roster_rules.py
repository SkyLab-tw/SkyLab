"""班級名單的兩件事各只有一個答案：信箱怎麼讀、誰能進名單。

- 找帳號和替信箱留帳號讀信箱的方式一樣（``roster_csv.normalize_email``）：
  「王小明 <s1@school.edu>」「<s1@school.edu>」、大小寫不同的寫法都找得到既有
  帳號，不會再替同一個信箱留第二個帳號；讀不出信箱的值兩邊都當格式錯誤。
- 誰能進名單只問 ``class_lifecycle_service.roster_refusal``：準備中加入、從群組
  匯入、可以上課後補加、留帳號時撞到既有帳號，規則都一樣。停用、已刪除、註冊
  待審、被退回的帳號不收，回應帶原因。
"""

import uuid
from datetime import date, time
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routes import teaching_classes as routes
from app.core.config import settings
from app.exceptions import BadRequestError
from app.models import (
    TeachingClass,
    TeachingClassStatus,
    TeachingClassStudent,
    User,
    UserGroup,
    UserGroupMember,
    UserRole,
    get_datetime_utc,
)
from app.models.registration_policy import RegistrationPolicy
from app.schemas.teaching_class import StudentAdd, StudentGroupImport
from app.services.teaching import class_late_join_service, class_roster_service
from app.services.user import roster_invite_service

TEACHER = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    # 平台開著 Google 首次登入自動建帳：找不到的信箱可以先加入名單
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "SMTP_HOST", None)
    with Session(engine) as session:
        session.add(
            RegistrationPolicy(id=1, signup_enabled=False, google_signup_enabled=True)
        )
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture(autouse=True)
def _plain_class_response(monkeypatch):
    # 班級回應與這裡要驗的名單規則無關
    monkeypatch.setattr(
        routes, "_serialize", lambda _session, item: {"id": str(item.id)}
    )


@pytest.fixture
def late_join(monkeypatch) -> list[list[User]]:
    """補加服務換成只記錄收到哪些帳號的替身。"""
    calls: list[list[User]] = []

    def fake_add_students(session, *, item, users, actor):
        calls.append(list(users))
        return len(users)

    monkeypatch.setattr(class_late_join_service, "add_students", fake_add_students)
    return calls


def _class(db: Session, *, status=TeachingClassStatus.planning) -> TeachingClass:
    item = TeachingClass(
        owner_id=TEACHER.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 7),
        weekday=0,
        start_time=time(13, 10),
        end_time=time(16, 0),
        status=status,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _user(db: Session, email: str, **fields) -> User:
    user = User(email=email, hashed_password="x", **fields)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _add(db: Session, item: TeachingClass, emails: list[str], *, invite=False):
    return routes.add_students(
        item.id, StudentAdd(emails=emails, invite_unregistered=invite), db, TEACHER
    )


def _roster(db: Session, item: TeachingClass) -> list[uuid.UUID]:
    return [
        row.user_id
        for row in db.exec(
            select(TeachingClassStudent).where(TeachingClassStudent.class_id == item.id)
        ).all()
    ]


def _accounts(db: Session) -> list[str]:
    return sorted(user.email for user in db.exec(select(User)).all())


# ── 信箱怎麼讀：找帳號和留帳號同一套 ─────────────────────────────────────────

ADDRESS = "s1234567@school.edu"
SAME_ADDRESS_FORMS = [
    "<s1234567@school.edu>",
    "Wang <s1234567@school.edu>",
    "王小明 <s1234567@school.edu>",
    "S1234567@School.EDU",
]


@pytest.mark.parametrize("value", SAME_ADDRESS_FORMS)
def test_other_ways_of_writing_the_address_find_the_existing_account(db, value):
    item = _class(db)
    student = _user(db, ADDRESS)

    result = _add(db, item, [value])

    assert result["added"] == 1
    assert result["not_found"] == []
    assert result["invalid_email"] == []
    assert _roster(db, item) == [student.id]


@pytest.mark.parametrize("value", SAME_ADDRESS_FORMS)
def test_inviting_another_way_of_writing_the_address_reuses_the_account(db, value):
    item = _class(db)
    student = _user(db, ADDRESS)

    result = _add(db, item, [value], invite=True)

    assert result["invited"] == []
    assert _roster(db, item) == [student.id]
    assert _accounts(db) == [ADDRESS]


@pytest.mark.parametrize("value", SAME_ADDRESS_FORMS)
def test_account_stored_in_another_case_is_never_reserved_again(db, value):
    """LDAP 照目錄原樣存信箱（可能有大寫），唯一索引又分大小寫：留帳號前要先認出它。"""
    item = _class(db)
    student = _user(db, "S1234567@School.edu", auth_source="ldap")

    result = _add(db, item, [value], invite=True)

    assert result["invited"] == []
    assert _roster(db, item) == [student.id]
    assert _accounts(db) == ["S1234567@School.edu"]


UNREADABLE = ["11056001", "s1@school.edu>", "a@b", "mailto:s1@school.edu"]


def test_unreadable_values_are_format_errors_when_looking_up(db):
    item = _class(db)

    result = _add(db, item, UNREADABLE)

    assert result["invalid_email"] == UNREADABLE
    # 不列在找不到：找不到的信箱會被當成可以先加入名單，讀不出信箱的值留不了帳號
    assert result["not_found"] == []
    assert result["invite_available"] is False
    assert result["added"] == 0


def test_unreadable_values_are_format_errors_when_inviting(db):
    item = _class(db)

    result = _add(db, item, UNREADABLE, invite=True)

    assert result["invalid_email"] == UNREADABLE
    assert result["invited"] == []
    assert _accounts(db) == []
    assert _roster(db, item) == []


def test_accounts_differing_only_in_case_are_not_picked_silently(db):
    """既有的髒資料：同一個信箱有兩個帳號，不能默默挑一個加進名單，也不再多留一個。"""
    item = _class(db)
    _user(db, "s1@school.edu")
    _user(db, "S1@school.edu")

    for invite in (False, True):
        result = _add(db, item, ["s1@school.edu"], invite=invite)

        assert result["added"] == 0
        assert result["not_found"] == []
        assert result["unavailable"] == [
            {"email": "s1@school.edu", "reason": "duplicate"}
        ]
    assert _roster(db, item) == []
    assert len(_accounts(db)) == 2


def test_a_deleted_account_with_the_same_address_does_not_hide_the_live_one(db):
    item = _class(db)
    _user(db, "S1@school.edu", is_active=False, deleted_at=get_datetime_utc())
    live = _user(db, "s1@school.edu")

    result = _add(db, item, ["s1@school.edu"])

    assert result["added"] == 1
    assert _roster(db, item) == [live.id]


# ── 誰能進名單：每個入口同一套 ─────────────────────────────────────────────

UNUSABLE = {
    "inactive": {"is_active": False},
    "deleted": {"is_active": False, "deleted_at": get_datetime_utc()},
    "pending_review": {"is_active": False, "registration_status": "pending_review"},
    "rejected": {"is_active": False, "registration_status": "rejected"},
}


@pytest.mark.parametrize("reason", sorted(UNUSABLE))
def test_planning_class_refuses_accounts_that_cannot_be_used(db, reason):
    item = _class(db)
    _user(db, "x@school.edu", **UNUSABLE[reason])

    for invite in (False, True):
        result = _add(db, item, ["x@school.edu"], invite=invite)

        assert result["added"] == 0
        assert result["unavailable"] == [{"email": "x@school.edu", "reason": reason}]
        assert result["not_found"] == []
        assert result["invited"] == []
    assert _roster(db, item) == []
    assert len(_accounts(db)) == 1


@pytest.mark.parametrize("reason", sorted(UNUSABLE))
def test_late_join_never_builds_for_accounts_that_cannot_be_used(db, late_join, reason):
    """補加會立刻建機：停用（含挖礦停權）、已刪除、待審、被退回的帳號都不能拿到機器。"""
    item = _class(db, status=TeachingClassStatus.active)
    _user(db, "x@school.edu", **UNUSABLE[reason])

    result = _add(db, item, ["x@school.edu"])

    assert late_join == []
    assert result["added"] == 0
    assert result["unavailable"] == [{"email": "x@school.edu", "reason": reason}]


def test_late_join_still_takes_usable_accounts_next_to_refused_ones(db, late_join):
    item = _class(db, status=TeachingClassStatus.active)
    ok = _user(db, "ok@school.edu")
    _user(db, "off@school.edu", is_active=False)

    result = _add(db, item, ["off@school.edu", "ok@school.edu"])

    assert [[user.id for user in users] for users in late_join] == [[ok.id]]
    assert result["added"] == 1
    assert result["unavailable"] == [{"email": "off@school.edu", "reason": "inactive"}]


def _group_with(db: Session, *users: User) -> uuid.UUID:
    group = UserGroup(name="資管三甲")
    db.add(group)
    db.flush()
    for user in users:
        db.add(UserGroupMember(group_id=group.id, user_id=user.id))
    db.commit()
    return group.id


def test_group_import_uses_the_same_rules(db):
    item = _class(db)
    ok = _user(db, "ok@school.edu")
    _user(db, "off@school.edu", is_active=False)
    _user(
        db,
        "wait@school.edu",
        is_active=False,
        registration_status="pending_review",
    )
    _user(db, "no@school.edu", is_active=False, registration_status="rejected")
    tutor = _user(db, "tutor@school.edu", role=UserRole.teacher)
    group_id = _group_with(db, *db.exec(select(User).order_by(User.email)).all())

    result = routes.import_group_students(
        item.id, StudentGroupImport(group_id=group_id), db, TEACHER
    )

    assert result["added"] == 1
    assert _roster(db, item) == [ok.id]
    # 群組匯入照舊只收學生：群組裡常有導師
    assert result["invalid_role"] == [tutor.email]
    assert sorted((row["email"], row["reason"]) for row in result["unavailable"]) == [
        ("no@school.edu", "rejected"),
        ("off@school.edu", "inactive"),
        ("wait@school.edu", "pending_review"),
    ]


def _account_appears_while_inviting(monkeypatch, db: Session, email: str, **fields):
    """老師按下「先加入名單」時，同一個信箱剛好有人註冊好了（或管理員建好了）。"""
    real = roster_invite_service.invite_students

    def racing(**kwargs):
        _user(db, email, **fields)
        return real(**kwargs)

    monkeypatch.setattr(roster_invite_service, "invite_students", racing)


def test_account_that_appears_while_inviting_follows_the_roster_rules(db, monkeypatch):
    """其他老師可以當學生：撞到的是老師帳號也照名單規則加入，不另外只收學生。"""
    item = _class(db)
    _account_appears_while_inviting(
        monkeypatch, db, "t1@school.edu", role=UserRole.teacher
    )

    result = _add(db, item, ["t1@school.edu"], invite=True)

    (teacher,) = db.exec(select(User)).all()
    assert teacher.role == UserRole.teacher
    assert result["invalid_role"] == []
    assert result["invited"] == []
    assert _roster(db, item) == [teacher.id]


def test_stale_enrolled_read_does_not_duplicate_or_fail(db, monkeypatch):
    """兩個請求同時加同一位學生：後一個讀到舊名單時，寫入不應撞唯一鍵整批失敗。"""
    item = _class(db)
    student = _user(db, "s1@school.edu")
    assert _add(db, item, ["s1@school.edu"])["added"] == 1

    # 模擬第二個請求在第一個 commit 之前讀名單：看到空名單
    monkeypatch.setattr(
        class_roster_service, "_enrolled_user_ids", lambda _session, _class_id: set()
    )

    result = _add(db, item, ["s1@school.edu"])

    assert result["added"] == 0
    assert _roster(db, item) == [student.id]


def test_disabled_account_that_appears_while_inviting_is_refused(db, monkeypatch):
    item = _class(db)
    _account_appears_while_inviting(monkeypatch, db, "x@school.edu", is_active=False)

    result = _add(db, item, ["x@school.edu"], invite=True)

    assert result["unavailable"] == [{"email": "x@school.edu", "reason": "inactive"}]
    assert _roster(db, item) == []
    assert _accounts(db) == ["x@school.edu"]


def test_locked_planning_class_refuses_service_level_roster_changes(db):
    """送出建機途中（status 仍是 planning、locked_at 已寫）名單不能再改。

    路由層的預檢擋得住一般請求，服務層自己也要擋：直接呼叫
    ``class_roster_service`` 時，鎖住重讀後看到 ``locked_at`` 就拒絕。
    """
    item = _class(db)
    _user(db, "new@school.edu")
    item.locked_at = get_datetime_utc()
    db.add(item)
    db.commit()
    db.refresh(item)

    with pytest.raises(BadRequestError):
        class_roster_service.add_students(
            db,
            item=item,
            emails=["new@school.edu"],
            invite=False,
            actor=TEACHER,
        )
    with pytest.raises(BadRequestError):
        class_roster_service.import_group(db, item=item, group_id=uuid.uuid4())

    assert _roster(db, item) == []


def test_enroll_skips_duplicate_without_failing_the_batch() -> None:
    """重查仍漏掉剛 commit 的列時，撞唯一鍵只跳過那一筆，其他人照常加入。"""
    from sqlalchemy.exc import IntegrityError

    dupe_id = uuid.uuid4()
    ok_id = uuid.uuid4()

    class _Savepoint:
        def __init__(self, session: "_FakeEnrollSession") -> None:
            self.session = session

        def __enter__(self) -> "_Savepoint":
            return self

        def __exit__(self, exc_type: object, *_args: object) -> bool:
            if exc_type is not None:
                self.session.pending.clear()
            return False

    class _FakeEnrollSession:
        def __init__(self) -> None:
            self.pending: list[object] = []
            self.flushed: list[object] = []
            self.query_count = 0

        def exec(self, _stmt: object) -> SimpleNamespace:
            # 第一次查是寫入前的預查（還沒看到並行插入的列），撞唯一鍵後
            # 重查才看得到已在名單上的列
            self.query_count += 1
            if self.query_count == 2:
                return SimpleNamespace(
                    first=lambda: SimpleNamespace(user_id=dupe_id)
                )
            return SimpleNamespace(first=lambda: None)

        def add(self, obj: object) -> None:
            self.pending.append(obj)

        def flush(self) -> None:
            if any(getattr(row, "user_id", None) == dupe_id for row in self.pending):
                raise IntegrityError("INSERT", {}, Exception("duplicate key"))
            self.flushed.extend(self.pending)
            self.pending.clear()

        def begin_nested(self) -> _Savepoint:
            return _Savepoint(self)

    session = _FakeEnrollSession()
    added = class_roster_service._enroll(
        session,  # type: ignore[arg-type]
        SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
        [SimpleNamespace(id=dupe_id), SimpleNamespace(id=ok_id)],  # type: ignore[arg-type]
    )

    assert added == 1
    assert [row.user_id for row in session.flushed] == [ok_id]  # type: ignore[attr-defined]
    assert session.pending == []


def test_enroll_reraises_integrity_error_when_not_already_enrolled() -> None:
    """完整性錯誤但重查名單上沒有這個人時，不能當成重複跳過，要重新拋出。"""
    from sqlalchemy.exc import IntegrityError

    class _Savepoint:
        def __init__(self, session: "_FakeFailingSession") -> None:
            self.session = session

        def __enter__(self) -> "_Savepoint":
            return self

        def __exit__(self, exc_type: object, *_args: object) -> bool:
            if exc_type is not None:
                self.session.pending.clear()
            return False

    class _FakeFailingSession:
        def __init__(self) -> None:
            self.pending: list[object] = []

        def exec(self, _stmt: object) -> SimpleNamespace:
            return SimpleNamespace(first=lambda: None)

        def add(self, obj: object) -> None:
            self.pending.append(obj)

        def flush(self) -> None:
            raise IntegrityError("INSERT", {}, Exception("foreign key violation"))

        def begin_nested(self) -> _Savepoint:
            return _Savepoint(self)

    with pytest.raises(IntegrityError):
        class_roster_service._enroll(
            _FakeFailingSession(),  # type: ignore[arg-type]
            SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
            [SimpleNamespace(id=uuid.uuid4())],  # type: ignore[arg-type]
        )
