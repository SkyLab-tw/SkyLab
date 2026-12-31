"""課程環境（老師管理、有版本、每位學生一份）的業務邏輯。

路由只負責權限與參數，這裡處理設定驗證、機器／連線／對外服務的落地、
序列化、發布雜湊、引用盤點與環境文件。
"""

import asyncio
import copy
import hashlib
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, delete, func, select

from app.core.authorizers import (
    can_bypass_teaching_ownership,
    require_teaching_access,
)
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    AuditAction,
    CourseEnvironment,
    CourseEnvironmentEdge,
    CourseEnvironmentFile,
    CourseEnvironmentNode,
    CourseEnvironmentPublication,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    QuickPracticeSession,
    TeachingClass,
    User,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.base import get_datetime_utc
from app.models.trash import with_trashed
from app.repositories import vm_template as vm_template_repo
from app.schemas.course_environment import (
    EnvironmentBasicsIn,
    EnvironmentCreate,
    EnvironmentDraftIn,
    EnvironmentEdgeIn,
    EnvironmentNodeIn,
    EnvironmentPublicationIn,
)
from app.services import quick_practice
from app.services.course_environment import upload_store
from app.services.course_environment.publish_errors import publish_validation_message
from app.services.proxmox import proxmox_service
from app.services.recycle_bin.core import mark_trashed
from app.services.teaching import course_publication_service
from app.services.teaching.class_network_service import network_segments
from app.services.user import audit_service

logger = logging.getLogger(__name__)

# 與班級任務檔同一套做法：檔案落在 data/ 底下，資料庫只存 storage_key
ENVIRONMENT_FILE_ROOT = (
    Path(__file__).resolve().parents[3] / "data" / "course-environment-files"
)
MAX_ENVIRONMENT_FILE_BYTES = 50 * 1024 * 1024


# --- 查詢與權限 ----------------------------------------------------------------


def get_environment(
    session: Session, current_user: User, environment_id: uuid.UUID
) -> CourseEnvironment:
    item = session.get(CourseEnvironment, environment_id)
    if item is None:
        raise NotFoundError(t("course_env.not_found"))
    require_teaching_access(current_user, item.owner_id)
    return item


def environment_owner(
    session: Session, environment: CourseEnvironment, current_user: User
) -> User:
    """來源可見性一律以環境擁有者判斷。

    管理員代為編輯或發布別人的環境時，不能放進擁有者自己看不到的範本；
    否則擁有者之後開課時就能整班複製一份原本無權使用的範本。
    """
    if environment.owner_id == current_user.id:
        return current_user
    return session.get(User, environment.owner_id) or current_user


def list_versions(
    session: Session, environment_id: uuid.UUID
) -> list[CourseEnvironmentVersion]:
    return list(
        session.exec(
            select(CourseEnvironmentVersion)
            .where(CourseEnvironmentVersion.environment_id == environment_id)
            .order_by(col(CourseEnvironmentVersion.version).desc())
        ).all()
    )


def latest_version(
    session: Session, environment: CourseEnvironment, *, for_update: bool = False
) -> CourseEnvironmentVersion:
    if for_update:
        # 寫入路徑先鎖住最新版本列再檢查狀態，否則另一個請求可以在檢查
        # 之後、寫入之前發布，寫入端就把已發布版本改掉了；populate_existing
        # 確保拿到的是資料庫裡的最新狀態，不是 identity map 的舊值
        version = session.exec(
            select(CourseEnvironmentVersion)
            .where(CourseEnvironmentVersion.environment_id == environment.id)
            .order_by(col(CourseEnvironmentVersion.version).desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
        if version is None:
            raise NotFoundError(t("course_env.version_not_found"))
        return version
    versions = list_versions(session, environment.id)
    if not versions:
        raise NotFoundError(t("course_env.version_not_found"))
    return versions[0]


def list_edges(session: Session, version_id: uuid.UUID) -> list[CourseEnvironmentEdge]:
    return list(
        session.exec(
            select(CourseEnvironmentEdge).where(
                CourseEnvironmentEdge.version_id == version_id
            )
        ).all()
    )


def list_files(
    session: Session, environment_id: uuid.UUID
) -> list[CourseEnvironmentFile]:
    return list(
        session.exec(
            select(CourseEnvironmentFile)
            .where(CourseEnvironmentFile.environment_id == environment_id)
            .order_by(col(CourseEnvironmentFile.created_at))
        ).all()
    )


# --- 設定驗證與落地 ------------------------------------------------------------


def validate_custom_source(
    session: Session, node: EnvironmentNodeIn, owner: User
) -> None:
    """自訂來源一樣要驗。

    以前 ``source_type="custom"`` 直接跳過檢查，等於老師可以填任何一個
    VMID 或任何一份 LXC 範本樣板，把別人的機器（含別人上傳的映像）
    當成課程來源整班複製出去。
    """
    reference = (node.custom_image_ref or "").strip()
    if node.resource_type == "qemu":
        template = vm_template_repo.get_template_by_pve_vmid(
            session=session, pve_vmid=int(reference)
        )
        if (
            template is None
            or template.status != VMTemplateStatus.ready
            or not (
                is_admin(owner)
                or vm_template_repo.is_template_visible_to_user(
                    template=template, user_id=owner.id
                )
            )
        ):
            raise BadRequestError(t("course_env.template_not_ready", name=node.name))
        if template.resource_type.lower() != "qemu":
            raise BadRequestError(t("course_env.type_mismatch", name=node.name))
        return
    if reference not in proxmox_service.get_lxc_template_node_map():
        raise BadRequestError(t("course_env.lxc_image_not_found", name=node.name))


def validate_configuration(
    session: Session,
    nodes: list[EnvironmentNodeIn],
    edges: list[EnvironmentEdgeIn],
    publications: list[EnvironmentPublicationIn] | None = None,
    *,
    owner: User,
) -> None:
    if len({node.node_key for node in nodes}) != len(nodes):
        raise BadRequestError(t("course_env.duplicate_node_key"))
    for node in nodes:
        if node.source_type == "custom":
            validate_custom_source(session, node, owner)
            continue
        template = session.get(VMTemplate, node.source_template_id)
        # 範本 UUID 不是秘密（快速練習清單就看得到），所以和自訂來源一樣要
        # 確認擁有者看得到這份範本；訊息不區分「不存在」與「看不到」。
        if (
            template is None
            or template.status != VMTemplateStatus.ready
            or not (
                is_admin(owner)
                or vm_template_repo.is_template_visible_to_user(
                    template=template, user_id=owner.id
                )
            )
        ):
            raise BadRequestError(t("course_env.template_not_ready", name=node.name))
        expected = "lxc" if template.resource_type.lower() == "lxc" else "qemu"
        if node.resource_type != expected:
            raise BadRequestError(t("course_env.type_mismatch", name=node.name))
    node_keys = {node.node_key for node in nodes}
    # 每條連線實際授予的方向：單向一個，雙向兩個。以此比對才抓得到
    # 「A→B 單向」被「A↔B 雙向」涵蓋、或「A↔B」與「B↔A」互為同一件事。
    granted: dict[tuple[str, str], list[tuple[str, int | None]]] = {}
    for edge in edges:
        if (
            edge.source_node_key not in node_keys
            or edge.target_node_key not in node_keys
        ):
            raise BadRequestError(t("course_env.edge_unknown_node"))
        pairs = [(edge.source_node_key, edge.target_node_key)]
        if edge.direction == "bidirectional":
            pairs.append((edge.target_node_key, edge.source_node_key))
        for pair in pairs:
            for protocol, port in granted.get(pair, []):
                # 舊資料的 "any" 不分協定與 port，與同一組機器的任何規則重疊
                if (
                    protocol == "any"
                    or edge.protocol == "any"
                    or (protocol, port) == (edge.protocol, edge.port)
                ):
                    raise BadRequestError(
                        t(
                            "course_env.overlapping_edge",
                            source=pair[0],
                            target=pair[1],
                        )
                    )
            granted.setdefault(pair, []).append((edge.protocol, edge.port))

    # 網址前綴可以重複：開課時每條發布各自接一串不同的亂碼，不會撞網域
    seen_publications: set[tuple[str, int, str]] = set()
    for publication in publications or []:
        if publication.node_key not in node_keys:
            raise BadRequestError(t("course_env.publication_unknown_node"))
        signature = (publication.node_key, publication.port, publication.protocol)
        if signature in seen_publications:
            raise BadRequestError(
                t("course_env.duplicate_publication", port=publication.port)
            )
        seen_publications.add(signature)


def replace_nodes(
    session: Session,
    version: CourseEnvironmentVersion,
    nodes: list[EnvironmentNodeIn],
    edges: list[EnvironmentEdgeIn],
    publications: list[EnvironmentPublicationIn] | None = None,
    *,
    owner: User,
) -> None:
    validate_configuration(session, nodes, edges, publications, owner=owner)
    session.exec(
        delete(CourseEnvironmentPublication).where(
            col(CourseEnvironmentPublication.version_id) == version.id
        )
    )
    session.exec(
        delete(CourseEnvironmentEdge).where(
            col(CourseEnvironmentEdge.version_id) == version.id
        )
    )
    session.exec(
        delete(CourseEnvironmentNode).where(
            col(CourseEnvironmentNode.version_id) == version.id
        )
    )
    for index, node in enumerate(nodes):
        session.add(
            CourseEnvironmentNode(
                version_id=version.id,
                sort_order=index,
                **node.model_dump(),
            )
        )
    for edge in edges:
        session.add(CourseEnvironmentEdge(version_id=version.id, **edge.model_dump()))
    for index, publication in enumerate(publications or []):
        session.add(
            CourseEnvironmentPublication(
                version_id=version.id,
                sort_order=index,
                **publication.model_dump(),
            )
        )


def _require_environment_name(name: str) -> None:
    # schema 只擋空字串，全空白名稱 strip 後會變成空字串，寫入前先擋
    if not name.strip():
        raise BadRequestError(t("course_env.name_required"))


def assign_environment_fields(
    environment: CourseEnvironment, body: EnvironmentCreate
) -> None:
    """把表單的名稱、用途與提供方式寫到環境列上。"""
    _require_environment_name(body.name)
    environment.name = body.name.strip()
    environment.description = body.description
    environment.usage_scope = body.usage_scope
    # 沒帶這個欄位就不動現值：編輯器不提供同時上限，草稿發布時帶來的
    # null 是「沒設定」而不是「要清空」；只有明帶（設值或明帶 null）才覆寫
    if "max_concurrent_sessions" in body.model_fields_set:
        environment.max_concurrent_sessions = body.max_concurrent_sessions


def replace_configuration(
    session: Session,
    version: CourseEnvironmentVersion,
    body: EnvironmentCreate,
    *,
    owner: User,
) -> None:
    """依表單改寫機器／連線／對外服務與互通政策；不 flush、不 commit。

    ``owner``：來源範本的可見性以這位使用者判斷。
    """
    replace_nodes(
        session, version, body.nodes, body.edges, body.publications, owner=owner
    )
    version.peer_policy = body.peer_policy


def config_row(model: Any) -> dict[str, Any]:
    """發布雜湊用：去掉資料列自己的 id 與所屬版本，只留設定內容。"""
    return {
        key: value
        for key, value in model.model_dump().items()
        if key not in {"id", "version_id"}
    }


def configuration_hash(
    version: CourseEnvironmentVersion,
    nodes: list[Any],
    edges: list[Any],
    publications: list[Any],
) -> str:
    payload: dict[str, Any] = {
        "peer_policy": version.peer_policy,
        "nodes": [config_row(node) for node in nodes],
        "edges": [config_row(edge) for edge in edges],
        "publications": [config_row(item) for item in publications],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode()
    ).hexdigest()


# --- 序列化 --------------------------------------------------------------------


def serialize_version(
    session: Session,
    environment: CourseEnvironment,
    version: CourseEnvironmentVersion,
) -> dict[str, Any]:
    nodes = quick_practice.nodes_for_version(session, version_id=version.id)
    edges = list_edges(session, version.id)
    publications = course_publication_service.list_for_version(
        session, version_id=version.id
    )
    class_count = session.exec(
        select(func.count(col(TeachingClass.id))).where(
            col(TeachingClass.course_version_id) == version.id
        )
    ).one()
    return {
        "id": environment.id,
        "version_id": version.id,
        "owner_id": environment.owner_id,
        "name": environment.name,
        "description": environment.description,
        "usage_scope": environment.usage_scope,
        "max_concurrent_sessions": environment.max_concurrent_sessions,
        "files": [
            {
                "id": item.id,
                "filename": item.filename,
                "size_bytes": item.size_bytes,
                "created_at": item.created_at,
            }
            for item in list_files(session, environment.id)
        ],
        "version": version.version,
        "status": version.status,
        "configuration_hash": version.configuration_hash,
        "draft_data": version.draft_data or None,
        "created_at": environment.created_at,
        "updated_at": environment.updated_at,
        "published_at": version.published_at,
        "classes": int(class_count or 0),
        "peer_policy": version.peer_policy,
        # 舊資料列可能存著 custom_unprivileged=False，但建機一律非特權：回傳實際會建
        # 出來的樣子，編輯器把它原樣送回來存檔時也才不會被拒絕
        "nodes": [{**node.model_dump(), "custom_unprivileged": True} for node in nodes],
        "edges": [edge.model_dump() for edge in edges],
        "publications": [item.model_dump() for item in publications],
        "per_student": {
            "machines": len(nodes),
            "cpu_cores": sum(node.cpu for node in nodes),
            "memory_mb": sum(node.memory_mb for node in nodes),
            "disk_gb": sum(node.disk_gb for node in nodes),
            "ip_count": len(nodes),
            # 與班級容量計算同一套拆法（逗號與 / 都算分隔）
            "network_count": len(
                {name for node in nodes for name in network_segments(node.network)}
            ),
        },
    }


def serialize_latest(
    session: Session, environment: CourseEnvironment
) -> dict[str, Any]:
    return serialize_version(session, environment, latest_version(session, environment))


# --- 列表 ----------------------------------------------------------------------


def list_environments(session: Session, current_user: User) -> list[dict[str, Any]]:
    query = select(CourseEnvironment).order_by(col(CourseEnvironment.updated_at).desc())
    if not can_bypass_teaching_ownership(current_user):
        query = query.where(CourseEnvironment.owner_id == current_user.id)
    return [
        serialize_latest(session, environment)
        for environment in session.exec(query).all()
    ]


def list_published_environments(
    session: Session, current_user: User
) -> list[dict[str, Any]]:
    result = []
    query = (
        select(CourseEnvironment)
        .where(col(CourseEnvironment.usage_scope).in_(["course", "both"]))
        .order_by(col(CourseEnvironment.updated_at).desc())
    )
    if not can_bypass_teaching_ownership(current_user):
        query = query.where(CourseEnvironment.owner_id == current_user.id)
    for environment in session.exec(query).all():
        versions = list_versions(session, environment.id)
        published = next(
            (
                version
                for version in versions
                if version.status == CourseEnvironmentVersionStatus.published
            ),
            None,
        )
        if published:
            result.append(serialize_version(session, environment, published))
    return result


# --- 草稿與編輯 ----------------------------------------------------------------


def _draft_display_name(body: EnvironmentDraftIn) -> str | None:
    """草稿快照裡的名稱：configuration 優先，editor 備用；空白視為沒給。"""
    for section in (body.configuration, body.editor):
        if isinstance(section, dict):
            name = section.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()[:255]
    return None


def _find_draft_by_request_id(
    session: Session, owner: User, draft_id: uuid.UUID | None
) -> CourseEnvironment | None:
    """依前端的 draft_id 找同一位擁有者先前建好的草稿。

    draft_id 是重試用的請求識別，不是環境主鍵：第一次 POST 已提交但
    回應遺失時，重試會帶同一個 draft_id 來，存放在
    ``draft_request_id`` 的列可以據此續寫同一份草稿，而不是再建一份
    孤立的。查詢預設看不到回收桶裡的列，所以已刪除的草稿不會被回傳；
    撞到部分唯一索引時的那條路徑見 ``create_draft``。
    """
    if draft_id is None:
        return None
    return session.exec(
        select(CourseEnvironment).where(
            CourseEnvironment.owner_id == owner.id,
            CourseEnvironment.draft_request_id == draft_id,
        )
    ).first()


def create_draft(
    session: Session, owner: User, body: EnvironmentDraftIn
) -> dict[str, Any]:
    existing = _find_draft_by_request_id(session, owner, body.draft_id)
    if existing is not None:
        return save_draft(session, existing, body)
    # 新資料列的 id 一律由伺服器產生，draft_id 只存成請求識別
    environment = CourseEnvironment(
        id=uuid.uuid4(),
        owner_id=owner.id,
        draft_request_id=body.draft_id,
        name=_draft_display_name(body) or "",
    )
    version = CourseEnvironmentVersion(
        environment_id=environment.id, version=1, draft_data=body.model_dump(mode="json")
    )
    session.add(environment)
    session.add(version)
    try:
        session.commit()
    except IntegrityError:
        # 兩個請求同時用同一個 draft_id 建草稿：先查的那一步都沒看到，
        # 後 commit 的一方撞到（擁有者、draft_request_id）的唯一索引。
        # 回復後回傳先建好的那一份續寫；找不到既有列表示是別的約束，
        # 原樣重新拋出，不吞掉。
        session.rollback()
        existing = _find_draft_by_request_id(session, owner, body.draft_id)
        if existing is not None:
            return save_draft(session, existing, body)
        raise
    return serialize_version(session, environment, version)


def save_draft(
    session: Session, environment: CourseEnvironment, body: EnvironmentDraftIn
) -> dict[str, Any]:
    version = latest_version(session, environment, for_update=True)
    if version.status != CourseEnvironmentVersionStatus.draft:
        raise BadRequestError(t("course_env.published_immutable"))
    version.draft_data = body.model_dump(mode="json")
    # 名稱同步到環境列：回收桶與稽核用的是 environment.name，
    # 只存 draft_data 的話未發布草稿在那裡會是空白
    if (name := _draft_display_name(body)) is not None:
        environment.name = name
    environment.updated_at = get_datetime_utc()
    session.add(version)
    session.add(environment)
    session.commit()
    return serialize_version(session, environment, version)


def create_environment(
    session: Session, owner: User, body: EnvironmentCreate
) -> dict[str, Any]:
    _require_environment_name(body.name)
    environment = CourseEnvironment(
        owner_id=owner.id,
        name=body.name.strip(),
        description=body.description,
        usage_scope=body.usage_scope,
        max_concurrent_sessions=body.max_concurrent_sessions,
    )
    version = CourseEnvironmentVersion(environment_id=environment.id, version=1)
    session.add(environment)
    session.add(version)
    session.flush()
    replace_configuration(session, version, body, owner=owner)
    session.commit()
    return serialize_version(session, environment, version)


def update_environment(
    session: Session,
    environment: CourseEnvironment,
    body: EnvironmentCreate,
    current_user: User,
) -> dict[str, Any]:
    version = latest_version(session, environment, for_update=True)
    if version.status != CourseEnvironmentVersionStatus.draft:
        raise BadRequestError(t("course_env.published_immutable"))
    assign_environment_fields(environment, body)
    environment.updated_at = get_datetime_utc()
    replace_configuration(
        session,
        version,
        body,
        owner=environment_owner(session, environment, current_user),
    )
    version.draft_data = None
    session.add(version)
    session.add(environment)
    session.commit()
    return serialize_version(session, environment, version)


def update_basics(
    session: Session, environment: CourseEnvironment, body: EnvironmentBasicsIn
) -> dict[str, Any]:
    """調整名稱、用途與提供方式，不需要開新版本。

    改成不提供給學生只影響「還沒啟動」的人：已經在跑的練習 Session 照自己的
    期限走完。若最新版本還帶著草稿快照，連草稿一起改，免得之後發布又把這次
    的調整蓋回去。
    """
    _require_environment_name(body.name)
    # 先鎖住版本列再改環境列：若先指派欄位，查詢前的 autoflush 會先送出
    # UPDATE course_environments，與其他寫入路徑的鎖定順序相反而互等
    version = latest_version(session, environment, for_update=True)
    environment.name = body.name.strip()
    environment.description = body.description
    environment.usage_scope = body.usage_scope
    # 同時上限照「沒帶就不動、明帶才覆寫」處理：基礎資訊表單不提供
    # 這個欄位時，發布後已設好的上限不會被誤清
    if "max_concurrent_sessions" in body.model_fields_set:
        environment.max_concurrent_sessions = body.max_concurrent_sessions
    if version.draft_data:
        # 複製一份再改：JSON 欄位就地修改不會被 ORM 偵測到，不會寫回
        draft = copy.deepcopy(version.draft_data)
        fields = {
            "name": environment.name,
            "description": environment.description,
            "usage_scope": body.usage_scope,
        }
        if "max_concurrent_sessions" in body.model_fields_set:
            fields["max_concurrent_sessions"] = body.max_concurrent_sessions
        if isinstance(draft.get("configuration"), dict):
            draft["configuration"].update(fields)
        if isinstance(draft.get("editor"), dict):
            draft["editor"].update(
                {
                    "name": environment.name,
                    "description": environment.description,
                    "usageScope": body.usage_scope,
                }
            )
        version.draft_data = draft
        session.add(version)
    environment.updated_at = get_datetime_utc()
    session.add(environment)
    session.commit()
    return serialize_version(session, environment, version)


# --- 發布 ----------------------------------------------------------------------


def publish(
    session: Session, environment: CourseEnvironment, current_user: User
) -> dict[str, Any]:
    owner = environment_owner(session, environment, current_user)
    version = latest_version(session, environment, for_update=True)
    if version.status != CourseEnvironmentVersionStatus.draft:
        raise BadRequestError(t("course_env.only_draft_publishable"))
    if version.draft_data:
        draft = EnvironmentDraftIn.model_validate(version.draft_data)
        try:
            # 草稿的 configuration 來自編輯器，它不提供同時上限、固定送
            # null：發布時把 null 視為「沒帶」，保留經 API 設過的上限；
            # 明帶整數才會覆寫（見 assign_environment_fields）
            configuration = dict(draft.configuration)
            if configuration.get("max_concurrent_sessions") is None:
                configuration.pop("max_concurrent_sessions", None)
            body = EnvironmentCreate.model_validate(configuration)
        except ValidationError as exc:
            # pydantic 的原文是英文加欄位路徑，換成老師看得懂的一句話
            raise BadRequestError(
                publish_validation_message(exc, draft.configuration)
            ) from exc
        if not body.name.strip():
            raise BadRequestError(t("course_env.publish_name_required"))
        assign_environment_fields(environment, body)
        replace_configuration(session, version, body, owner=owner)
        session.flush()
        version.draft_data = None
    elif not environment.name.strip():
        # 經 POST / PUT 存下來的版本沒有 draft_data，名稱只能靠環境列檢查
        raise BadRequestError(t("course_env.publish_name_required"))
    nodes = quick_practice.nodes_for_version(session, version_id=version.id)
    for node in nodes:
        # 以前經 API 存下來、還沒發布的特權設定：建機一律非特權，發布的內容
        # （與雜湊）跟著改成實際會建出來的樣子
        if not node.custom_unprivileged:
            logger.warning(
                "Environment version %s node %s was stored as privileged; "
                "publishing it as unprivileged",
                version.id,
                node.node_key,
            )
            node.custom_unprivileged = True
            session.add(node)
    edges = list_edges(session, version.id)
    publications = course_publication_service.list_for_version(
        session, version_id=version.id
    )
    validate_configuration(
        session,
        [EnvironmentNodeIn.model_validate(node.model_dump()) for node in nodes],
        [EnvironmentEdgeIn.model_validate(edge.model_dump()) for edge in edges],
        [
            EnvironmentPublicationIn.model_validate(item.model_dump())
            for item in publications
        ],
        owner=owner,
    )
    version.configuration_hash = configuration_hash(
        version, nodes, edges, publications
    )
    version.status = CourseEnvironmentVersionStatus.published
    version.published_at = get_datetime_utc()
    environment.updated_at = get_datetime_utc()
    session.add(version)
    session.add(environment)
    session.commit()
    return serialize_version(session, environment, version)


# --- 環境文件 ------------------------------------------------------------------


def remove_file_blob(storage_key: str | None) -> None:
    """刪掉磁碟上的環境文件；storage_key 一律當成 ENVIRONMENT_FILE_ROOT 底下的相對路徑。"""
    upload_store.remove_blob(ENVIRONMENT_FILE_ROOT, storage_key)


async def add_file(
    session: Session,
    environment: CourseEnvironment,
    file: UploadFile,
    uploaded_by: User,
) -> dict[str, Any]:
    """文件掛在環境身分上，換版本不會讓講義跟著消失。"""
    filename = upload_store.sanitize_upload_filename(
        file.filename,
        default="file",
        invalid_message=t("course_env.file_name_invalid"),
        too_long_message=t("course_env.file_name_too_long"),
    )
    file_id, storage_key, written = await upload_store.save_upload(
        file,
        root=ENVIRONMENT_FILE_ROOT,
        suffix=".bin",
        max_bytes=MAX_ENVIRONMENT_FILE_BYTES,
        too_large_message=t("course_env.file_too_large"),
    )

    # 上傳串流要在 event loop 上讀；寫入紀錄是同步 DB，丟到 worker thread
    return await asyncio.to_thread(
        _record_file,
        session,
        environment,
        file_id=file_id,
        filename=filename,
        storage_key=storage_key,
        size_bytes=written,
        uploaded_by=uploaded_by,
    )


def _record_file(
    session: Session,
    environment: CourseEnvironment,
    *,
    file_id: uuid.UUID,
    filename: str,
    storage_key: str,
    size_bytes: int,
    uploaded_by: User,
) -> dict[str, Any]:
    try:
        session.add(
            CourseEnvironmentFile(
                id=file_id,
                environment_id=environment.id,
                filename=filename,
                storage_key=storage_key,
                size_bytes=size_bytes,
                uploaded_by=uploaded_by.id,
            )
        )
        environment.updated_at = get_datetime_utc()
        session.add(environment)
        session.commit()
    except Exception:
        # 磁碟上的檔案已經寫好，資料庫紀錄沒存進去就沒有資料列指向它；
        # purge 路徑都依資料列刪檔，清不掉的話會永久留在磁碟上
        session.rollback()
        remove_file_blob(storage_key)
        raise
    return serialize_version(
        session, environment, latest_version(session, environment)
    )


def get_environment_file(
    session: Session,
    current_user: User,
    environment_id: uuid.UUID,
    file_id: uuid.UUID,
) -> tuple[CourseEnvironment, CourseEnvironmentFile]:
    environment = get_environment(session, current_user, environment_id)
    item = session.get(CourseEnvironmentFile, file_id)
    if item is None or item.environment_id != environment.id:
        raise NotFoundError(t("course_env.file_not_found"))
    return environment, item


def stored_file_path(item: CourseEnvironmentFile) -> Path:
    root = ENVIRONMENT_FILE_ROOT.resolve()
    stored = (root / item.storage_key).resolve()
    # storage_key 由伺服器產生，但仍然擋一次路徑跳脫，免得日後有人改成沿用檔名
    if not stored.is_relative_to(root) or not stored.is_file():
        raise NotFoundError(t("course_env.file_not_found"))
    return stored


def delete_file(
    session: Session,
    environment: CourseEnvironment,
    item: CourseEnvironmentFile,
    *,
    actor_id: uuid.UUID,
) -> dict[str, Any]:
    """使用者按刪除：文件移到資源回收桶（紀錄與磁碟上的檔案都留著），30 天內可還原。"""
    mark_trashed(item, actor_id=actor_id)
    session.add(item)
    environment.updated_at = get_datetime_utc()
    session.add(environment)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.recycle_bin_trash,
        details=(
            f"Moved environment file {item.filename} "
            f"({environment.name}) to the recycle bin"
        ),
        commit=False,
    )
    session.commit()
    return serialize_version(
        session, environment, latest_version(session, environment)
    )


def purge_file(session: Session, item: CourseEnvironmentFile) -> None:
    """真正刪除環境文件：紀錄與磁碟上的檔案（回收桶的永久刪除與到期清除）。"""
    storage_key = item.storage_key
    session.delete(item)
    session.commit()
    remove_file_blob(storage_key)


# --- 刪除 ----------------------------------------------------------------------


def environment_references(session: Session, environment_id: uuid.UUID) -> list[str]:
    """刪除前的引用盤點：有引用就不能硬刪，只能把提供方式收起來。"""
    version_ids = [version.id for version in list_versions(session, environment_id)]
    if not version_ids:
        return []
    reasons: list[str] = []
    class_count = session.exec(
        select(func.count(col(TeachingClass.id))).where(
            col(TeachingClass.course_version_id).in_(version_ids)
        )
    ).one()
    if int(class_count or 0):
        reasons.append(t("course_env.reason_classes_using", count=int(class_count)))
    session_count = session.exec(
        select(func.count(col(QuickPracticeSession.id))).where(
            col(QuickPracticeSession.environment_version_id).in_(version_ids)
        )
    ).one()
    if int(session_count or 0):
        reasons.append(t("course_env.reason_sessions_using", count=int(session_count)))
    return reasons


def _require_unreferenced(session: Session, environment: CourseEnvironment) -> None:
    reasons = environment_references(session, environment.id)
    if reasons:
        raise BadRequestError(
            t(
                "course_env.delete_blocked",
                reasons=t("course_env.reason_separator").join(reasons),
            )
        )


def delete_environment(
    session: Session, environment: CourseEnvironment, *, actor_id: uuid.UUID
) -> None:
    """使用者按刪除：環境移到資源回收桶，30 天內可還原；只允許沒有任何引用的環境。

    沒有下架或封存狀態：被用過的環境不想再提供快速練習，只能把套用方式收窄。
    在回收桶裡的環境到處都查不到（清單、快速練習、開課選環境），所以不會再多出引用。
    """
    # 先鎖住環境列再檢查引用：launch 取得容量鎖後也會鎖同一列才寫練習，
    # 兩邊只能有一邊先 commit；若 launch 先完成，引用計數才看得到新練習，
    # 若這邊先鎖，launch 的重讀會看到回收桶版的列而擋下。populate_existing
    # 確保檢查的是資料庫裡的最新狀態，不是呼叫端先載入的舊物件。
    locked = session.exec(
        select(CourseEnvironment)
        .where(CourseEnvironment.id == environment.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if locked is None:
        raise NotFoundError(t("course_env.not_found"))
    environment = locked
    _require_unreferenced(session, environment)
    mark_trashed(environment, actor_id=actor_id)
    session.add(environment)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.recycle_bin_trash,
        details=f"Moved course environment {environment.name} to the recycle bin",
        commit=False,
    )
    session.commit()


def purge_environment(session: Session, environment: CourseEnvironment) -> None:
    """硬刪除（回收桶的永久刪除與到期清除）；仍只允許沒有任何引用的環境。"""
    _require_unreferenced(session, environment)
    # 文件列會跟著 FK CASCADE 消失，磁碟上的檔案要在 commit 後自己收；
    # 連同先前個別刪除、還躺在回收桶裡的文件一起收，否則檔案會留在磁碟上沒人管
    removed_storage_keys = list(
        session.exec(
            with_trashed(
                select(CourseEnvironmentFile.storage_key).where(
                    CourseEnvironmentFile.environment_id == environment.id
                )
            )
        ).all()
    )
    version_ids = [version.id for version in list_versions(session, environment.id)]
    if version_ids:
        session.exec(
            delete(CourseEnvironmentPublication).where(
                col(CourseEnvironmentPublication.version_id).in_(version_ids)
            )
        )
        session.exec(
            delete(CourseEnvironmentEdge).where(
                col(CourseEnvironmentEdge.version_id).in_(version_ids)
            )
        )
        session.exec(
            delete(CourseEnvironmentNode).where(
                col(CourseEnvironmentNode.version_id).in_(version_ids)
            )
        )
        session.exec(
            delete(CourseEnvironmentVersion).where(
                col(CourseEnvironmentVersion.id).in_(version_ids)
            )
        )
    session.delete(environment)
    session.commit()
    for storage_key in removed_storage_keys:
        remove_file_blob(storage_key)
