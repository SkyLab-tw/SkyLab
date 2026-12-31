"""GPU (PCI resource mapping) management routes."""

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter

from app.api.deps import AdminUser, CurrentUser, SessionDep
from app.core.i18n import t
from app.domain.placement.window import OPEN_ENDED_WINDOW_DAYS
from app.exceptions import BadRequestError
from app.schemas.gpu import (
    GPUMappingCreate,
    GPUMappingDetail,
    GPUMappingsPublic,
    GPUSummary,
)
from app.services.proxmox import gpu_assignment_service, gpu_service
from app.utils.timeutil import normalize_datetime

router = APIRouter(prefix="/gpu", tags=["gpu"])


@router.get("/mappings", response_model=GPUMappingsPublic)
def list_gpu_mappings(current_user: AdminUser):
    """List all GPU (PCI) resource mappings with usage info (admin only)."""
    mappings = gpu_service.list_gpu_mappings()
    return GPUMappingsPublic(data=mappings, count=len(mappings))


@router.get("/mappings/{mapping_id}", response_model=GPUMappingDetail)
def get_gpu_mapping(
    mapping_id: str,
    current_user: AdminUser,
    node: str | None = None,
    connection_id: int | None = None,
):
    """Get details within an explicit node/connection scope (admin only)."""
    scope = {}
    if node is not None:
        scope["node"] = node
    if connection_id is not None:
        scope["connection_id"] = connection_id
    return gpu_service.get_gpu_mapping(mapping_id, **scope)


@router.post("/mappings", status_code=201)
def create_gpu_mapping(
    body: GPUMappingCreate,
    current_user: AdminUser,
    node: str | None = None,
    connection_id: int | None = None,
):
    """Create a new PCI resource mapping in an explicit scope (admin only)."""
    scope = {}
    if node is not None:
        scope["node"] = node
    if connection_id is not None:
        scope["connection_id"] = connection_id
    gpu_service.create_gpu_mapping(
        mapping_id=body.id,
        description=body.description,
        map_entries=body.map,
        **scope,
    )
    return {"message": f"GPU mapping '{body.id}' created"}


@router.delete("/mappings/{mapping_id}")
def delete_gpu_mapping(
    mapping_id: str,
    current_user: AdminUser,
    node: str | None = None,
    connection_id: int | None = None,
):
    """Delete a PCI resource mapping in an explicit scope (admin only)."""
    scope = {}
    if node is not None:
        scope["node"] = node
    if connection_id is not None:
        scope["connection_id"] = connection_id
    gpu_service.delete_gpu_mapping(mapping_id, **scope)
    return {"message": f"GPU mapping '{mapping_id}' deleted"}


def _normalize_gpu_options_window(
    start_at: datetime | None,
    end_at: datetime | None,
    open_ended: bool,
) -> tuple[datetime | None, datetime | None]:
    """把時段正規化為帶時區的時間（naive 視為 UTC），並檢查範圍是否合理。

    下游直接比較起訖時間、且無期限會把開始時間往後推
    ``OPEN_ENDED_WINDOW_DAYS`` 天；混用有無時區或接近 ``datetime.max``
    的開始時間會在下游拋出 TypeError／OverflowError，進路由前先擋下。
    """
    start = normalize_datetime(start_at)
    end = normalize_datetime(end_at)
    if end is not None and start is None:
        raise BadRequestError(t("gpu.endWithoutStart"))
    if start is not None and end is not None and end <= start:
        raise BadRequestError(t("gpu.endNotAfterStart"))
    if open_ended and end is None and start is not None:
        if start > datetime.max.replace(tzinfo=UTC) - timedelta(
            days=OPEN_ENDED_WINDOW_DAYS
        ):
            raise BadRequestError(t("gpu.openEndedStartTooLate"))
    return start, end


@router.get("/options", response_model=list[GPUSummary])
def list_gpu_options(
    current_user: CurrentUser,
    session: SessionDep,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    node: str | None = None,
    open_ended: bool = False,
):
    """List available GPU options for VM request forms.

    Returns a simplified list showing model, VRAM, and availability.
    ``node``（範本所在節點）指定時只回同一個 PVE 連線上的 GPU。
    ``open_ended``：申請沒有結束時間（無期限），只帶 ``start_at``；從那時起
    之後的預約都算進去。

    已核准、還沒套用的顯卡調整核准時就佔住名額、沒有時段，所以不論有沒有
    選時段都扣掉。
    """
    start_at, end_at = _normalize_gpu_options_window(start_at, end_at, open_ended)
    options = gpu_service.list_gpu_options(node=node)
    return gpu_assignment_service.apply_change_reservations(
        session,
        options,
        start_at=start_at if start_at and (end_at is not None or open_ended) else None,
        end_at=end_at,
        open_ended=open_ended,
    )
