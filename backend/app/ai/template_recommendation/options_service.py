"""AI 範本推薦的候選資源清單（GPU、節點、OS／應用範本）與其短期快取。

這裡全是同步的 PVE／DB 呼叫；路由一律用 ``asyncio.to_thread`` 丟到 worker
thread 執行，不可在 event loop 上直接呼叫。
"""

from __future__ import annotations

import asyncio
import logging
import math
from copy import deepcopy
from datetime import datetime
from time import monotonic
from typing import Any

from sqlmodel import Session

from app.ai.template_recommendation.node_service import (
    build_resource_option_bundle,
    load_live_device_nodes,
)
from app.ai.template_recommendation.recommendation_service import parse_duration_days
from app.ai.template_recommendation.schemas import ChatRequest
from app.ai.utils import clean_prompt_text
from app.core.permissions import Permission, has_permission
from app.infrastructure.proxmox import get_connection_id_for_node
from app.models import User
from app.repositories import vm_template as vm_template_repo
from app.schemas.gpu import GPUSummary
from app.services.proxmox import gpu_assignment_service, gpu_service
from app.services.template import template_service

logger = logging.getLogger(__name__)

GPU_OPTIONS_CACHE_TTL_SECONDS = 20.0
LIVE_NODES_CACHE_TTL_SECONDS = 15.0
RESOURCE_OPTIONS_CACHE_TTL_SECONDS = 300.0
# 應用範本目錄讀取失敗（PVE 掛掉）時也短暫快取空清單，避免每個請求都重打 PVE
APPLICATION_TEMPLATES_FAILURE_TTL_SECONDS = 30.0
_gpu_options_cache: dict[str, Any] = {"at": 0.0, "items": []}
_live_nodes_cache: dict[str, Any] = {"at": 0.0, "items": []}
_base_resource_options_cache: dict[str, Any] = {"at": 0.0, "items": None}
_application_templates_cache: dict[str, Any] = {"at": 0.0, "items": None}


def get_base_gpu_options_cached() -> list[dict[str, Any]]:
    now = monotonic()
    cached_at = float(_gpu_options_cache.get("at") or 0.0)
    cached_items = list(_gpu_options_cache.get("items") or [])
    if cached_items and (now - cached_at) <= GPU_OPTIONS_CACHE_TTL_SECONDS:
        return [dict(item) for item in cached_items]

    fresh_items = [
        item.model_dump(mode="json") for item in gpu_service.list_gpu_options()
    ]
    _gpu_options_cache["at"] = now
    _gpu_options_cache["items"] = fresh_items
    return [dict(item) for item in fresh_items]


def get_live_device_nodes_cached() -> list[Any]:
    now = monotonic()
    cached_at = float(_live_nodes_cache.get("at") or 0.0)
    cached_items = list(_live_nodes_cache.get("items") or [])
    if cached_at > 0 and (now - cached_at) <= LIVE_NODES_CACHE_TTL_SECONDS:
        return [item.model_copy() for item in cached_items]

    fresh_items = load_live_device_nodes()
    _live_nodes_cache["at"] = now
    _live_nodes_cache["items"] = fresh_items
    return [item.model_copy() for item in fresh_items]


async def get_live_device_nodes_safely() -> list[Any]:
    try:
        return await asyncio.to_thread(get_live_device_nodes_cached)
    except Exception as exc:
        logger.warning("Unable to refresh live nodes for AI recommendation: %s", exc)
        return []


def get_base_resource_options_cached() -> dict[str, Any]:
    now = monotonic()
    cached_at = float(_base_resource_options_cache.get("at") or 0.0)
    cached_items = _base_resource_options_cache.get("items")
    if (
        cached_items is not None
        and (now - cached_at) <= RESOURCE_OPTIONS_CACHE_TTL_SECONDS
    ):
        return deepcopy(cached_items)

    # bundle 的 gpu_options 一律是空清單，實際 GPU 由 build_resource_options_with_gpu 併入
    fresh_items = build_resource_option_bundle()
    _base_resource_options_cache["at"] = now
    _base_resource_options_cache["items"] = fresh_items
    return deepcopy(fresh_items)


def build_resource_options_with_gpu(
    gpu_options: list[dict[str, Any]],
) -> dict[str, Any]:
    resource_options = get_base_resource_options_cached()
    resource_options["gpu_options"] = [dict(item) for item in gpu_options]
    return resource_options


def get_application_templates_cached(session: Session) -> list[dict[str, Any]]:
    """已開放的應用範本目錄。

    目錄與使用者無關（開放與否是範本自己的旗標），所以整個程序共用一份快取；
    來源一律由伺服器決定，不採用客戶端送來的清單，否則模型的候選會變成前端
    可以偽造的東西。
    """
    now = monotonic()
    cached_at = float(_application_templates_cache.get("at") or 0.0)
    cached_items = _application_templates_cache.get("items")
    cached_ttl = float(
        _application_templates_cache.get("ttl") or RESOURCE_OPTIONS_CACHE_TTL_SECONDS
    )
    if cached_items is not None and (now - cached_at) <= cached_ttl:
        return deepcopy(cached_items)
    try:
        catalog = template_service.list_student_catalog(session=session)
    except Exception as exc:  # PVE 失敗不該擋住建議
        logger.warning("Unable to load the application template catalog: %s", exc)
        _application_templates_cache["at"] = now
        _application_templates_cache["items"] = []
        _application_templates_cache["ttl"] = APPLICATION_TEMPLATES_FAILURE_TTL_SECONDS
        return []
    items = [
        {
            "template_id": item.pve_vmid,
            # name／description 由老師自由輸入，會原樣進每位使用者的 prompt：
            # 先清控制 token，description 再壓成一行並截短
            "name": " ".join(clean_prompt_text(item.name or "").split()),
            "description": " ".join(
                clean_prompt_text(item.description or "").split()
            )[:200],
            "resource_type": item.resource_type,
            # 來源所在節點：GPU 只能掛在同一連線，挑來源與挑卡都要用得上
            "node": item.node,
            # 是否 Windows 來源（由 ostype 算出）：名稱不含 windows 的
            # 範本也靠這個欄位分辨，不可只看名稱猜
            "is_windows": bool(item.is_windows),
            "cores": item.cores,
            "memory_mb": item.memory_mb,
            "disk_gb": item.disk_gb,
            # 申請表單只在來源需要 GPU 時才顯示 GPU 欄位，規劃挑來源時要知道
            "requires_gpu": bool(item.requires_gpu),
        }
        for item in catalog
    ]
    _application_templates_cache["at"] = now
    _application_templates_cache["items"] = items
    _application_templates_cache["ttl"] = RESOURCE_OPTIONS_CACHE_TTL_SECONDS
    return deepcopy(items)


def allowed_vm_template_ids(
    session: Session,
    user: User,
    application_templates: list[dict[str, Any]],
) -> set[int]:
    """使用者實際可以拿來申請的 VM 來源 id（PVE 讀不到時回空集合）。"""
    base = get_base_resource_options_cached().get("vm_operating_systems") or []
    if not base:
        return set()
    allowed = {int(item.get("template_id") or 0) for item in base}
    if not has_permission(user, Permission.TEMPLATE_MANAGE):
        allowed -= vm_template_repo.registered_pve_vmids(session=session)
    allowed |= {
        int(item.get("template_id") or 0)
        for item in application_templates
        if str(item.get("resource_type")) != "lxc"
    }
    return allowed


def _enrich_client_vm_options(
    client_vm_options: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """前端送來的 VM 清單沒有 disk_gb／is_windows，依 template_id 從伺服器端補上。

    這兩個欄位以伺服器端為準（前端的 VMOSOptionContext 沒有這兩欄，模型也
    看不到）；PVE 讀不到時保留前端清單，不擋住整份候選清單。
    """
    try:
        base = get_base_resource_options_cached()
    except Exception as exc:
        logger.warning(
            "Unable to enrich client VM options from server bundle: %s", exc
        )
        return client_vm_options
    server_by_id = {
        int(item.get("template_id") or 0): item
        for item in base.get("vm_operating_systems") or []
    }
    enriched: list[dict[str, Any]] = []
    for item in client_vm_options:
        server = server_by_id.get(int(item.get("template_id") or 0))
        if not server:
            enriched.append(item)
            continue
        merged = dict(item)
        if "disk_gb" in server:
            merged["disk_gb"] = server["disk_gb"]
        if "is_windows" in server:
            merged["is_windows"] = server["is_windows"]
        enriched.append(merged)
    return enriched


def _node_connections_for_candidates(
    vm_operating_systems: list[dict[str, Any]],
    application_templates: list[dict[str, Any]],
    gpu_options: list[dict[str, Any]],
) -> dict[str, int]:
    """候選來源與 GPU 卡的節點 → PVE 連線 id 對應。

    GPU 只能掛在同一連線，normalize 要用連線比對而不是同節點比對。節點
    未登錄（查不到連線）或查詢失敗時不放進對應，下游看到查不到就不過濾，
    不要因為節點登記不完整把可用來源或卡濾掉。
    """
    nodes: set[str] = set()
    for item in list(vm_operating_systems) + list(application_templates):
        node = str(item.get("node") or "").strip()
        if node:
            nodes.add(node)
    for option in gpu_options:
        nodes.update(
            part.strip()
            for part in str(option.get("node") or "").split(",")
            if part.strip()
        )
    mapping: dict[str, int] = {}
    for node in sorted(nodes):
        try:
            connection_id = get_connection_id_for_node(node)
        except Exception as exc:
            logger.error(
                "Unable to resolve the connection for node %s: %s", node, exc
            )
            continue
        if connection_id is not None:
            mapping[node] = connection_id
    return mapping


def resolve_resource_options(
    request: ChatRequest,
    gpu_options: list[dict[str, Any]] | None,
    session: Session,
    user: User,
) -> dict[str, Any]:
    """候選清單必須跟使用者實際能選的一致。

    母範本同時也是 PVE template，所以伺服器端組清單時要濾掉已註冊的範本，
    再把開放申請的應用範本以獨立清單交給模型；否則模型會推薦到使用者根本
    申請不到（甚至看不到）的來源。
    """
    form_context = request.form_context
    # None 代表 GPU 清單查詢失敗（不是真的沒有 GPU）；prompt／正規化仍用空
    # 清單，但保留旗標讓下游能區分兩種情況
    gpu_lookup_failed = gpu_options is None
    gpu_options = list(gpu_options) if gpu_options else []
    application_templates = get_application_templates_cached(session)
    if form_context and form_context.resource_options_from_client:
        client_vm_options = [
            item.model_dump(mode="json") for item in form_context.vm_os_options
        ]
        allowed_vm_ids = allowed_vm_template_ids(session, user, application_templates)
        if allowed_vm_ids:
            client_vm_options = [
                item
                for item in client_vm_options
                if int(item.get("template_id") or 0) in allowed_vm_ids
            ]
        client_vm_options = _enrich_client_vm_options(client_vm_options)
        return {
            "lxc_os_images": [
                item.model_dump(mode="json") for item in form_context.lxc_os_options
            ],
            "vm_operating_systems": client_vm_options,
            "application_templates": application_templates,
            "gpu_options": [dict(item) for item in gpu_options],
            "gpu_lookup_failed": gpu_lookup_failed,
            "node_connections": _node_connections_for_candidates(
                client_vm_options, application_templates, gpu_options
            ),
        }
    resource_options = build_resource_options_with_gpu(gpu_options)
    if not has_permission(user, Permission.TEMPLATE_MANAGE):
        registered = vm_template_repo.registered_pve_vmids(session=session)
        resource_options["vm_operating_systems"] = [
            item
            for item in resource_options.get("vm_operating_systems") or []
            if int(item.get("template_id") or 0) not in registered
        ]
    resource_options["application_templates"] = application_templates
    resource_options["gpu_lookup_failed"] = gpu_lookup_failed
    resource_options["node_connections"] = _node_connections_for_candidates(
        list(resource_options.get("vm_operating_systems") or []),
        application_templates,
        list(resource_options.get("gpu_options") or []),
    )
    return resource_options


def _schedule_days(option: Any) -> int:
    # 與 recommendation_service._schedule_days 相同：起始日是今天時
    # start_at 是「現在」，先扣 2 小時容許時區誤差再進位
    seconds = (option.end_at - option.start_at).total_seconds()
    return max(math.ceil((seconds - 7200) / 86400), 1)


def _pick_schedule_option(options: list[Any], days: int | None) -> Any | None:
    """與 normalize_ai_result 挑時段的規則相同：長度剛好、否則最長的較短者。

    這裡只能在模型挑之前預估；normalize 挑定後仍應以實際時段重算 GPU
    空位，這裡的預估只是讓第一次規劃不要用「現在」的空位挑卡。
    """
    if not days or not options:
        return None
    exact = next((option for option in options if _schedule_days(option) == days), None)
    if exact:
        return exact
    shorter = [option for option in options if _schedule_days(option) < days]
    if shorter:
        return max(shorter, key=_schedule_days)
    return min(options, key=_schedule_days)


def _reservation_window(
    request: ChatRequest,
) -> tuple[datetime | None, datetime | None, bool]:
    """扣 GPU 預約時用的時段：(start_at, end_at, open_ended)。

    表單已有開始時間時就用它，有開始沒結束（無期限）要傳 open_ended，
    不能只扣已核准未套用的顯卡調整。表單還沒選時段但已有 schedule_options
    時，依 normalize 將來會挑的規則預估一個時段（有使用時間長度就照長度，
    否則取第一個）；立即模式不挑時段，不用候選時段。
    """
    form_context = request.form_context
    if not form_context:
        return None, None, False
    if form_context.start_at:
        return form_context.start_at, form_context.end_at, form_context.end_at is None
    if form_context.mode == "immediate" or not form_context.schedule_options:
        return None, None, False
    days = (
        parse_duration_days(request.intake_facts.duration)
        if request.intake_facts
        else None
    )
    picked = _pick_schedule_option(list(form_context.schedule_options), days)
    if picked is not None:
        return picked.start_at, picked.end_at, False
    first = form_context.schedule_options[0]
    return first.start_at, first.end_at, False


def window_adjusted_gpu_options_for_window(
    session: Session,
    *,
    start_at: datetime | None,
    end_at: datetime | None,
    open_ended: bool,
) -> list[dict[str, Any]]:
    """依給定的時段扣掉預約後的 GPU 清單。

    已核准、還沒套用的顯卡調整核准時就佔住名額、沒有時段，不論有沒有選
    時段都扣掉。不採用前端送來的 gpu_options：那份清單可能過期，也沒扣掉預約。
    """
    # 20 秒快取只留在這裡：/gpu/options 直接查 PVE，不共用這份快取
    options = [
        GPUSummary.model_validate(option) for option in get_base_gpu_options_cached()
    ]
    adjusted = gpu_assignment_service.apply_change_reservations(
        session,
        options,
        start_at=start_at,
        end_at=end_at,
        open_ended=open_ended,
    )
    return [option.model_dump(mode="json") for option in adjusted]


def _window_adjusted_gpu_options(
    request: ChatRequest, session: Session
) -> list[dict[str, Any]]:
    """伺服器端的 GPU 清單，依表單時段（或預估時段）扣掉已被預約的額度。"""
    start_at, end_at, open_ended = _reservation_window(request)
    return window_adjusted_gpu_options_for_window(
        session,
        start_at=start_at,
        end_at=end_at,
        open_ended=open_ended,
    )


def _label_needs_gpu(label: Any) -> bool:
    """與申請表單同一條規則：名稱結尾 -GPU 代表這個來源需要 GPU。"""
    return str(label or "").strip().lower().endswith("-gpu")


def _any_vm_candidate_needs_gpu(request: ChatRequest, session: Session) -> bool:
    """候選中有沒有 VM 來源需要 GPU（標記 requires_gpu，或名稱以 -GPU 結尾）。

    檢查應用範本、表單的 vm_os_options，以及沒開表單時伺服器端的基礎映像。
    讀基礎映像失敗不該讓整個請求失敗：只記錯誤並當成沒有 -GPU 候選，
    GPU 清單要不要載入仍由其餘來源決定。
    """
    if any(
        str(item.get("resource_type")) != "lxc"
        and (
            bool(item.get("requires_gpu"))
            or _label_needs_gpu(item.get("name") or item.get("label"))
        )
        for item in get_application_templates_cached(session)
    ):
        return True
    form_context = request.form_context
    if form_context and form_context.vm_os_options:
        if any(
            _label_needs_gpu(
                item.get("label") if isinstance(item, dict) else getattr(item, "label", None)
            )
            for item in form_context.vm_os_options
        ):
            return True
    try:
        base = get_base_resource_options_cached()
    except Exception as exc:
        logger.error(
            "Unable to read VM image list when checking GPU candidates: %s", exc
        )
        return False
    return any(
        _label_needs_gpu(item.get("label"))
        for item in base.get("vm_operating_systems") or []
        if isinstance(item, dict)
    )


def resolve_recommend_gpu_options(
    request: ChatRequest,
    session: Session,
    *,
    requires_gpu: bool,
    gpu_declined: bool = False,
) -> list[dict[str, Any]] | None:
    """查詢失敗回 None（不是空清單），讓呼叫端能區分「查不到」與「真的沒有」。

    PVE 失敗不擋住整份配置：呼叫端把 None 轉成空清單給模型，同時保留
    gpu_lookup_failed 旗標；下游正規化要依旗標維持 VM 並改用「暫時查不到」
    的說明，不能再說「目前沒有可用的 GPU」。

    需求旗標沒說要 GPU 時，只要候選中有需要 GPU 的 VM 來源（應用範本標記
    requires_gpu，或基礎映像／應用範本名稱以 -GPU 結尾），也要載入清單：
    選到那個來源後，規劃才有卡可以配，否則產出的配置缺了必填欄位卻沒有
    任何提示。使用者明確拒絕 GPU 時不載入。
    """
    form_context = request.form_context
    selected_gpu_mapping_id = (
        form_context.selected_gpu_mapping_id if form_context else None
    )
    if gpu_declined:
        return []
    if not requires_gpu and not selected_gpu_mapping_id:
        if not _any_vm_candidate_needs_gpu(request, session):
            return []
    try:
        return _window_adjusted_gpu_options(request, session)
    except Exception as exc:
        logger.error("Unable to load GPU options for AI recommendation: %s", exc)
        return None

