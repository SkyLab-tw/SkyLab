"""使用者 repository（記憶體 SQLite，不碰共用庫）。"""

from collections.abc import Iterator

import pytest
from pwdlib.hashers.bcrypt import BcryptHasher
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.security import verify_password
from app.models import User, UserRole
from app.repositories import user as user_repo
from app.schemas import UserCreate, UserUpdate
from tests.utils.utils import random_email, random_lower_string


@pytest.fixture()
def db() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def test_create_user(db: Session) -> None:
    email = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=email, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    user_id = user.id
    # 丟出 session 後重新讀回，驗證的是資料庫裡的列而非記憶體中的物件；
    # 只看屬性是否存在抓不到明文存進 hashed_password 的錯誤。
    db.expunge(user)
    stored = db.get(User, user_id)
    assert stored is not None
    assert stored is not user
    assert stored.email == email
    assert stored.hashed_password != password
    verified, _ = verify_password(password, stored.hashed_password)
    assert verified
    wrong_verified, _ = verify_password("not-the-password", stored.hashed_password)
    assert not wrong_verified


def test_authenticate_user(db: Session) -> None:
    email = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=email, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    authenticated_user = user_repo.authenticate(session=db, email=email, password=password)
    assert authenticated_user
    assert user.email == authenticated_user.email


def test_not_authenticate_user(db: Session) -> None:
    email = random_email()
    password = random_lower_string()
    user = user_repo.authenticate(session=db, email=email, password=password)
    assert user is None


def test_check_if_user_is_active(db: Session) -> None:
    email = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=email, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    assert user.is_active is True


def test_check_if_user_is_active_inactive(db: Session) -> None:
    email = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=email, password=password, is_active=False)
    user = user_repo.create_user(session=db, user_create=user_in)
    assert user.is_active is False


def test_check_if_user_is_superuser(db: Session) -> None:
    email = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=email, password=password, role=UserRole.admin)
    user = user_repo.create_user(session=db, user_create=user_in)
    assert user.is_superuser is True


def test_check_if_user_is_superuser_normal_user(db: Session) -> None:
    username = random_email()
    password = random_lower_string()
    user_in = UserCreate(email=username, password=password)
    user = user_repo.create_user(session=db, user_create=user_in)
    assert user.is_superuser is False


def test_get_user(db: Session) -> None:
    password = random_lower_string()
    username = random_email()
    user_in = UserCreate(email=username, password=password, role=UserRole.admin)
    user = user_repo.create_user(session=db, user_create=user_in)
    # 先把預期值存成一般資料，再把物件丟出 session：直接 db.get 會從
    # identity map 拿到同一個物件，等於拿物件和自己比，驗不到讀回資料庫。
    expected_id = user.id
    db.expunge(user)
    user_2 = db.get(User, expected_id)
    assert user_2 is not None
    assert user_2 is not user
    assert user_2.id == expected_id
    assert user_2.email == username
    assert user_2.role == UserRole.admin
    assert user_2.is_superuser is True
    assert user_2.is_active is True
    verified, _ = verify_password(password, user_2.hashed_password)
    assert verified


def test_update_user(db: Session) -> None:
    password = random_lower_string()
    email = random_email()
    user_in = UserCreate(email=email, password=password, role=UserRole.admin)
    user = user_repo.create_user(session=db, user_create=user_in)
    user_id = user.id
    new_password = random_lower_string()
    assert new_password != password
    user_in_update = UserUpdate(password=new_password)
    if user_id is not None:
        user_repo.update_user(session=db, db_user=user, user_in=user_in_update)
    # 更新後把所有物件丟出 session 再重新讀回，否則 db.get 仍是記憶體中
    # 的同一個物件，看不到欄位是否真的寫進資料庫。
    db.expunge_all()
    user_2 = db.get(User, user_id)
    assert user_2 is not None
    assert user_2 is not user
    assert user_2.email == email
    assert user_2.token_version == 1
    verified, _ = verify_password(new_password, user_2.hashed_password)
    assert verified
    old_verified, _ = verify_password(password, user_2.hashed_password)
    assert not old_verified


def test_authenticate_user_with_bcrypt_upgrades_to_argon2(db: Session) -> None:
    """Test that a user with bcrypt password hash gets upgraded to argon2 on login."""
    email = random_email()
    password = random_lower_string()

    # Create a bcrypt hash directly (simulating legacy password)
    bcrypt_hasher = BcryptHasher()
    bcrypt_hash = bcrypt_hasher.hash(password)
    assert bcrypt_hash.startswith("$2")  # bcrypt hashes start with $2

    # Create user with bcrypt hash directly in the database
    user = User(email=email, hashed_password=bcrypt_hash)
    db.add(user)
    db.commit()
    db.refresh(user)

    # Verify the hash is bcrypt before authentication
    assert user.hashed_password.startswith("$2")

    # Authenticate - this should upgrade the hash to argon2
    authenticated_user = user_repo.authenticate(session=db, email=email, password=password)
    assert authenticated_user
    assert authenticated_user.email == email

    db.refresh(authenticated_user)

    # Verify the hash was upgraded to argon2
    assert authenticated_user.hashed_password.startswith("$argon2")

    verified, updated_hash = verify_password(
        password, authenticated_user.hashed_password
    )
    assert verified
    # Should not need another update since it's already argon2
    assert updated_hash is None
