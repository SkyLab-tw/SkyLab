"""使用者回饋 API 測試。

以 dependency override 隔離：資料庫換成 SQLite 記憶體（真的建表、走 repository 與
service），登入者直接注入，不需要 PostgreSQL 或 Redis。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.deps.auth import get_current_user
from app.api.deps.database import get_db
from app.api.routes import feedback as feedback_routes
from app.core.config import settings
from app.main import app
from app.models import User, UserFeedbackAttachment, UserFeedbackStatus, UserRole
from app.services.system import feedback_service

BASE = f"{settings.API_V1_STR}/feedback"
RECYCLE_BIN = f"{settings.API_V1_STR}/recycle-bin"

# 只有檔頭是真的：伺服器靠檔頭認格式，後面補什麼都可以
PNG = b"\x89PNG\r\n\x1a\n" + b"png-body"
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body"
GIF = b"GIF89a" + b"gif-body"
WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"webp-body"


@pytest.fixture()
def session() -> Iterator[Session]:
    # TestClient 在別的執行緒處理請求：記憶體 SQLite 要鎖同一條連線，否則每條連線各一個空 DB
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


@pytest.fixture()
def student(session: Session) -> User:
    user = User(
        id=uuid.uuid4(),
        email="student-feedback@example.com",
        full_name="小明",
        hashed_password="x",
        role=UserRole.student,
    )
    session.add(user)
    session.commit()
    return user


@pytest.fixture()
def admin(session: Session) -> User:
    user = User(
        id=uuid.uuid4(),
        email="admin-feedback@example.com",
        hashed_password="x",
        role=UserRole.admin,
    )
    session.add(user)
    session.commit()
    return user


@pytest.fixture()
def api_client(session: Session) -> Iterator[TestClient]:
    """不進入 lifespan 的 client；DB 換成記憶體 SQLite，送出的限流依賴關掉。"""
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[feedback_routes.submit_rate_limit] = lambda: None
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(feedback_routes.submit_rate_limit, None)
    app.dependency_overrides.pop(get_current_user, None)


def _login_as(user: User) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def _form(**overrides: str) -> dict[str, str]:
    body = {
        "category": "bug",
        "content": "按了建立機器之後畫面沒反應",
        "app_version": "1.2.3",
    }
    body.update(overrides)
    return body


def _files(*images: bytes) -> list[tuple[str, tuple[str, bytes, str]]]:
    """multipart 的檔案欄位：同名的 images 重複出現，一張一個；一律自稱 image/png"""
    return [
        ("images", (f"shot-{index}.png", data, "image/png"))
        for index, data in enumerate(images)
    ]


def _submit(client: TestClient, *images: bytes, **overrides: str) -> dict:
    response = client.post(
        f"{BASE}/", data=_form(**overrides), files=_files(*images) or None
    )
    assert response.status_code == 201, response.text
    return response.json()


def _stored_attachments(session: Session) -> list[UserFeedbackAttachment]:
    session.expire_all()
    return list(session.exec(select(UserFeedbackAttachment)).all())


def test_student_can_submit_and_response_carries_sender(
    api_client: TestClient, student: User
) -> None:
    _login_as(student)

    created = _submit(api_client, content="  按了建立機器之後畫面沒反應  ")

    assert created["category"] == "bug"
    # 前後空白去掉再存
    assert created["content"] == "按了建立機器之後畫面沒反應"
    assert created["app_version"] == "1.2.3"
    assert created["status"] == UserFeedbackStatus.open.value
    assert created["user_id"] == str(student.id)
    assert created["user_email"] == student.email
    assert created["user_full_name"] == "小明"
    assert created["resolved_at"] is None


@pytest.mark.parametrize(
    "content",
    ["短", "     ", "x" * 2001],
    ids=["too-short", "blank", "too-long"],
)
def test_submit_rejects_invalid_content(
    api_client: TestClient, student: User, content: str
) -> None:
    _login_as(student)

    response = api_client.post(
        f"{BASE}/", data={"category": "suggestion", "content": content}
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "content"]


def test_submit_rejects_unknown_category(api_client: TestClient, student: User) -> None:
    _login_as(student)

    response = api_client.post(
        f"{BASE}/", data={"category": "praise", "content": "做得很好，繼續加油"}
    )

    assert response.status_code == 422


def test_submit_is_multipart_and_json_bodies_are_rejected(
    api_client: TestClient, student: User
) -> None:
    """附圖之後整支端點改收 multipart；舊的 JSON body 不再接受"""
    _login_as(student)

    response = api_client.post(
        f"{BASE}/", json={"category": "bug", "content": "按鈕按了沒有反應"}
    )

    assert response.status_code == 422


def test_student_cannot_list_update_or_delete(
    api_client: TestClient, student: User
) -> None:
    _login_as(student)
    created = _submit(api_client)

    assert api_client.get(f"{BASE}/").status_code == 403
    assert (
        api_client.patch(
            f"{BASE}/{created['id']}", json={"status": "resolved"}
        ).status_code
        == 403
    )
    deleted = api_client.delete(f"{BASE}/{created['id']}")
    assert deleted.status_code == 403


def test_admin_lists_newest_first_with_filters(
    api_client: TestClient, student: User, admin: User
) -> None:
    _login_as(student)
    first = _submit(api_client, category="bug", content="第一則：按鈕沒反應")
    second = _submit(api_client, category="suggestion", content="第二則：希望能匯出")

    _login_as(admin)
    listed = api_client.get(f"{BASE}/").json()
    assert listed["count"] == 2
    assert [row["id"] for row in listed["data"]] == [second["id"], first["id"]]

    only_bugs = api_client.get(f"{BASE}/", params={"category": "bug"}).json()
    assert only_bugs["count"] == 1
    assert only_bugs["data"][0]["id"] == first["id"]

    paged = api_client.get(f"{BASE}/", params={"limit": 1, "skip": 1}).json()
    assert paged["count"] == 2
    assert [row["id"] for row in paged["data"]] == [first["id"]]

    assert api_client.get(f"{BASE}/", params={"limit": 0}).status_code == 422
    assert api_client.get(f"{BASE}/", params={"status": "bogus"}).status_code == 422


def test_admin_marks_resolved_and_reopens(
    api_client: TestClient, student: User, admin: User
) -> None:
    _login_as(student)
    created = _submit(api_client)

    _login_as(admin)
    resolved = api_client.patch(f"{BASE}/{created['id']}", json={"status": "resolved"})
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["status"] == "resolved"
    assert body["resolved_by_id"] == str(admin.id)
    assert body["resolved_by_email"] == admin.email
    assert body["resolved_at"] is not None

    # 狀態篩選看得到變化
    assert api_client.get(f"{BASE}/", params={"status": "open"}).json()["count"] == 0
    assert (
        api_client.get(f"{BASE}/", params={"status": "resolved"}).json()["count"] == 1
    )

    # 改回 open 時處理紀錄清掉
    reopened = api_client.patch(
        f"{BASE}/{created['id']}", json={"status": "open"}
    ).json()
    assert reopened["status"] == "open"
    assert reopened["resolved_by_id"] is None
    assert reopened["resolved_at"] is None


def test_admin_deletes_feedback(
    api_client: TestClient, student: User, admin: User
) -> None:
    _login_as(student)
    created = _submit(api_client)

    _login_as(admin)
    deleted = api_client.delete(f"{BASE}/{created['id']}")
    assert deleted.status_code == 204
    assert api_client.get(f"{BASE}/").json()["count"] == 0
    # 再刪一次：找不到
    deleted_again = api_client.delete(f"{BASE}/{created['id']}")
    assert deleted_again.status_code == 404
    assert (
        api_client.patch(
            f"{BASE}/{uuid.uuid4()}", json={"status": "resolved"}
        ).status_code
        == 404
    )


def test_submit_without_images_has_no_attachments(
    api_client: TestClient, student: User, session: Session
) -> None:
    _login_as(student)

    created = _submit(api_client)

    assert created["attachments"] == []
    assert _stored_attachments(session) == []


def test_submit_stores_images_in_order_with_sniffed_types(
    api_client: TestClient, student: User, admin: User, session: Session
) -> None:
    _login_as(student)

    # 上傳端一律自稱 image/png；類型要以檔頭為準
    created = _submit(api_client, JPEG, PNG, WEBP)

    assert [a["content_type"] for a in created["attachments"]] == [
        "image/jpeg",
        "image/png",
        "image/webp",
    ]
    stored = sorted(_stored_attachments(session), key=lambda a: a.position)
    assert [a.position for a in stored] == [0, 1, 2]
    assert [a.data for a in stored] == [JPEG, PNG, WEBP]
    assert [str(a.id) for a in stored] == [a["id"] for a in created["attachments"]]

    # 管理員清單帶同一份附圖清單（只有 id 與類型，沒有圖片內容）
    _login_as(admin)
    listed = api_client.get(f"{BASE}/").json()["data"][0]
    assert listed["attachments"] == created["attachments"]


def test_admin_downloads_attachment_and_student_cannot(
    api_client: TestClient, student: User, admin: User
) -> None:
    _login_as(student)
    created = _submit(api_client, GIF)
    url = f"{BASE}/{created['id']}/attachments/{created['attachments'][0]['id']}"

    assert api_client.get(url).status_code == 403

    _login_as(admin)
    response = api_client.get(url)
    assert response.status_code == 200
    assert response.content == GIF
    assert response.headers["content-type"] == "image/gif"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"].endswith('.gif"')


def test_attachment_url_must_match_its_feedback(
    api_client: TestClient, student: User, admin: User
) -> None:
    _login_as(student)
    with_image = _submit(api_client, PNG)
    other = _submit(api_client)
    attachment_id = with_image["attachments"][0]["id"]

    _login_as(admin)
    # 拿別則回饋的 id 配這張圖：對不上就是 404
    mismatched = api_client.get(f"{BASE}/{other['id']}/attachments/{attachment_id}")
    assert mismatched.status_code == 404
    missing = api_client.get(f"{BASE}/{with_image['id']}/attachments/{uuid.uuid4()}")
    assert missing.status_code == 404


def test_submit_rejects_more_than_three_images(
    api_client: TestClient, student: User, admin: User, session: Session
) -> None:
    _login_as(student)

    response = api_client.post(
        f"{BASE}/", data=_form(), files=_files(PNG, PNG, PNG, PNG)
    )

    assert response.status_code == 400
    assert "3" in response.json()["detail"]
    # 整則退回：回饋本身也沒有存
    assert _stored_attachments(session) == []
    _login_as(admin)
    assert api_client.get(f"{BASE}/").json()["count"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        b"just some text, not an image",
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        b"",
    ],
    ids=["text", "svg", "empty"],
)
def test_submit_rejects_files_that_are_not_images(
    api_client: TestClient, student: User, session: Session, payload: bytes
) -> None:
    _login_as(student)

    # 自稱 image/png 也沒用；一張不合就整則退回，連合格的那張也不存
    response = api_client.post(f"{BASE}/", data=_form(), files=_files(PNG, payload))

    assert response.status_code == 400
    assert _stored_attachments(session) == []


def test_submit_rejects_oversized_image(
    api_client: TestClient,
    student: User,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(feedback_service, "USER_FEEDBACK_ATTACHMENT_MAX_BYTES", 64)
    _login_as(student)

    at_limit = PNG + b"x" * (64 - len(PNG))
    assert _submit(api_client, at_limit)["attachments"]

    response = api_client.post(f"{BASE}/", data=_form(), files=_files(at_limit + b"x"))
    assert response.status_code == 400
    assert len(_stored_attachments(session)) == 1


def test_deleting_feedback_removes_its_attachments(
    api_client: TestClient, student: User, admin: User, session: Session
) -> None:
    _login_as(student)
    doomed = _submit(api_client, PNG, JPEG)
    kept = _submit(api_client, GIF)

    _login_as(admin)
    assert api_client.delete(f"{BASE}/{doomed['id']}").status_code == 204

    # 按刪除只是移進資源回收桶：附圖要留著才還原得回來，但已經讀不到
    assert len(_stored_attachments(session)) == 3
    gone = api_client.get(
        f"{BASE}/{doomed['id']}/attachments/{doomed['attachments'][0]['id']}"
    )
    assert gone.status_code == 404

    # 回收桶的永久刪除才把附圖一起刪掉，另一則的不受影響
    purged = api_client.delete(f"{RECYCLE_BIN}/feedback/{doomed['id']}")
    assert purged.status_code == 200, purged.text
    remaining = _stored_attachments(session)
    assert [str(a.feedback_id) for a in remaining] == [kept["id"]]


def test_status_change_keeps_attachments_in_response(
    api_client: TestClient, student: User, admin: User
) -> None:
    _login_as(student)
    created = _submit(api_client, PNG)

    _login_as(admin)
    resolved = api_client.patch(
        f"{BASE}/{created['id']}", json={"status": "resolved"}
    ).json()

    assert resolved["attachments"] == created["attachments"]
