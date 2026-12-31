"""Drafts accept incomplete input; publication still validates configuration."""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routes import course_environments as routes
from app.exceptions import BadRequestError
from app.models import (
    AuditLog,
    CourseEnvironment,
    CourseEnvironmentEdge,
    CourseEnvironmentFile,
    CourseEnvironmentNode,
    CourseEnvironmentPublication,
    CourseEnvironmentVersion,
    QuickPracticeSession,
    TeachingClass,
    User,
    VMTemplate,
)
from app.schemas.course_environment import EnvironmentDraftIn, EnvironmentNodeIn
from app.services.course_environment import environment_service


@pytest.fixture(autouse=True)
def _lxc_templates(monkeypatch):
    """自訂 LXC 來源現在會驗映像是否存在，這裡給一份固定的節點對照表。"""
    monkeypatch.setattr(
        environment_service.proxmox_service,
        "get_lxc_template_node_map",
        lambda: {"local:vztmpl/debian.tar.zst": {"pve"}},
    )


@pytest.fixture
def workspace(monkeypatch):
    user = SimpleNamespace(id=uuid.uuid4())
    environment = CourseEnvironment(owner_id=user.id, name="previous")
    version = CourseEnvironmentVersion(environment_id=environment.id, version=1)
    session = Mock()
    monkeypatch.setattr(
        environment_service, "get_environment", lambda *args: environment
    )
    monkeypatch.setattr(
        environment_service, "latest_version", lambda *args, **kwargs: version
    )
    monkeypatch.setattr(
        environment_service, "serialize_version", lambda *args: {"id": environment.id}
    )
    return user, environment, version, session


def test_incomplete_draft_is_saved_without_touching_deployable_configuration(workspace):
    user, environment, version, session = workspace
    body = EnvironmentDraftIn(
        configuration={"name": "", "nodes": []}, editor={"name": "", "nodes": []}
    )
    routes.save_environment_draft(environment.id, body, session, user)
    assert (
        EnvironmentDraftIn.model_validate(version.draft_data).configuration
        == body.configuration
    )
    assert environment.name == "previous"
    session.commit.assert_called_once()


def test_incomplete_draft_cannot_publish_and_is_retained(workspace):
    user, environment, version, session = workspace
    version.draft_data = EnvironmentDraftIn(
        configuration={"name": "", "nodes": []}, editor={}
    ).model_dump(mode="json")
    original = version.draft_data
    with pytest.raises(BadRequestError):
        routes.publish_environment(environment.id, session, user)
    assert version.status == "draft"
    assert version.draft_data == original
    session.commit.assert_not_called()


def test_published_version_rejects_autosave(workspace):
    user, environment, version, session = workspace
    version.status = "published"
    with pytest.raises(BadRequestError):
        routes.save_environment_draft(
            environment.id,
            EnvironmentDraftIn(configuration={}, editor={}),
            session,
            user,
        )
    session.commit.assert_not_called()


def test_publish_materializes_latest_draft_and_clears_snapshot(workspace, monkeypatch):
    user, environment, version, session = workspace
    node = dict(
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name="web",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=1024,
        disk_gb=8,
    )
    version.draft_data = EnvironmentDraftIn(
        configuration={"name": "Latest", "nodes": [node]}, editor={}
    ).model_dump(mode="json")
    replace_nodes = Mock()
    monkeypatch.setattr(environment_service, "replace_nodes", replace_nodes)
    monkeypatch.setattr(environment_service, "is_admin", lambda _: False)
    monkeypatch.setattr(
        environment_service.quick_practice,
        "nodes_for_version",
        lambda *args, **kwargs: [EnvironmentNodeIn(**node)],
    )
    monkeypatch.setattr(environment_service, "list_edges", lambda *args: [])
    monkeypatch.setattr(
        environment_service.course_publication_service,
        "list_for_version",
        lambda *args, **kwargs: [],
    )
    routes.publish_environment(environment.id, session, user)
    assert environment.name == "Latest"
    assert version.status == "published"
    assert version.draft_data is None
    assert version.configuration_hash
    replace_nodes.assert_called_once()
    session.commit.assert_called_once()


def test_publish_records_the_peer_policy_from_the_draft(workspace, monkeypatch):
    """互通策略是規格的一部分：跟著版本走，也進 configuration_hash。"""
    user, environment, version, session = workspace
    node = dict(
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name="web",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=1024,
        disk_gb=8,
    )
    version.draft_data = EnvironmentDraftIn(
        configuration={"name": "Mesh", "nodes": [node], "peer_policy": "segment"},
        editor={},
    ).model_dump(mode="json")
    monkeypatch.setattr(environment_service, "replace_nodes", Mock())
    monkeypatch.setattr(environment_service, "is_admin", lambda _: False)
    monkeypatch.setattr(
        environment_service.quick_practice,
        "nodes_for_version",
        lambda *args, **kwargs: [EnvironmentNodeIn(**node)],
    )
    monkeypatch.setattr(environment_service, "list_edges", lambda *args: [])
    monkeypatch.setattr(
        environment_service.course_publication_service,
        "list_for_version",
        lambda *args, **kwargs: [],
    )

    routes.publish_environment(environment.id, session, user)

    assert version.peer_policy == "segment"


def test_a_draft_without_a_policy_publishes_as_explicit(workspace, monkeypatch):
    """舊草稿沒有這個欄位：預設隔離，寧可少開也不要把整段網路打通。"""
    user, environment, version, session = workspace
    node = dict(
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name="web",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=1024,
        disk_gb=8,
    )
    version.peer_policy = "segment"
    version.draft_data = EnvironmentDraftIn(
        configuration={"name": "Old", "nodes": [node]}, editor={}
    ).model_dump(mode="json")
    monkeypatch.setattr(environment_service, "replace_nodes", Mock())
    monkeypatch.setattr(environment_service, "is_admin", lambda _: False)
    monkeypatch.setattr(
        environment_service.quick_practice,
        "nodes_for_version",
        lambda *args, **kwargs: [EnvironmentNodeIn(**node)],
    )
    monkeypatch.setattr(environment_service, "list_edges", lambda *args: [])
    monkeypatch.setattr(
        environment_service.course_publication_service,
        "list_for_version",
        lambda *args, **kwargs: [],
    )

    routes.publish_environment(environment.id, session, user)

    assert version.peer_policy == "explicit"


_DRAFT_TABLES = [
    User.__table__,  # type: ignore[attr-defined]
    VMTemplate.__table__,  # type: ignore[attr-defined]
    CourseEnvironment.__table__,  # type: ignore[attr-defined]
    CourseEnvironmentVersion.__table__,  # type: ignore[attr-defined]
    CourseEnvironmentNode.__table__,  # type: ignore[attr-defined]
    CourseEnvironmentEdge.__table__,  # type: ignore[attr-defined]
    CourseEnvironmentPublication.__table__,  # type: ignore[attr-defined]
    CourseEnvironmentFile.__table__,  # type: ignore[attr-defined]
    TeachingClass.__table__,  # type: ignore[attr-defined]
    QuickPracticeSession.__table__,  # type: ignore[attr-defined]
    AuditLog.__table__,  # type: ignore[attr-defined]
]


@pytest.fixture
def draft_db():
    # 記憶體 SQLite 走真的查詢：重試去重靠 draft_request_id 查表，
    # 用 Mock 固定 session.get 查得到既有列驗證不到這條路徑。
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine, tables=_DRAFT_TABLES)
    with Session(engine) as session:
        yield session


def test_retry_creation_with_frontend_draft_id_reuses_environment(draft_db):
    # 前端送的 draft_id 是自己產生的請求識別，不是環境主鍵：第一次
    # POST 已提交但回應遺失時，同一個 draft_id 重送要續寫同一份草稿，
    # 而不是再建一份。主鍵由伺服器產生，兩次回傳的 id 要相同。
    user = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")
    draft_id = uuid.uuid4()
    first = routes.create_environment_draft(
        EnvironmentDraftIn(
            configuration={"name": "First"}, editor={}, draft_id=draft_id
        ),
        draft_db,
        user,
    )
    second = routes.create_environment_draft(
        EnvironmentDraftIn(
            configuration={"name": "Second"}, editor={}, draft_id=draft_id
        ),
        draft_db,
        user,
    )
    assert second["id"] == first["id"]
    assert first["id"] != draft_id
    assert second["draft_data"]["configuration"] == {"name": "Second"}
    assert len(draft_db.exec(select(CourseEnvironment)).all()) == 1
    assert len(
        draft_db.exec(select(CourseEnvironmentVersion)).all()
    ) == 1


def test_retry_creation_by_environment_id_checks_access(draft_db, monkeypatch):
    # 用環境主鍵重送（續寫既有草稿）時，路由要經過 get_environment
    # 的權限檢查才能存檔。
    user = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")
    created = routes.create_environment_draft(
        EnvironmentDraftIn(
            configuration={"name": "First"}, editor={}, draft_id=uuid.uuid4()
        ),
        draft_db,
        user,
    )
    original_get_environment = environment_service.get_environment
    checked: list[tuple] = []

    def recording_get_environment(session, current_user, environment_id):
        checked.append((session, current_user, environment_id))
        return original_get_environment(session, current_user, environment_id)

    monkeypatch.setattr(
        environment_service, "get_environment", recording_get_environment
    )
    result = routes.create_environment_draft(
        EnvironmentDraftIn(
            configuration={"name": "Second"}, editor={}, draft_id=created["id"]
        ),
        draft_db,
        user,
    )
    assert checked == [(draft_db, user, created["id"])]
    assert result["id"] == created["id"]
    assert result["draft_data"]["configuration"] == {"name": "Second"}
