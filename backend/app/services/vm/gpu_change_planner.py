"""顯卡調整的決定：能不能做、要不要搬到別的節點、搬不動的原因、畫面上每張卡可不可選。

送單、核准、套用與顯卡選項的 API 都經過這裡。這個模組只讀 PVE 與資料庫、不改
任何東西；拔卡、搬移、掛卡在 ``gpu_change_runner``；機器能不能整台搬到某個節點
在 ``gpu_move_check``。這裡不可匯入 ``spec_change_service``、
``gpu_change_runner``（它們會匯入這裡）；``gpu_change_guard`` 不匯入這裡，
也不可以匯入（它只依賴 repository，會被各入口的 service 匯入）。

挑節點（``resolve_node``）：

- 候選是機器所在連線上的節點：每張卡在那裡都有空位、指定的 vGPU 規格建得出來。
  留在目前節點時，機器已經掛著、這次保留的卡不必再建一次，只檢查新掛的；搬到
  別的節點時每張都要重新掛，全部檢查（和套用流程只檢查「缺的」卡一致）。
- 目前節點合格就不搬（停用的也一樣：停用只是不接新機器）。
- 否則依 ``proxmox_nodes`` 的 (priority, 名稱) 挑第一個搬得過去的
  （``gpu_move_check.move_blockers``）。停用的節點不挑；只有停用的節點有空位
  也算沒有空位。
- 用量掃描裡用量不明的節點（有機器設定讀不到（含節點離線），或這台所在的連線這次
  列不出機器），空位一律算 0（``free_slots_by_node``）：
  不挑它當搬移目標；目前節點有這些卡但讀不到時不搬，回「讀不到、請稍後再試」
  （不為了一次讀取失敗把機器搬走）；只有讀不到的節點可能有空位時也回這句，不說成
  沒有空位。
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlmodel import Session, select

from app.core.i18n import t
from app.domain.placement.window import open_ended_window_end
from app.exceptions import BadRequestError
from app.infrastructure.proxmox import get_proxmox_api_for_node
from app.infrastructure.proxmox import operations as proxmox_service
from app.models import VMTemplate, VMTemplateStatus
from app.models.trash import with_trashed
from app.repositories import proxmox_node as proxmox_node_repo
from app.repositories import resource as resource_repo
from app.schemas.gpu import (
    GPUProfileOption,
    GPUSummary,
    VmGpuOption,
    VmGpuOptionsPublic,
    VmGpusPublic,
)
from app.services.proxmox import gpu_assignment_service, gpu_service
from app.services.proxmox.gpu_assignment_service import (
    CreatableProfilesResult,
    FreeSlotsResult,
    GpuSpec,
    VmGpu,
)
from app.services.resource import access, deletion_service, expiry_service
from app.services.vm import gpu_move_check

# 節點不在 proxmox_nodes 時的優先序（和 placement 的預設一致）
_DEFAULT_PRIORITY = 5

GpuKey = tuple[str, str | None]


@dataclass(frozen=True)
class NodeResolution:
    """挑節點的結果：``node`` 是套用後機器所在的節點；挑不到時是 None，原因在 ``reason``。"""

    node: str | None
    needs_move: bool
    reason: str | None
    target_storage: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ValidatedGpuChange:
    """通過檢查的顯卡調整：``target_node`` 是要搬去的節點，None＝不搬。"""

    current: list[VmGpu]
    requested: list[GpuSpec]
    target_node: str | None
    target_storage: str | None = field(default=None, compare=False)


def _key(gpu: GpuSpec | VmGpu) -> GpuKey:
    return gpu.mapping_id, gpu.mdev_profile or None


def _utc_now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# 時段
# ---------------------------------------------------------------------------


def occupancy_window(session: Session, vmid: int) -> tuple[datetime, datetime]:
    """這台機器佔著顯卡的時段：現在到實際到期當天的最後一刻（UTC）；無期限用
    ``open_ended_window_end``。"""
    now = _utc_now()
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    expiry = expiry_service.effective_expiry(
        resource, expiry_service.window_request(session, vmid)
    )
    if expiry is None:
        return now, open_ended_window_end(now)
    return now, expiry_service.end_of_day(expiry)


# ---------------------------------------------------------------------------
# 挑節點
# ---------------------------------------------------------------------------


@dataclass
class _Lookups:
    """一次挑節點或列選項共用的查詢結果，每一項只問一次 PVE 或資料庫。

    ``free``：mapping → 各節點的空位；``profiles``：(mapping, 節點) → 建得出來的
    規格；``blockers``：目標節點 → 搬不過去的原因；``current``：機器目前的卡。
    """

    session: Session
    vmid: int
    node: str
    exclude_request_id: uuid.UUID | None = None
    blockers: dict[str, list[str]] = field(default_factory=dict)
    target_storage: dict[str, str | None] = field(default_factory=dict)
    current: list[VmGpu] | None = None
    window: tuple[datetime, datetime] | None = None
    nodes: dict[str, tuple[int, bool]] | None = None
    free: dict[Any, dict[str, int]] = field(default_factory=dict)
    requested_free: dict[
        tuple[str, str | None, tuple[tuple[str, str | None], ...]], FreeSlotsResult
    ] = field(default_factory=dict)
    profiles: dict[tuple[str, str], list[str] | None] = field(default_factory=dict)
    creatable_states: dict[tuple[str, str], CreatableProfilesResult] = field(
        default_factory=dict
    )
    # 探測失敗、無法判斷空位的 (mapping, 節點)：``_resolve`` 據此回
    # usage_unreadable，不搬走也不說成已滿
    probe_unknown: set[tuple[str, str]] = field(default_factory=set)
    catalog: dict[tuple[str, str], list[GPUProfileOption]] = field(
        default_factory=dict
    )
    unreadable: frozenset[str] | None = None
    capacity: dict[str, frozenset[str]] = field(default_factory=dict)

    def unreadable_nodes(self) -> frozenset[str]:
        """用量掃描裡用量不明的節點（那裡的空位一律算 0，見
        ``gpu_assignment_service.usage_unreadable_nodes``）。"""
        if self.unreadable is None:
            self.unreadable = gpu_assignment_service.usage_unreadable_nodes(self.node)
        return self.unreadable

    def could_host(self, needed: Counter[str], node: str) -> bool:
        """``node`` 上是不是每一種要的卡都有名額（不管現在用掉多少）。"""
        for mapping_id in needed:
            if mapping_id not in self.capacity:
                self.capacity[mapping_id] = gpu_assignment_service.nodes_with_capacity(
                    mapping_id
                )
            if node not in self.capacity[mapping_id]:
                return False
        return True

    def attached(self) -> list[VmGpu]:
        if self.current is None:
            self.current = gpu_assignment_service.list_vm_gpus(self.node, self.vmid)
        return self.current

    def _record_probe_unknown(
        self, mapping_id: str, unknown_nodes: frozenset[str]
    ) -> None:
        for name in unknown_nodes:
            self.probe_unknown.add((mapping_id, name))

    def free_slots_result(
        self,
        mapping_id: str,
        *,
        mdev_profile: str | None = None,
        requested: Sequence[GpuSpec] | None = None,
    ) -> FreeSlotsResult:
        if requested is not None:
            request_key = (
                mapping_id,
                mdev_profile,
                tuple((spec.mapping_id, spec.mdev_profile or None) for spec in requested),
            )
            if request_key in self.requested_free:
                return self.requested_free[request_key]
            # String-keyed free entries are precomputed mapping-level data used
            # by pure lookup callers. Convert them to the signed remaining
            # capacity contract used by profile-aware requested checks.
            legacy = self.free.get(mapping_id)
            if legacy is not None:
                count = sum(spec.mapping_id == mapping_id for spec in requested)
                result = FreeSlotsResult(
                    values={
                        name: value - count for name, value in legacy.items()
                    }
                )
                self.requested_free[request_key] = result
                return result
            if self.window is None:
                self.window = occupancy_window(self.session, self.vmid)
            result = gpu_assignment_service.free_slots_by_node_detailed(
                mapping_id,
                session=self.session,
                node=self.node,
                vmid=self.vmid,
                window=self.window,
                exclude_request_id=self.exclude_request_id,
                mdev_profile=mdev_profile,
                requested=requested,
            )
            self._record_probe_unknown(mapping_id, result.unknown_nodes)
            self.requested_free[request_key] = result
            return result

        key = (mapping_id, mdev_profile)
        if key in self.free:
            return FreeSlotsResult(values=self.free[key])
        # Backward-compatible precomputed mapping-level lookup data.
        if mapping_id in self.free:
            return FreeSlotsResult(values=self.free[mapping_id])
        if self.window is None:
            self.window = occupancy_window(self.session, self.vmid)
        result = gpu_assignment_service.free_slots_by_node_detailed(
            mapping_id,
            session=self.session,
            node=self.node,
            vmid=self.vmid,
            window=self.window,
            exclude_request_id=self.exclude_request_id,
            mdev_profile=mdev_profile,
        )
        self._record_probe_unknown(mapping_id, result.unknown_nodes)
        self.free[key] = result.values
        return result

    def free_slots(
        self,
        mapping_id: str,
        *,
        mdev_profile: str | None = None,
        requested: Sequence[GpuSpec] | None = None,
    ) -> dict[str, int]:
        return self.free_slots_result(
            mapping_id, mdev_profile=mdev_profile, requested=requested
        ).values

    def prefetch_requested_free(
        self, mapping_id: str, groups: Sequence[Sequence[GpuSpec]]
    ) -> None:
        """一次算出這張卡多組 ``requested`` 的空位，填進 ``requested_free``。

        顯示選項時每個規格都要評估一次，逐組查會重複讀用量掃描、預留帳本與
        逐節點明細；這裡一次呼叫服務層的批次 API，後續 ``_mapping_fits``
        直接命中快取。
        """
        pending: list[Sequence[GpuSpec]] = []
        for group in groups:
            key = (
                mapping_id,
                None,
                tuple((spec.mapping_id, spec.mdev_profile or None) for spec in group),
            )
            if key not in self.requested_free:
                pending.append(group)
        if not pending:
            return
        if self.window is None:
            self.window = occupancy_window(self.session, self.vmid)
        results = gpu_assignment_service.free_slots_for_requested_groups(
            mapping_id,
            session=self.session,
            node=self.node,
            vmid=self.vmid,
            window=self.window,
            exclude_request_id=self.exclude_request_id,
            groups=pending,
        )
        for group, result in zip(pending, results, strict=True):
            key = (
                mapping_id,
                None,
                tuple((spec.mapping_id, spec.mdev_profile or None) for spec in group),
            )
            self._record_probe_unknown(mapping_id, result.unknown_nodes)
            self.requested_free[key] = result

    def creatable_state(
        self, mapping_id: str, node: str
    ) -> CreatableProfilesResult:
        key = (mapping_id, node)
        if key not in self.creatable_states:
            state = gpu_assignment_service.creatable_profiles_state(node, mapping_id)
            self.creatable_states[key] = state
            if state.unknown:
                self.probe_unknown.add((mapping_id, node))
        return self.creatable_states[key]

    def creatable(self, mapping_id: str, node: str) -> list[str] | None:
        key = (mapping_id, node)
        if key not in self.profiles:
            self.profiles[key] = self.creatable_state(mapping_id, node).profiles
        return self.profiles[key]

    def catalog_profiles(
        self, mapping_id: str, node: str
    ) -> list[GPUProfileOption]:
        """規格目錄（不看現在建不建得出來）：換掉機器自己掛著的卡時，即時探測
        會被舊卡佔著的顯存誤導，自動挑規格要看目錄再由套用流程拔卡後重探。"""
        key = (mapping_id, node)
        if key not in self.catalog:
            summary = next(
                (
                    option
                    for option in gpu_service.list_gpu_options(node)
                    if option.mapping_id == mapping_id
                ),
                None,
            )
            self.catalog[key] = list(summary.profiles) if summary else []
        return self.catalog[key]

    def node_rows(self) -> dict[str, tuple[int, bool]]:
        """節點名稱 → (priority, enabled)；不在 proxmox_nodes 的節點當成啟用。"""
        if self.nodes is None:
            self.nodes = {
                row.name: (int(row.priority), bool(row.enabled))
                for row in proxmox_node_repo.get_all_nodes(self.session)
            }
        return self.nodes

    def blockers_for(self, target: str) -> list[str]:
        if target not in self.blockers:
            # 經模組屬性呼叫，測試才換得到替身
            self.blockers[target] = gpu_move_check.move_blockers(
                self.session,
                vmid=self.vmid,
                source_node=self.node,
                target_node=target,
                exclude_request_id=self.exclude_request_id,
                storage_sink=self.target_storage,
            )
        return self.blockers[target]


def resolve_node(
    session: Session,
    *,
    vmid: int,
    node: str,
    requested: Sequence[GpuSpec],
    exclude_request_id: uuid.UUID | None = None,
) -> NodeResolution:
    """機器（在 ``node`` 上）要掛 ``requested`` 這組卡時，套用後要在哪個節點。

    每次呼叫都用新的 ``_Lookups``：搬移檢查與目標儲存必須一起算，不能把
    ``blockers`` 的快取帶到下一次呼叫，否則命中快取時 ``target_storage``
    會遺失。
    """
    lookups = _Lookups(
        session=session,
        vmid=vmid,
        node=node,
        exclude_request_id=exclude_request_id,
    )
    return _resolve(lookups, requested)


def _resolve(lookups: _Lookups, requested: Sequence[GpuSpec]) -> NodeResolution:
    node = lookups.node
    if not requested:
        return NodeResolution(node, False, None)
    needed = Counter(spec.mapping_id for spec in requested)
    eligible = _eligible_nodes(lookups, needed)
    fits = {
        mapping_id: {
            name
            for name in eligible
            if _mapping_fits(lookups, requested, mapping_id, count, name)
        }
        for mapping_id, count in needed.items()
    }
    qualifying = set.intersection(*fits.values())
    if node in qualifying:
        return NodeResolution(node, False, None)
    unreadable = lookups.unreadable_nodes()
    # 探測失敗的節點和用量掃描讀不到的節點一樣：空位不明，不可當成放不下
    # 而搬走或回「已滿」。探測失敗時明細已確認節點有這張卡的裝置（或讀不到
    # 明細），不需要再用 could_host 把關；用量不明的節點仍要先確認節點有
    # 這些卡，才回讀不到。
    probe_unknown_nodes = {
        name
        for mapping_id in needed
        for (probe_mapping, name) in lookups.probe_unknown
        if probe_mapping == mapping_id
    }
    if node in probe_unknown_nodes or (
        node in unreadable and lookups.could_host(needed, node)
    ):
        # 目前節點有這些卡、但讀不到用量或探測失敗，不確定放不放得下：
        # 不為了一次讀取失敗把機器搬走，請稍後再試
        return NodeResolution(None, False, t("gpu_change.usage_unreadable", node=node))
    candidates = sorted(
        qualifying - {node} - unreadable - probe_unknown_nodes,
        key=lambda name: _priority(lookups, name),
    )
    for target in candidates:
        if not lookups.blockers_for(target):
            return NodeResolution(
                target, True, None, lookups.target_storage.get(target)
            )
    if candidates:
        first = candidates[0]
        reasons = t("gpu_change.reason_separator").join(lookups.blockers_for(first))
        return NodeResolution(
            None, False, t("gpu_change.move_blocked", node=first, reasons=reasons)
        )
    # 只有讀不到或探測失敗的節點可能有空位：說讀不到，不說沒有空位
    unknown = sorted(
        (
            name
            for name in eligible
            if name in probe_unknown_nodes
            or (name in unreadable and lookups.could_host(needed, name))
        ),
        key=lambda name: _priority(lookups, name),
    )
    if unknown:
        return NodeResolution(
            None, False, t("gpu_change.usage_unreadable", node=unknown[0])
        )
    # Counter 保留插入順序：取申請清單裡第一個哪裡都放不下的卡
    full = next((mapping_id for mapping_id in needed if not fits[mapping_id]), None)
    if full is not None:
        return NodeResolution(None, False, t("gpu_change.gpu_full", mapping_id=full))
    return NodeResolution(None, False, t("gpu_change.no_node_fits"))


def _eligible_nodes(lookups: _Lookups, needed: Counter[str]) -> list[str]:
    """機器所在連線上可以選的節點：啟用的，加上目前節點（停用了也算）。"""
    names = {lookups.node}
    for mapping_id in needed:
        names.update(lookups.free_slots(mapping_id))
    rows = lookups.node_rows()
    return sorted(
        name
        for name in names
        if name == lookups.node or rows.get(name, (_DEFAULT_PRIORITY, True))[1]
    )


def _priority(lookups: _Lookups, name: str) -> tuple[int, str]:
    return lookups.node_rows().get(name, (_DEFAULT_PRIORITY, True))[0], name


def _new_cards(
    lookups: _Lookups, requested: Sequence[GpuSpec], node: str
) -> list[bool]:
    """``requested`` 每一張在 ``node`` 上要不要新掛。

    留在目前節點時，已經掛著的（同 mapping、同規格，依多重集合）保留不動；搬到
    別的節點時每一張都要重新掛。
    """
    if node != lookups.node:
        return [True] * len(requested)
    kept = Counter(_key(gpu) for gpu in lookups.attached())
    flags: list[bool] = []
    for spec in requested:
        key = _key(spec)
        flags.append(kept[key] <= 0)
        kept[key] -= 1
    return flags


def _detaches_own_card(
    lookups: _Lookups, requested: Sequence[GpuSpec], node: str, mapping_id: str
) -> bool:
    """留在目前節點時，這次會把機器自己掛著的同 mapping 卡拔掉。

    套用流程是先拔掉不要的卡、再掛缺的卡，拔卡後才探測能不能建，所以規劃
    時舊卡還佔著顯存，即時探測會少報可建的規格；空位計算已經扣掉這台自己
    的用量，不必再用即時探測否決。
    """
    if node != lookups.node:
        return False
    attached_count = sum(
        1 for gpu in lookups.attached() if gpu.mapping_id == mapping_id
    )
    if attached_count == 0:
        return False
    flags = _new_cards(lookups, requested, node)
    kept = sum(
        1
        for spec, new in zip(requested, flags, strict=True)
        if not new and spec.mapping_id == mapping_id
    )
    return attached_count > kept


def _profile_ok(creatable: list[str] | None, spec: GpuSpec) -> bool:
    if creatable is None:
        # 裸直通卡沒有 vGPU 規格可選
        return not spec.mdev_profile
    if spec.mdev_profile:
        return spec.mdev_profile in creatable
    return bool(creatable)


def _mapping_fits(
    lookups: _Lookups,
    requested: Sequence[GpuSpec],
    mapping_id: str,
    count: int,
    node: str,
) -> bool:
    """這個 mapping 的整組需求在 ``node`` 上是否放得下且規格可建立。"""
    group = [spec for spec in requested if spec.mapping_id == mapping_id]
    assert len(group) == count
    new_flags = _new_cards(lookups, requested, node)
    checked = [
        spec
        for spec, new in zip(requested, new_flags, strict=True)
        if new and spec.mapping_id == mapping_id
    ]
    if node == lookups.node and not checked:
        # 保留不動的卡不必再建一次：空位與探測一時失敗都不能讓它被判成放不下，
        # 更不能因此把整台機器搬走。
        return True
    if _detaches_own_card(lookups, requested, node, mapping_id):
        # 換掉自己掛著的卡：空位計算已經扣掉這台自己的用量，套用時拔卡後
        # 才重探；這裡只看空位，不用舊卡還佔著顯存時的即時探測否決。
        if any(spec.mdev_profile for spec in group):
            if lookups.free_slots(mapping_id, requested=group).get(node, -count) < 0:
                return False
        elif lookups.free_slots(mapping_id).get(node, 0) < count:
            return False
        return True
    needs_probe = any(
        new and not spec.mdev_profile
        for spec, new in zip(requested, new_flags, strict=True)
        if spec.mapping_id == mapping_id
    )
    creatable = (
        lookups.creatable(mapping_id, node) if checked or needs_probe else None
    )
    profile_requested = any(spec.mdev_profile for spec in group) or (
        creatable is not None and needs_probe
    )
    if profile_requested:
        # requested 模式回傳扣掉這組需求後的剩餘量；負數代表 VRAM、profile
        # max-instances 或共同 VF 插槽不足。舊的 precomputed lookup 也會轉成同一個契約。
        if lookups.free_slots(mapping_id, requested=group).get(node, -count) < 0:
            return False
    elif lookups.free_slots(mapping_id).get(node, 0) < count:
        return False
    if not checked:
        return True
    return all(_profile_ok(creatable, spec) for spec in checked)


# ---------------------------------------------------------------------------
# 送單、核准、套用共用的檢查
# ---------------------------------------------------------------------------


def _is_qemu(resource_info: Mapping[str, Any]) -> bool:
    return resource_info.get("type") == "qemu"


def _require_qemu(resource_info: Mapping[str, Any]) -> None:
    if not _is_qemu(resource_info):
        raise BadRequestError(t("gpu_change.vm_only"))


def _is_converting_to_template(session: Session, vmid: int) -> bool:
    """這台機器正在轉成範本（範本列是 ``creating``，含資源回收桶裡的）。

    ``platform_template_vmids`` 只認 ready／updating，轉換中的母機要另外查；
    轉換失敗（``failed``）的機器照舊是一般機器。轉範本那邊在同一把交易鎖裡先查
    「顯卡調整套用中」再把範本列寫成 ``creating``（``template_service``）。
    """
    statement = with_trashed(
        select(VMTemplate.id)
        .where(VMTemplate.pve_vmid == vmid)
        .where(VMTemplate.status == VMTemplateStatus.creating)
    )
    return session.exec(statement).first() is not None


def _is_template(
    session: Session, *, vmid: int, resource_info: Mapping[str, Any]
) -> bool:
    """PVE 範本、平台範本的母機（含資源回收桶裡的範本）、正在轉成範本的機器，
    或範本更新循環進行中的暫存母機（和刪除共用 ``deletion_service`` 的判斷）。"""
    if resource_info.get("template") == 1:
        return True
    if vmid in proxmox_service.platform_template_vmids(db_engine=session.get_bind()):
        return True
    if _is_converting_to_template(session, vmid):
        return True
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    return (
        resource is not None
        and deletion_service.updating_template_of_temp_vm(session, resource) is not None
    )


def _require_machine_adjustable(
    session: Session, *, vmid: int, resource_info: Mapping[str, Any]
) -> None:
    """Apply the machine-level GPU policy shared by reads and writes."""
    _require_qemu(resource_info)
    access.ensure_not_in_recycle_bin(session=session, vmid=vmid)
    if _is_template(session, vmid=vmid, resource_info=resource_info):
        raise BadRequestError(t("gpu_change.template_not_allowed"))


def _require_valid_format(requested: Sequence[GpuSpec]) -> None:
    # mapping id 與 mdev 會被組進 hostpci 的值、mapping id 還會當成 URL 路徑片段
    for spec in requested:
        if not gpu_service.is_valid_mapping_id(spec.mapping_id):
            raise BadRequestError(
                t("provisioning.gpu_mapping_id_invalid", mapping_id=spec.mapping_id)
            )
        if spec.mdev_profile and not gpu_service.is_valid_mdev_profile(
            spec.mdev_profile
        ):
            raise BadRequestError(
                t("provisioning.gpu_mdev_profile_invalid", profile=spec.mdev_profile)
            )


def _require_mappings_exist(node: str, requested: Sequence[GpuSpec]) -> None:
    """每個 mapping 都要在機器所在的連線上（同名 mapping 可能在別的連線也有）。

    連線上的 mapping 只列一次。列不出來（連線、認證、逾時）時例外原樣往上，
    不說成「找不到顯卡」。
    """
    if not requested:
        return
    mappings = proxmox_service.list_pci_mappings(get_proxmox_api_for_node(node))
    existing = {str(mapping.get("id", "")) for mapping in mappings}
    for mapping_id in dict.fromkeys(spec.mapping_id for spec in requested):
        if mapping_id not in existing:
            raise BadRequestError(
                t("gpu_change.mapping_not_found", mapping_id=mapping_id)
            )


def _require_single(requested: Sequence[GpuSpec], current: Sequence[VmGpu]) -> None:
    if len(requested) > 1:
        raise BadRequestError(t("gpu_change.single_gpu_only"))
    if len(current) >= 2:
        raise BadRequestError(t("gpu_change.multi_gpu_admin_only"))


def _fill_profiles(
    lookups: _Lookups, requested: Sequence[GpuSpec], chosen: str
) -> list[GpuSpec]:
    """沒指定規格的 vGPU 卡補成選定節點上 VRAM 最小的規格。

    只補 ``_resolve`` 在這個節點上檢查過的卡，用同一次的查詢結果：那時已確認
    沒指定規格的 vGPU 卡建得出至少一種，所以清單不會是空的。保留不動的卡原樣留著。
    """
    filled: list[GpuSpec] = []
    flags = _new_cards(lookups, requested, chosen)
    for spec, new in zip(requested, flags, strict=True):
        if new and not spec.mdev_profile:
            creatable = lookups.creatable(spec.mapping_id, chosen)
            if creatable is not None:
                if creatable:
                    spec = GpuSpec(spec.mapping_id, creatable[0])
                elif _detaches_own_card(
                    lookups, requested, chosen, spec.mapping_id
                ):
                    # 換掉自己掛著的卡時即時探測可能被舊卡佔滿，改看規格目錄
                    # 挑 VRAM 最小的，拔卡後由套用流程重探確認。
                    candidates = [
                        profile
                        for profile in lookups.catalog_profiles(
                            spec.mapping_id, chosen
                        )
                        if profile.vram_mb > 0
                        and profile.max_instances > 0
                        and gpu_service.is_valid_mdev_profile(profile.mdev_type)
                    ]
                    if not candidates:
                        raise BadRequestError(
                            t("gpu_change.gpu_full", mapping_id=spec.mapping_id)
                        )
                    chosen_profile = min(
                        candidates,
                        key=lambda profile: (profile.vram_mb, profile.mdev_type),
                    )
                    spec = GpuSpec(spec.mapping_id, chosen_profile.mdev_type)
                else:
                    raise BadRequestError(
                        t("gpu_change.gpu_full", mapping_id=spec.mapping_id)
                    )
        filled.append(spec)
    return filled


def _validate_request(
    lookups: _Lookups,
    *,
    requested: Sequence[GpuSpec],
    current: Sequence[VmGpu],
    enforce_single: bool,
    allow_no_change: bool,
) -> tuple[NodeResolution, list[GpuSpec]]:
    """Validate one concrete request with the write path's exact policy."""
    if enforce_single:
        _require_single(requested, current)
    if not allow_no_change and gpu_assignment_service.same_gpus(current, requested):
        raise BadRequestError(t("gpu_change.no_change"))
    resolution = _resolve(lookups, requested)
    if resolution.node is None:
        assert resolution.reason is not None
        raise BadRequestError(resolution.reason)
    filled = _fill_profiles(lookups, requested, resolution.node)
    # 補出來的規格可能剛好就是現在掛的（只寫 gpu0、補出來也是目前的 nvidia-4）
    if not allow_no_change and gpu_assignment_service.same_gpus(current, filled):
        raise BadRequestError(t("gpu_change.no_change"))
    return resolution, filled


def validate_gpu_change(
    session: Session,
    *,
    vmid: int,
    resource_info: dict[str, Any],
    requested: Sequence[GpuSpec],
    enforce_single: bool,
    exclude_request_id: uuid.UUID | None = None,
    allow_no_change: bool = False,
) -> ValidatedGpuChange:
    """送單、核准、套用共用的檢查，不通過拋 BadRequestError（回收桶裡的機器照
    ``ensure_not_in_recycle_bin`` 拋的例外）。

    ``enforce_single``：一般使用者只能申請一張、機器已有多張時不能送。通過後
    ``requested`` 是補好 vGPU 規格的清單，``target_node`` 是要搬去的節點。

    ``allow_no_change``：只跳過「和目前一樣」那一項，其餘照查。只有開始套用時
    傳 True：上一次可能已經套用、只是讀回失敗，重試要交給 runner 直接成功。
    """
    _require_machine_adjustable(session, vmid=vmid, resource_info=resource_info)
    _require_valid_format(requested)
    node = str(resource_info["node"])
    _require_mappings_exist(node, requested)
    current = gpu_assignment_service.list_vm_gpus(node, vmid)
    lookups = _Lookups(
        session=session,
        vmid=vmid,
        node=node,
        exclude_request_id=exclude_request_id,
        current=current,
    )
    resolution, filled = _validate_request(
        lookups,
        requested=requested,
        current=current,
        enforce_single=enforce_single,
        allow_no_change=allow_no_change,
    )
    return ValidatedGpuChange(
        current=current,
        requested=filled,
        target_node=resolution.node if resolution.needs_move else None,
        target_storage=resolution.target_storage if resolution.needs_move else None,
    )


# ---------------------------------------------------------------------------
# 畫面用
# ---------------------------------------------------------------------------


def vm_gpus_public(
    session: Session, *, vmid: int, resource_info: dict[str, Any], fixed_spec: bool
) -> VmGpusPublic:
    """機器目前掛的顯卡（型號與 vGPU 規格名稱），以及能不能調整。

    LXC 沒有顯卡、不讀設定；範本的母機與規格固定的機器照樣列出掛著的卡。
    """
    node = str(resource_info["node"])
    if not _is_qemu(resource_info):
        return VmGpusPublic(data=[], node=node, adjustable=False, locked_reason="lxc")
    data = gpu_assignment_service.describe_gpus(
        node, gpu_assignment_service.list_vm_gpus(node, vmid)
    )
    locked_reason: Literal["template", "fixed_spec"] | None = None
    if _is_template(session, vmid=vmid, resource_info=resource_info):
        locked_reason = "template"
    elif fixed_spec:
        locked_reason = "fixed_spec"
    return VmGpusPublic(
        data=data,
        node=node,
        adjustable=locked_reason is None,
        locked_reason=locked_reason,
    )


def gpu_options(
    session: Session,
    *,
    vmid: int,
    resource_info: dict[str, Any],
    mode: Literal["replace", "add"],
    enforce_single: bool = False,
) -> VmGpuOptionsPublic:
    """這台機器可以選的顯卡，來源是 ``list_gpu_options(node)``（已限同連線）。

    ``replace``：只要這一張；``add``：目前掛的（照原規格）再加這一張。空白
    預設與每個 concrete profile 都依寫入端的同一套 policy 評估，共用 ``_Lookups``
    的查詢快取。``enforce_single`` 與送單的非管理員單卡規則一致；被擋下的項目
    保留阻擋原因，不回傳可選項目。
    """
    _require_machine_adjustable(session, vmid=vmid, resource_info=resource_info)
    node = str(resource_info["node"])
    lookups = _Lookups(session=session, vmid=vmid, node=node)
    current = lookups.attached()
    base = (
        [GpuSpec(gpu.mapping_id, gpu.mdev_profile) for gpu in current]
        if mode == "add"
        else []
    )
    data = [
        _option(
            lookups,
            option,
            base,
            current=current,
            enforce_single=enforce_single,
        )
        for option in gpu_service.list_gpu_options(node)
    ]
    return VmGpuOptionsPublic(data=data, current_node=node)


@dataclass
class _OptionCandidate:
    profile: str | None
    resolution: NodeResolution | None = None
    reason: str | None = None

    @property
    def valid(self) -> bool:
        return (
            self.reason is None
            and self.resolution is not None
            and self.resolution.node is not None
        )


def _evaluate_option_candidate(
    lookups: _Lookups,
    *,
    profile: str | None,
    requested: Sequence[GpuSpec],
    current: Sequence[VmGpu],
    enforce_single: bool,
) -> _OptionCandidate:
    try:
        resolution, _filled = _validate_request(
            lookups,
            requested=requested,
            current=current,
            enforce_single=enforce_single,
            allow_no_change=False,
        )
    except BadRequestError as exc:
        return _OptionCandidate(profile=profile, reason=exc.message)
    return _OptionCandidate(profile=profile, resolution=resolution)


def _option(
    lookups: _Lookups,
    option: GPUSummary,
    base: Sequence[GpuSpec],
    *,
    current: Sequence[VmGpu],
    enforce_single: bool,
) -> VmGpuOption:
    def evaluate(profile: str | None) -> _OptionCandidate:
        return _evaluate_option_candidate(
            lookups,
            profile=profile,
            requested=[*base, GpuSpec(option.mapping_id, profile)],
            current=current,
            enforce_single=enforce_single,
        )

    # 這個 mapping 的各組需求（空白預設＋每個規格）先一次算好空位，
    # 逐組評估時共用同一次用量掃描、預留帳本與逐節點明細。
    lookups.prefetch_requested_free(
        option.mapping_id,
        [
            [
                spec
                for spec in [*base, GpuSpec(option.mapping_id, profile)]
                if spec.mapping_id == option.mapping_id
            ]
            for profile in [None, *(p.mdev_type for p in option.profiles)]
        ],
    )

    # The blank request uses the write path's default-profile filling. Each
    # concrete profile is then validated independently, so a no-op default or
    # current profile cannot hide a valid alternative.
    candidates = [
        evaluate(None),
        *(evaluate(profile.mdev_type) for profile in option.profiles),
    ]
    valid_candidates = [candidate for candidate in candidates if candidate.valid]
    chosen_candidate = valid_candidates[0] if valid_candidates else None
    chosen_resolution = (
        chosen_candidate.resolution if chosen_candidate is not None else None
    )
    chosen = chosen_resolution.node if chosen_resolution is not None else None

    profile_candidates = {
        candidate.profile: candidate for candidate in candidates[1:]
    }
    profiles = []
    for profile in option.profiles:
        candidate = profile_candidates.get(profile.mdev_type)
        valid = candidate is not None and candidate.valid
        profiles.append(
            profile.model_copy(
                update={
                    "creatable": valid,
                    # 逐規格的原因（例如和目前掛著的規格相同），前端不可把
                    # creatable=False 一律說成記憶體不足
                    "blocked_reason": (
                        None if valid or candidate is None else candidate.reason
                    ),
                }
            )
        )

    blocked_reason: str | None = None
    if not valid_candidates:
        no_change = t("gpu_change.no_change")
        # Prefer a useful capacity/policy reason over a blank-default no-op
        # when no alternative is actionable at all.
        for candidate in candidates:
            if candidate.reason is not None and candidate.reason != no_change:
                blocked_reason = candidate.reason
                break
        if blocked_reason is None:
            blocked_reason = next(
                (
                    candidate.reason
                    for candidate in candidates
                    if candidate.reason is not None
                ),
                None,
            )

    return VmGpuOption(
        **option.model_dump(exclude={"profiles"}),
        profiles=profiles,
        selectable=bool(valid_candidates),
        blocked_reason=blocked_reason,
        needs_move=(
            chosen_resolution.needs_move if chosen_resolution is not None else False
        ),
        target_node=(
            chosen
            if chosen_resolution is not None and chosen_resolution.needs_move
            else None
        ),
        node_free=lookups.free_slots(option.mapping_id).get(chosen, 0) if chosen else 0,
    )


__all__ = [
    "NodeResolution",
    "ValidatedGpuChange",
    "gpu_options",
    "occupancy_window",
    "resolve_node",
    "validate_gpu_change",
    "vm_gpus_public",
]
