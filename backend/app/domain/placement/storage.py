from __future__ import annotations

import copy

from app.domain.placement.models import (
    PlacementTuning,
    StorageSelection,
    WorkingStoragePool,
)
from app.domain.placement.schemas import ResourceType
from app.domain.placement.scorer import projected_share, storage_contention_penalty

STORAGE_SPEED_RANK = {"nvme": 0, "ssd": 1, "hdd": 2, "unknown": 3}


def copy_storage_pools(
    pools_by_node: dict[str, list[WorkingStoragePool]],
) -> dict[str, list[WorkingStoragePool]]:
    """複製各節點的儲存池清單，改動複本不影響原本的。

    共享儲存在每個節點的清單裡是同一個物件（放一台扣一次，所有節點都要
    看得到），複本之間也要維持同一個物件，不可逐節點各複製一份。
    """
    copies: dict[int, WorkingStoragePool] = {}
    result: dict[str, list[WorkingStoragePool]] = {}
    for node, pools in pools_by_node.items():
        copied = []
        for pool in pools:
            if id(pool) not in copies:
                copies[id(pool)] = copy.copy(pool)
            copied.append(copies[id(pool)])
        result[node] = copied
    return result


def _used_gb(pool: WorkingStoragePool) -> float:
    """實體已用量加上已預留的超賣量（實體用完後 avail_gb 停在 0）。"""
    return max(pool.total_gb - pool.avail_gb, 0.0) + max(
        float(pool.overcommit_used_gb), 0.0
    )


def remaining_gb(pool: WorkingStoragePool, disk_overcommit_ratio: float) -> float:
    """儲存區還能再放多少 GB（含超賣額度），與試放（select／reserve）同一套算法。"""
    effective_total = float(pool.total_gb) * max(disk_overcommit_ratio, 1.0)
    return max(effective_total - _used_gb(pool), max(float(pool.avail_gb), 0.0), 0.0)


def select_best_storage_for_request(
    *,
    storage_pools: list[WorkingStoragePool],
    resource_type: ResourceType,
    disk_gb: int,
    disk_overcommit_ratio: float,
    tuning: PlacementTuning,
) -> StorageSelection | None:
    if disk_gb <= 0:
        return None

    capable = [
        pool
        for pool in storage_pools
        if pool.active
        and pool.enabled
        and ((resource_type == "lxc" and pool.can_lxc) or (resource_type == "vm" and pool.can_vm))
    ]
    if not capable:
        return None

    normal = [pool for pool in capable if pool.avail_gb + 1e-9 >= float(disk_gb)]
    if normal:
        chosen = min(
            normal,
            key=lambda pool: (
                STORAGE_SPEED_RANK.get(pool.speed_tier, 3),
                storage_contention_penalty(
                    projected_share=projected_share(
                        used=_used_gb(pool) + float(disk_gb),
                        total=max(pool.total_gb, 1.0),
                    ),
                    placed_count=pool.placed_count,
                    overcommit_placed_count=pool.overcommit_placed_count,
                    tuning=tuning,
                    overcommit=False,
                ),
                int(pool.user_priority or 5),
                pool.placed_count,
                -float(pool.avail_gb),
                pool.storage,
            ),
        )
        selected_projected_share = projected_share(
            used=_used_gb(chosen) + float(disk_gb),
            total=max(chosen.total_gb, 1.0),
        )
        return StorageSelection(
            pool=chosen,
            projected_share=selected_projected_share,
            speed_rank=STORAGE_SPEED_RANK.get(chosen.speed_tier, 3),
            user_priority=int(chosen.user_priority or 5),
            contention_penalty=storage_contention_penalty(
                projected_share=selected_projected_share,
                placed_count=chosen.placed_count,
                overcommit_placed_count=chosen.overcommit_placed_count,
                tuning=tuning,
                overcommit=False,
            ),
        )

    overcommit = [
        pool
        for pool in capable
        if (
            max(
                float(pool.total_gb) * max(disk_overcommit_ratio, 1.0)
                - _used_gb(pool),
                0.0,
            )
            + 1e-9
        )
        >= float(disk_gb)
    ]
    if not overcommit:
        return None

    chosen = min(
        overcommit,
        key=lambda pool: (
            storage_contention_penalty(
                projected_share=projected_share(
                    used=_used_gb(pool) + float(disk_gb),
                    total=max(float(pool.total_gb) * max(disk_overcommit_ratio, 1.0), 1.0),
                ),
                placed_count=pool.placed_count,
                overcommit_placed_count=pool.overcommit_placed_count,
                tuning=tuning,
                overcommit=True,
            ),
            pool.overcommit_placed_count,
            STORAGE_SPEED_RANK.get(pool.speed_tier, 3),
            int(pool.user_priority or 5),
            -max(
                float(pool.total_gb) * max(disk_overcommit_ratio, 1.0)
                - _used_gb(pool),
                0.0,
            ),
            pool.storage,
        ),
    )
    effective_total = max(float(chosen.total_gb) * max(disk_overcommit_ratio, 1.0), 1.0)
    current_used = _used_gb(chosen)
    selected_projected_share = projected_share(
        used=current_used + float(disk_gb),
        total=effective_total,
    )
    return StorageSelection(
        pool=chosen,
        projected_share=selected_projected_share,
        speed_rank=STORAGE_SPEED_RANK.get(chosen.speed_tier, 3),
        user_priority=int(chosen.user_priority or 5),
        contention_penalty=storage_contention_penalty(
            projected_share=selected_projected_share,
            placed_count=chosen.placed_count,
            overcommit_placed_count=chosen.overcommit_placed_count,
            tuning=tuning,
            overcommit=True,
        ),
    )


def reserve_storage_pool(
    *,
    selection: StorageSelection,
    disk_gb: int,
    disk_overcommit_ratio: float,
) -> None:
    pool = selection.pool
    remaining_physical = max(float(pool.avail_gb), 0.0)
    requested = float(max(disk_gb, 0))
    if remaining_physical + 1e-9 >= requested:
        pool.avail_gb = max(remaining_physical - requested, 0.0)
        pool.placed_count += 1
        return

    current_used = _used_gb(pool)
    effective_total = max(float(pool.total_gb) * max(disk_overcommit_ratio, 1.0), float(pool.total_gb))
    remaining_effective = max(effective_total - current_used, 0.0)
    if remaining_effective + 1e-9 >= requested:
        pool.avail_gb = max(remaining_physical - requested, 0.0)
        pool.overcommit_used_gb += requested - remaining_physical
        pool.overcommit_placed_count += 1
        return

    raise ValueError(f"Storage pool {pool.storage} does not have enough capacity")
