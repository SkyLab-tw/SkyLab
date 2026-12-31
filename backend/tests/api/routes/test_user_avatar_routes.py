"""頭像端點（/users/me/avatar、/users/{id}/avatar）經 avatar_service 存取檔案。"""

from __future__ import annotations

import io
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.services.user import avatar_service
from tests.utils.user import user_authentication_headers
from tests.utils.utils import random_email, random_password

API = settings.API_V1_STR
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def avatar_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(avatar_service, "AVATAR_DIR", tmp_path)
    return tmp_path


def _new_user(
    client: TestClient, superuser_headers: dict[str, str]
) -> tuple[str, dict[str, str]]:
    email = random_email()
    password = random_password()
    r = client.post(
        f"{API}/users/",
        headers=superuser_headers,
        json={"email": email, "password": password},
    )
    assert r.status_code == 200, r.text
    headers = user_authentication_headers(client=client, email=email, password=password)
    return r.json()["id"], headers


def test_upload_serve_replace_and_delete(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    avatar_dir: Path,
) -> None:
    user_id, headers = _new_user(client, superuser_token_headers)

    r = client.post(
        f"{API}/users/me/avatar",
        headers=headers,
        files={"file": ("a.png", _PNG, "image/png")},
    )
    assert r.status_code == 200, r.text
    assert r.json()["avatar_url"].startswith(f"{API}/users/{user_id}/avatar?v=")

    got = client.get(f"{API}/users/{user_id}/avatar")
    assert got.status_code == 200
    assert got.content == _PNG

    # 換成另一種格式：舊副檔名的檔案要被移除
    r = client.post(
        f"{API}/users/me/avatar",
        headers=headers,
        files={"file": ("a.gif", b"GIF89a", "image/gif")},
    )
    assert r.status_code == 200, r.text
    assert [p.name for p in avatar_dir.glob(f"{user_id}.*")] == [f"{user_id}.gif"]

    r = client.delete(f"{API}/users/{user_id}", headers=superuser_token_headers)
    assert r.status_code == 200, r.text
    # 帳號在資源回收桶裡：檔案留著，但頭像端點不再提供
    assert [p.name for p in avatar_dir.glob(f"{user_id}.*")] == [f"{user_id}.gif"]
    assert client.get(f"{API}/users/{user_id}/avatar").status_code == 404

    r = client.delete(
        f"{API}/recycle-bin/user/{user_id}", headers=superuser_token_headers
    )
    assert r.status_code == 200, r.text
    assert list(avatar_dir.glob(f"{user_id}.*")) == []


def test_upload_rejects_unsupported_type_and_oversize(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    avatar_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = client.post(
        f"{API}/users/me/avatar",
        headers=normal_user_token_headers,
        files={"file": ("a.svg", b"<svg/>", "image/svg+xml")},
    )
    assert r.status_code == 400

    monkeypatch.setattr(avatar_service, "AVATAR_MAX_BYTES", 8)
    r = client.post(
        f"{API}/users/me/avatar",
        headers=normal_user_token_headers,
        files={"file": ("a.png", _PNG, "image/png")},
    )
    assert r.status_code == 400
    assert list(avatar_dir.iterdir()) == []


def test_unknown_user_avatar_is_404(
    client: TestClient, db: Session, avatar_dir: Path
) -> None:
    orphan_id = uuid.uuid4()
    (avatar_dir / f"{orphan_id}.png").write_bytes(_PNG)
    assert client.get(f"{API}/users/{orphan_id}/avatar").status_code == 404


# --- 檔頭驗證與移除後舊檔處理（直接呼叫路由，不需資料庫） --------------------


def _upload_file(data: bytes, content_type: str) -> UploadFile:
    from starlette.datastructures import Headers

    return UploadFile(
        file=io.BytesIO(data),
        filename="upload.bin",
        headers=Headers({"content-type": content_type}),
    )


async def test_upload_rejects_non_image_claiming_to_be_png(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import users as users_route
    from app.services.user import user_service

    stored: list[tuple[uuid.UUID, str, bytes]] = []

    def fake_store(user_id: uuid.UUID, ext: str, data: bytes) -> None:
        stored.append((user_id, ext, data))

    monkeypatch.setattr(avatar_service, "store_avatar", fake_store)

    def _fail_update_me(**_kw):
        raise AssertionError("update_me should not be called")

    monkeypatch.setattr(user_service, "update_me", _fail_update_me)
    user_id = uuid.uuid4()

    with pytest.raises(HTTPException) as caught:
        await users_route.upload_avatar_me(
            session=object(),
            current_user=SimpleNamespace(id=user_id),
            file=_upload_file(b"PK\x03\x04" + b"\x00" * 32, "image/png"),
        )

    assert caught.value.status_code == 400
    assert caught.value.detail != "users.avatarUnsupportedFormat"
    assert stored == []


async def test_upload_extension_comes_from_content_not_claimed_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import users as users_route
    from app.services.user import user_service

    stored: list[tuple[uuid.UUID, str, bytes]] = []
    monkeypatch.setattr(
        avatar_service,
        "store_avatar",
        lambda user_id, ext, data: stored.append((user_id, ext, data)),
    )
    monkeypatch.setattr(
        user_service,
        "update_me",
        lambda **kw: SimpleNamespace(
            id=kw["current_user"].id,
            avatar_url=f"{API}/users/{kw['current_user'].id}/avatar?v=1",
        ),
    )
    user_id = uuid.uuid4()

    # 自稱 GIF，檔頭卻是 PNG：存檔副檔名要跟內容走
    await users_route.upload_avatar_me(
        session=object(),
        current_user=SimpleNamespace(id=user_id),
        file=_upload_file(_PNG, "image/gif"),
    )

    assert stored == [(user_id, ".png", _PNG)]


def _avatar_session(user) -> SimpleNamespace:
    return SimpleNamespace(get=lambda _model, _uid: user)


def test_get_avatar_hides_file_when_avatar_url_detached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import users as users_route

    monkeypatch.setattr(
        avatar_service, "find_avatar", lambda _uid: Path("avatar.png")
    )
    user_id = uuid.uuid4()
    for avatar_url in (None, "https://example.com/avatar.png"):
        user = SimpleNamespace(deleted_at=None, avatar_url=avatar_url)
        with pytest.raises(HTTPException) as caught:
            users_route.get_user_avatar(user_id, _avatar_session(user))
        assert caught.value.status_code == 404


def test_get_avatar_serves_file_when_avatar_url_points_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import users as users_route

    monkeypatch.setattr(
        avatar_service, "find_avatar", lambda _uid: Path("avatar.png")
    )
    user_id = uuid.uuid4()
    user = SimpleNamespace(
        deleted_at=None, avatar_url=f"{API}/users/{user_id}/avatar?v=42"
    )

    response = users_route.get_user_avatar(user_id, _avatar_session(user))

    assert response.path == Path("avatar.png")


def test_update_me_deletes_local_avatar_when_url_detached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import users as users_route
    from app.schemas import UserUpdateMe
    from app.services.user import user_service

    deleted: list[uuid.UUID] = []
    monkeypatch.setattr(
        avatar_service, "delete_avatar_files", lambda uid: deleted.append(uid)
    )
    user_id = uuid.uuid4()
    monkeypatch.setattr(
        user_service,
        "update_me",
        lambda **kw: SimpleNamespace(id=user_id, avatar_url=None),
    )

    users_route.update_user_me(
        session=object(),
        user_in=UserUpdateMe(avatar_url=None),
        current_user=SimpleNamespace(id=user_id),
    )

    assert deleted == [user_id]


def test_update_me_keeps_local_avatar_when_url_still_points_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.routes import users as users_route
    from app.schemas import UserUpdateMe
    from app.services.user import user_service

    deleted: list[uuid.UUID] = []
    monkeypatch.setattr(
        avatar_service, "delete_avatar_files", lambda uid: deleted.append(uid)
    )
    user_id = uuid.uuid4()
    monkeypatch.setattr(
        user_service,
        "update_me",
        lambda **kw: SimpleNamespace(
            id=user_id, avatar_url=f"{API}/users/{user_id}/avatar?v=1"
        ),
    )

    users_route.update_user_me(
        session=object(),
        user_in=UserUpdateMe(full_name="Name"),
        current_user=SimpleNamespace(id=user_id),
    )

    assert deleted == []
