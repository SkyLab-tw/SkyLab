"""顯卡調整申請（change_type=gpu）的請求 schema 驗證。"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from app.schemas import GpuSelection, SpecChangeRequestCreate
from app.schemas.gpu import VmGpusUpdate

REASON = "Need a GPU for the deep learning course"
RTX = {"mapping_id": "rtx4090", "mdev_profile": None}


def _create(**fields: Any) -> SpecChangeRequestCreate:
    return SpecChangeRequestCreate(vmid=150, reason=REASON, **fields)


@pytest.mark.parametrize(
    "extra",
    [
        {"requested_cpu": 4},
        {"requested_memory": 4096},
        {"requested_disk": 40},
        {"requested_expiry_date": date(2027, 1, 31)},
        {"requested_no_expiry": True},
    ],
)
def test_schema_gpu_requires_list_and_no_other_fields(extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _create(change_type="gpu")
    with pytest.raises(ValidationError):
        _create(change_type="gpu", requested_gpus=[RTX], **extra)

    # 空清單＝不要顯卡
    assert _create(change_type="gpu", requested_gpus=[]).requested_gpus == []
    created = _create(
        change_type="gpu",
        requested_gpus=[RTX, {"mapping_id": "h200", "mdev_profile": "nvidia-1436"}],
    )
    assert created.requested_gpus == [
        GpuSelection(mapping_id="rtx4090", mdev_profile=None),
        GpuSelection(mapping_id="h200", mdev_profile="nvidia-1436"),
    ]


@pytest.mark.parametrize("requested_gpus", [[RTX], []])
def test_schema_rejects_requested_gpus_on_other_types(
    requested_gpus: list[dict[str, Any]],
) -> None:
    with pytest.raises(ValidationError):
        _create(change_type="combined", requested_cpu=4, requested_gpus=requested_gpus)
    with pytest.raises(ValidationError):
        _create(
            change_type="expiry",
            requested_expiry_date=date(2027, 1, 31),
            requested_gpus=requested_gpus,
        )


def test_gpu_selection_blank_profile_is_none() -> None:
    # 既有 GPUSummary 用 "" 表示直通卡；選項原樣帶進申請時要存成 None，
    # 之後和 PVE 現況 ("a", None) 比對才不會被當成有變更
    assert GpuSelection(mapping_id="a", mdev_profile="").mdev_profile is None
    assert GpuSelection(mapping_id="a", mdev_profile="  ").mdev_profile is None
    assert (
        GpuSelection(mapping_id="a", mdev_profile="nvidia-1436").mdev_profile
        == "nvidia-1436"
    )
    assert GpuSelection(mapping_id="a").mdev_profile is None

    created = _create(
        change_type="gpu", requested_gpus=[{"mapping_id": "a", "mdev_profile": ""}]
    )
    assert created.requested_gpus == [GpuSelection(mapping_id="a", mdev_profile=None)]


def test_schema_expiry_cannot_carry_spec_fields() -> None:
    # 延期核准時不改規格、不查配額：夾帶 CPU／記憶體／磁碟要在 schema 階段擋下，
    # 否則審核頁與稽核會寫「已套用」，機器實際卻沒變
    for extra in (
        {"requested_cpu": 16},
        {"requested_memory": 8192},
        {"requested_disk": 100},
    ):
        with pytest.raises(ValidationError):
            _create(
                change_type="expiry", requested_expiry_date=date(2027, 1, 31), **extra
            )
        with pytest.raises(ValidationError):
            _create(change_type="expiry", requested_no_expiry=True, **extra)
    created = _create(change_type="expiry", requested_expiry_date=date(2027, 1, 31))
    assert created.requested_expiry_date == date(2027, 1, 31)


def test_schema_non_expiry_cannot_carry_expiry_fields() -> None:
    for change_type, fields in (
        ("cpu", {"requested_cpu": 4}),
        ("memory", {"requested_memory": 4096}),
        ("disk", {"requested_disk": 40}),
        ("combined", {"requested_cpu": 4}),
    ):
        with pytest.raises(ValidationError):
            _create(
                change_type=change_type,
                requested_expiry_date=date(2027, 1, 31),
                **fields,
            )
        with pytest.raises(ValidationError):
            _create(change_type=change_type, requested_no_expiry=True, **fields)


def test_gpu_selection_limits() -> None:
    with pytest.raises(ValidationError):
        GpuSelection(mapping_id="")
    with pytest.raises(ValidationError):
        GpuSelection(mapping_id="x" * 129)
    with pytest.raises(ValidationError):
        GpuSelection(mapping_id="rtx4090", mdev_profile="n" * 65)
    assert GpuSelection(mapping_id="x" * 128, mdev_profile="n" * 64).mdev_profile

    seventeen = [RTX] * 17
    with pytest.raises(ValidationError):
        _create(change_type="gpu", requested_gpus=seventeen)
    with pytest.raises(ValidationError):
        VmGpusUpdate(gpus=seventeen)
    assert len(VmGpusUpdate(gpus=[RTX] * 16).gpus) == 16
