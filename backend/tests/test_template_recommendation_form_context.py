from datetime import UTC, datetime, timedelta, timezone

from app.ai.template_recommendation.recommendation_service import (
    _end_of_day_after_days,
    _period_days,
    _schedule_days,
    _schedule_for_duration,
    normalize_ai_result,
    prompt_form_context,
    rule_based_ai_result,
)
from app.ai.template_recommendation.schemas import (
    RecommendationFormContext,
    RecommendationRequest,
    ScheduleOptionContext,
)


def test_form_context_accepts_complete_prefill_and_schedule_options() -> None:
    start = datetime(2026, 7, 20, 10, tzinfo=UTC)
    context = RecommendationFormContext(
        resource_type="vm",
        mode="scheduled",
        hostname="ai-lab",
        reason="課程模型推論",
        vm_template_id=9000,
        username="student",
        cores=4,
        memory_mb=8192,
        disk_gb=40,
        storage="local-lvm",
        selected_gpu_mapping_id="gpu-a",
        schedule_options=[
            {
                "start_at": start,
                "end_at": start + timedelta(hours=1),
                "status": "available",
                "recommended_nodes": ["pve-gpu-01"],
            }
        ],
    )

    assert context.hostname == "ai-lab"
    assert context.memory_mb == 8192
    assert context.schedule_options[0].recommended_nodes == ["pve-gpu-01"]


def test_form_context_keeps_the_selected_lxc_application_template() -> None:
    # 選了容器應用範本時 ostemplate 會被清空，lxc_template_id 才是
    # 表單快照裡還留得住的已選範本（PVE VMID），比照 vm_template_id。
    context = RecommendationFormContext(
        resource_type="lxc",
        lxc_os_image=None,
        lxc_template_id=9100,
    )

    assert context.lxc_template_id == 9100
    assert context.model_dump(mode="json")["lxc_template_id"] == 9100
    # 沒選範本時預設為 None，不影響既有的基礎映像路徑
    assert RecommendationFormContext().lxc_template_id is None


def test_prompt_form_context_includes_the_selected_lxc_template() -> None:
    request = RecommendationRequest(
        goal="記憶體改大一點",
        form_context=RecommendationFormContext(
            resource_type="lxc",
            lxc_os_image=None,
            lxc_template_id=9100,
        ),
    )

    assert prompt_form_context(request)["lxc_template_id"] == 9100


def test_normalizer_selects_only_available_gpu_and_valid_schedule() -> None:
    start = datetime(2026, 7, 20, 10, tzinfo=UTC)
    end = start + timedelta(hours=4)
    request = RecommendationRequest(
        goal="需要 GPU 執行模型推論",
        requires_gpu=True,
        form_context=RecommendationFormContext(
            resource_type="vm",
            mode="scheduled",
            schedule_options=[{"start_at": start, "end_at": end}],
        ),
    )
    result = normalize_ai_result(
        {
            "form_prefill": {
                "resource_type": "vm",
                "mode": "scheduled",
                "gpu_mapping_id": "gpu-full",
                "start_at": start.isoformat(),
                "end_at": end.isoformat(),
                "cores": 4,
                "memory_mb": 8192,
                "disk_gb": 40,
            }
        },
        request,
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [],
            "gpu_options": [
                {"mapping_id": "gpu-full", "available_count": 0, "total_vram_mb": 24576},
                {"mapping_id": "gpu-free", "available_count": 1, "total_vram_mb": 16384},
            ],
        },
    )

    prefill = result["final_plan"]["form_prefill"]
    assert prefill["gpu_mapping_id"] == "gpu-free"
    assert prefill["start_at"] == start.isoformat()
    assert prefill["end_at"] == end.isoformat()
    assert prefill["storage"] == "local-lvm"


_RESOURCES_FALLBACK = {
    "lxc_os_images": [
        {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
    ],
    "vm_operating_systems": [
        {"template_id": 9001, "label": "Windows 11"},
        {"template_id": 9002, "label": "Ubuntu 24.04 Desktop"},
    ],
    "application_templates": [],
    "gpu_options": [],
}

N8N_CATALOG = [
    {
        "template_id": 9100,
        "name": "n8n 自動化流程",
        "description": "已安裝 n8n 與 PostgreSQL，開機即可使用",
        "resource_type": "lxc",
        "cores": 2,
        "memory_mb": 4096,
        "disk_gb": 16,
    },
    {
        "template_id": 9200,
        "name": "Jupyter 資料分析",
        "description": "已安裝 JupyterLab",
        "resource_type": "qemu",
        "cores": 4,
        "memory_mb": 8192,
        "disk_gb": 40,
    },
]


def _plan(prefill: dict) -> dict:
    return normalize_ai_result(
        {"form_prefill": prefill},
        RecommendationRequest(goal="想要一台跑 n8n 的機器"),
        [],
        resource_options={
            "lxc_os_images": [{"value": "local:vztmpl/debian-12.tar.zst"}],
            "vm_operating_systems": [{"template_id": 8000, "label": "Ubuntu 22.04"}],
            "application_templates": N8N_CATALOG,
            "gpu_options": [],
        },
    )["final_plan"]["form_prefill"]


def test_planner_may_clone_a_container_application_template() -> None:
    prefill = _plan(
        {"resource_type": "lxc", "lxc_template_id": 9100, "cores": 2, "memory_mb": 4096}
    )

    assert prefill["lxc_template_id"] == 9100
    # 走克隆路徑時不能同時帶基礎映像，否則申請表單會兩邊都填
    assert prefill["lxc_os_image"] == ""


def test_an_unknown_template_id_falls_back_to_a_base_image() -> None:
    prefill = _plan({"resource_type": "lxc", "lxc_template_id": 4242})

    assert prefill["lxc_template_id"] == 0
    assert prefill["lxc_os_image"] == "local:vztmpl/debian-12.tar.zst"


def test_a_container_template_cannot_be_used_as_a_vm_source() -> None:
    prefill = _plan({"resource_type": "vm", "vm_template_id": 9100})

    # 9100 是容器範本，不在 VM 候選內，只能退回可用的 VM 來源
    assert prefill["vm_template_id"] in {8000, 9200}


def test_a_vm_application_template_stays_selectable() -> None:
    prefill = _plan({"resource_type": "vm", "vm_template_id": 9200})

    assert prefill["vm_template_id"] == 9200


def _plan_with_form(prefill: dict, form_context: RecommendationFormContext) -> dict:
    return normalize_ai_result(
        {"form_prefill": prefill},
        RecommendationRequest(
            goal="想要一台跑 n8n 的機器", form_context=form_context
        ),
        [],
        resource_options={
            "lxc_os_images": [{"value": "local:vztmpl/debian-12.tar.zst"}],
            "vm_operating_systems": [{"template_id": 8000, "label": "Ubuntu 22.04"}],
            "application_templates": N8N_CATALOG,
            "gpu_options": [],
        },
    )["final_plan"]["form_prefill"]


def test_normalizer_keeps_form_lxc_template_when_model_omits_it() -> None:
    # 選了容器範本後 ostemplate 為空，模型沒再選一次時要沿用表單的範本，
    # 不能退到第一個基礎映像
    prefill = _plan_with_form(
        {"resource_type": "lxc", "cores": 2, "memory_mb": 4096},
        RecommendationFormContext(
            resource_type="lxc", lxc_os_image=None, lxc_template_id=9100
        ),
    )

    assert prefill["lxc_template_id"] == 9100
    assert prefill["lxc_os_image"] == ""


def test_normalizer_model_lxc_template_overrides_form_selection() -> None:
    catalog = [
        *N8N_CATALOG,
        {
            "template_id": 9300,
            "name": "WordPress 部落格",
            "description": "已安裝 WordPress",
            "resource_type": "lxc",
            "cores": 2,
            "memory_mb": 4096,
            "disk_gb": 16,
        },
    ]
    prefill = normalize_ai_result(
        {"form_prefill": {"resource_type": "lxc", "lxc_template_id": 9100}},
        RecommendationRequest(
            goal="想要一台跑 n8n 的機器",
            form_context=RecommendationFormContext(
                resource_type="lxc", lxc_os_image=None, lxc_template_id=9300
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [{"value": "local:vztmpl/debian-12.tar.zst"}],
            "vm_operating_systems": [{"template_id": 8000, "label": "Ubuntu 22.04"}],
            "application_templates": catalog,
            "gpu_options": [],
        },
    )["final_plan"]["form_prefill"]

    assert prefill["lxc_template_id"] == 9100


def test_normalizer_model_base_image_choice_overrides_form_lxc_template() -> None:
    # 模型明確改選清單內的基礎映像（lxc_template_id=0）就是換來源，
    # 不可被表單已選的應用範本蓋掉
    prefill = normalize_ai_result(
        {
            "form_prefill": {
                "resource_type": "lxc",
                "lxc_template_id": 0,
                "lxc_os_image": "local:vztmpl/ubuntu-24.04.tar.zst",
            }
        },
        RecommendationRequest(
            goal="改用空白的 Ubuntu 容器就好",
            form_context=RecommendationFormContext(
                resource_type="lxc", lxc_os_image=None, lxc_template_id=9100
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [
                {"value": "local:vztmpl/debian-12.tar.zst"},
                {"value": "local:vztmpl/ubuntu-24.04.tar.zst"},
            ],
            "vm_operating_systems": [{"template_id": 8000, "label": "Ubuntu 22.04"}],
            "application_templates": N8N_CATALOG,
            "gpu_options": [],
        },
    )["final_plan"]["form_prefill"]

    assert prefill["lxc_template_id"] == 0
    assert prefill["lxc_os_image"] == "local:vztmpl/ubuntu-24.04.tar.zst"


def test_normalizer_unknown_model_image_keeps_form_lxc_template() -> None:
    # 模型給了清單外的映像等於沒指定有效的 LXC 來源，仍沿用表單範本
    prefill = normalize_ai_result(
        {
            "form_prefill": {
                "resource_type": "lxc",
                "lxc_template_id": 0,
                "lxc_os_image": "local:vztmpl/not-a-real-image.tar.zst",
            }
        },
        RecommendationRequest(
            goal="記憶體改大一點",
            form_context=RecommendationFormContext(
                resource_type="lxc", lxc_os_image=None, lxc_template_id=9100
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [{"value": "local:vztmpl/debian-12.tar.zst"}],
            "vm_operating_systems": [{"template_id": 8000, "label": "Ubuntu 22.04"}],
            "application_templates": N8N_CATALOG,
            "gpu_options": [],
        },
    )["final_plan"]["form_prefill"]

    assert prefill["lxc_template_id"] == 9100
    assert prefill["lxc_os_image"] == ""


def test_normalizer_unknown_form_lxc_template_falls_back_to_base_image() -> None:
    prefill = _plan_with_form(
        {"resource_type": "lxc"},
        RecommendationFormContext(
            resource_type="lxc", lxc_os_image=None, lxc_template_id=4242
        ),
    )

    assert prefill["lxc_template_id"] == 0
    assert prefill["lxc_os_image"] == "local:vztmpl/debian-12.tar.zst"


def test_rule_based_keeps_form_lxc_template_when_goal_names_no_template() -> None:
    # 規則配置只靠名稱比對：對話沒提到範本名稱時，仍要保留表單已選的範本
    request = RecommendationRequest(
        goal="記憶體改大一點",
        form_context=RecommendationFormContext(
            resource_type="lxc", lxc_os_image=None, lxc_template_id=9100
        ),
    )
    resources = {
        "lxc_os_images": [{"value": "local:vztmpl/debian-12.tar.zst"}],
        "vm_operating_systems": [{"template_id": 8000, "label": "Ubuntu 22.04"}],
        "application_templates": N8N_CATALOG,
        "gpu_options": [],
    }
    prefill = normalize_ai_result(
        rule_based_ai_result(request, resource_options=resources),
        request,
        [],
        resource_options=resources,
        fallback=True,
    )["final_plan"]["form_prefill"]

    assert prefill["lxc_template_id"] == 9100
    assert prefill["lxc_os_image"] == ""


def test_model_without_resource_type_keeps_form_vm_selection() -> None:
    # 模型沒給 resource_type 時，表單已選 VM 來源不該被預設值改成 LXC
    request = RecommendationRequest(
        goal="架網站",
        form_context=RecommendationFormContext(
            resource_type="vm",
            vm_template_id=9002,
        ),
    )
    result = normalize_ai_result(
        {},
        request,
        [],
        resource_options=_RESOURCES_FALLBACK,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert prefill["vm_template_id"] == 9002


def test_model_without_resource_type_keeps_form_lxc_image() -> None:
    request = RecommendationRequest(
        goal="架網站",
        form_context=RecommendationFormContext(
            resource_type="lxc",
            lxc_os_image="local:vztmpl/debian-12.tar.zst",
        ),
    )
    result = normalize_ai_result(
        {},
        request,
        [],
        resource_options=_RESOURCES_FALLBACK,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "lxc"
    assert prefill["lxc_os_image"] == "local:vztmpl/debian-12.tar.zst"


def test_model_without_resource_type_desktop_need_upgrades_form_lxc_to_vm() -> None:
    # 模型沒給類型、表單殘留 LXC 映像時，需求需要 VM 就改用 VM；
    # 替容器配的規格不可直接沿用，要以 VM 規則規格為下限
    request = RecommendationRequest(
        goal="寫程式要圖形桌面",
        needs_desktop=True,
        form_context=RecommendationFormContext(
            resource_type="lxc",
            lxc_os_image="deb",
            cores=2,
            memory_mb=2048,
            disk_gb=8,
        ),
    )
    result = normalize_ai_result(
        {},
        request,
        [],
        resource_options={
            "lxc_os_images": [{"value": "deb", "label": "debian"}],
            "vm_operating_systems": [
                {"template_id": 9002, "label": "Ubuntu Desktop"}
            ],
            "application_templates": [],
            "gpu_options": [],
        },
        fallback=True,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert prefill["vm_template_id"] == 9002
    assert prefill["lxc_os_image"] == ""
    assert prefill["memory_mb"] >= 4096
    assert prefill["disk_gb"] >= 32


def test_chinese_hostname_falls_back_to_default() -> None:
    result = normalize_ai_result(
        {"form_prefill": {"hostname": "課程網站"}},
        RecommendationRequest(goal="架網站"),
        [],
        resource_options=_RESOURCES_FALLBACK,
    )
    assert result["final_plan"]["form_prefill"]["hostname"] == "ai-generated-host"


def test_hostname_keeps_only_ascii_and_strips_trailing_dash_after_truncation() -> None:
    result = normalize_ai_result(
        {"form_prefill": {"hostname": "My_Host!!" + "x" * 60 + "-y"}},
        RecommendationRequest(goal="架網站"),
        [],
        resource_options=_RESOURCES_FALLBACK,
    )
    hostname = result["final_plan"]["form_prefill"]["hostname"]
    assert hostname == "my-host-" + "x" * 55
    assert len(hostname) <= 63
    assert not hostname.endswith("-")


def test_hostname_truncation_does_not_leave_trailing_dash() -> None:
    result = normalize_ai_result(
        {"form_prefill": {"hostname": "a" * 62 + "-" + "b" * 10}},
        RecommendationRequest(goal="架網站"),
        [],
        resource_options=_RESOURCES_FALLBACK,
    )
    assert result["final_plan"]["form_prefill"]["hostname"] == "a" * 62


def test_base_vm_image_disk_floor_raises_model_disk_and_reason() -> None:
    # 基礎映像本身 64 GB：模型給 40 GB 時，預填、摘要與申請原因都要
    # 跟著抬到 64，否則表單載入後欄位會變、文字卻還是 40
    result = normalize_ai_result(
        {
            "form_prefill": {
                "resource_type": "vm",
                "vm_template_id": 9001,
                "cores": 2,
                "memory_mb": 4096,
                "disk_gb": 40,
            }
        },
        RecommendationRequest(goal="要一台 Windows 機器"),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [
                {
                    "template_id": 9001,
                    "label": "Windows 11",
                    "disk_gb": 64,
                    "is_windows": True,
                }
            ],
            "application_templates": [],
            "gpu_options": [],
        },
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["disk_gb"] == 64
    assert "64" in prefill["reason"]
    assert "64" in result["summary"]


def test_gpu_recomputed_with_picked_schedule_window() -> None:
    # 時段由 duration 挑成 14 天那個：載入時的清單兩張都空著，
    # 重算後只有 gpu-b 在該時段還有額度，挑卡要用重算後的清單
    start = datetime(2026, 7, 20, 10, tzinfo=UTC)
    short = {"start_at": start, "end_at": start + timedelta(days=7)}
    long = {"start_at": start, "end_at": start + timedelta(days=14)}
    seen_windows: list[tuple[object, object, bool]] = []

    def adjuster(start_at, end_at, open_ended):  # type: ignore[no-untyped-def]
        seen_windows.append((start_at, end_at, open_ended))
        return [
            {"mapping_id": "gpu-a", "available_count": 0, "total_vram_mb": 24576},
            {"mapping_id": "gpu-b", "available_count": 1, "total_vram_mb": 16384},
        ]

    result = normalize_ai_result(
        {
            "form_prefill": {
                "resource_type": "vm",
                "mode": "scheduled",
                "cores": 4,
                "memory_mb": 8192,
                "disk_gb": 40,
            }
        },
        RecommendationRequest(
            goal="需要 GPU 執行模型推論",
            requires_gpu=True,
            duration_days=14,
            form_context=RecommendationFormContext(
                resource_type="vm",
                mode="scheduled",
                schedule_options=[short, long],
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [{"template_id": 9001, "label": "Ubuntu 24.04"}],
            "application_templates": [],
            "gpu_options": [
                {"mapping_id": "gpu-a", "available_count": 1, "total_vram_mb": 24576},
                {"mapping_id": "gpu-b", "available_count": 1, "total_vram_mb": 16384},
            ],
        },
        gpu_window_adjuster=adjuster,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["gpu_mapping_id"] == "gpu-b"
    assert prefill["end_at"] == long["end_at"].isoformat()
    assert seen_windows == [(start, long["end_at"], False)]


def test_gpu_recompute_failure_keeps_loaded_options() -> None:
    # 重算回 None（查不到）時保留載入時的清單，不寫成沒有 GPU
    start = datetime(2026, 7, 20, 10, tzinfo=UTC)
    result = normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "mode": "scheduled"}},
        RecommendationRequest(
            goal="需要 GPU 執行模型推論",
            requires_gpu=True,
            form_context=RecommendationFormContext(
                resource_type="vm",
                mode="scheduled",
                schedule_options=[
                    {"start_at": start, "end_at": start + timedelta(days=7)}
                ],
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [{"template_id": 9001, "label": "Ubuntu 24.04"}],
            "application_templates": [],
            "gpu_options": [
                {"mapping_id": "gpu-a", "available_count": 1, "total_vram_mb": 24576},
            ],
        },
        gpu_window_adjuster=lambda *_args: None,
    )
    assert result["final_plan"]["form_prefill"]["gpu_mapping_id"] == "gpu-a"


def _afternoon_option(days: int) -> ScheduleOptionContext:
    # 起始日是今天 14:00、結束日是第 days 個日曆天的 23:59:59，
    # 前端 buildAiScheduleOptions 產生時段的實際形狀
    start = datetime(2027, 1, 4, 14, tzinfo=UTC)
    return ScheduleOptionContext(
        start_at=start,
        end_at=datetime(2027, 1, 4 + days - 1, 23, 59, 59, tzinfo=UTC),
    )


def test_schedule_days_counts_calendar_days_from_an_afternoon_start() -> None:
    # 1/4 14:00～1/17 23:59:59 經過只有 13 天多一點點，仍是 14 個日曆天
    assert _schedule_days(_afternoon_option(14)) == 14
    assert _schedule_days(_afternoon_option(15)) == 15


def test_period_days_counts_calendar_days_from_an_afternoon_start() -> None:
    start = datetime(2027, 1, 4, 14, tzinfo=UTC)
    end = datetime(2027, 1, 17, 23, 59, 59, tzinfo=UTC)
    assert _period_days(start, end) == 14


def test_schedule_days_counts_calendar_days_from_a_late_evening_start() -> None:
    # 1/4 22:30～1/17 23:59:59 經過只有 13 天多一點點，仍是 14 個日曆天
    option = ScheduleOptionContext(
        start_at=datetime(2027, 1, 4, 22, 30, tzinfo=UTC),
        end_at=datetime(2027, 1, 17, 23, 59, 59, tzinfo=UTC),
    )
    assert _schedule_days(option) == 14
    assert _period_days(option.start_at, option.end_at) == 14
    # 從 00:00 開始到第 14 天的 23:59:59 也是 14 天
    assert _period_days(
        datetime(2027, 1, 4, 0, tzinfo=UTC),
        datetime(2027, 1, 17, 23, 59, 59, tzinfo=UTC),
    ) == 14


def test_end_of_day_after_days_ends_at_the_last_calendar_day_from_an_afternoon_start() -> None:
    # 參考日尾是台北時間的 23:59:59（UTC 15:59:59）時，14 天的結束日仍是
    # 第 14 個日曆天（台北 1/17 23:59:59），不可落在第 15 個日曆天
    reference = datetime(2027, 1, 6, 15, 59, 59, tzinfo=UTC)
    assert _end_of_day_after_days(
        datetime(2027, 1, 4, 14, tzinfo=UTC), 14, reference_end_at=reference
    ) == datetime(2027, 1, 17, 15, 59, 59, tzinfo=UTC)
    assert _end_of_day_after_days(
        datetime(2027, 1, 4, 0, tzinfo=UTC), 14, reference_end_at=reference
    ) == datetime(2027, 1, 17, 15, 59, 59, tzinfo=UTC)
    assert _end_of_day_after_days(
        datetime(2027, 1, 4, 14, tzinfo=UTC), 1, reference_end_at=reference
    ) == datetime(2027, 1, 4, 15, 59, 59, tzinfo=UTC)
    # 參考日尾早於開始時間（台北 1/4 00:00）時，先進到開始日當地再往後加
    assert _end_of_day_after_days(
        datetime(2027, 1, 3, 16, tzinfo=UTC), 14, reference_end_at=reference
    ) == datetime(2027, 1, 17, 15, 59, 59, tzinfo=UTC)


def test_end_of_day_after_days_without_reference_keeps_elapsed_days() -> None:
    # 沒有參考日尾就不知道使用者時區：不猜 UTC 日尾，維持經過 days 天再扣一秒
    assert _end_of_day_after_days(datetime(2027, 1, 4, 14, tzinfo=UTC), 14) == (
        datetime(2027, 1, 4, 14, tzinfo=UTC) + timedelta(days=14) - timedelta(seconds=1)
    )


def test_normalizer_computes_end_from_start_only_without_extra_day() -> None:
    # 只填開始日（台北 1/4 14:00）、沒填結束日、duration_days 14：補出的
    # 結束日要是第 14 個日曆天的當地 23:59:59（UTC 15:59:59），不可多算一天
    result = normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "mode": "scheduled"}},
        RecommendationRequest(
            goal="想要一台機器",
            duration_days=14,
            form_context=RecommendationFormContext(
                resource_type="vm",
                mode="scheduled",
                start_at=datetime(2027, 1, 4, 6, tzinfo=UTC),
                schedule_options=[
                    ScheduleOptionContext(
                        start_at=datetime(2027, 1, 4, 6, tzinfo=UTC),
                        end_at=datetime(2027, 1, 6, 15, 59, 59, tzinfo=UTC),
                    )
                ],
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [{"template_id": 9001, "label": "Ubuntu 24.04"}],
            "application_templates": [],
            "gpu_options": [],
        },
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == datetime(2027, 1, 4, 6, tzinfo=UTC).isoformat()
    assert prefill["end_at"] == datetime(
        2027, 1, 17, 15, 59, 59, tzinfo=UTC
    ).isoformat()


def _normalize_end_with_reference(
    *,
    start_at: datetime,
    end_at: datetime | None,
    schedule_options: list[ScheduleOptionContext] | None = None,
) -> str:
    result = normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "mode": "scheduled"}},
        RecommendationRequest(
            goal="想要一台機器",
            duration_days=14,
            form_context=RecommendationFormContext(
                resource_type="vm",
                mode="scheduled",
                start_at=start_at,
                end_at=end_at,
                schedule_options=schedule_options or [],
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [{"template_id": 9001, "label": "Ubuntu 24.04"}],
            "application_templates": [],
            "gpu_options": [],
        },
    )
    return result["final_plan"]["form_prefill"]["end_at"]


def test_normalizer_uses_local_day_end_from_reference_end_at() -> None:
    # 參考日尾是台北時間的 23:59:59（UTC 15:59:59）：開始日是台北 1/4 時
    # 14 天的結束日要是台北 1/17 23:59:59，不可對齊到 UTC 日尾多出一天
    expected = datetime(2027, 1, 17, 15, 59, 59, tzinfo=UTC).isoformat()
    reference_end = datetime(2027, 1, 6, 15, 59, 59, tzinfo=UTC)
    # 只有開始日、從 schedule_options 取參考日尾
    assert _normalize_end_with_reference(
        start_at=datetime(2027, 1, 4, 6, tzinfo=UTC),
        end_at=None,
        schedule_options=[
            ScheduleOptionContext(
                start_at=datetime(2027, 1, 4, 6, tzinfo=UTC),
                end_at=reference_end,
            )
        ],
    ) == expected
    # 表單已有起訖、長度改成 14 天時，從原本的 end_at 取參考日尾
    assert _normalize_end_with_reference(
        start_at=datetime(2027, 1, 4, 6, tzinfo=UTC),
        end_at=reference_end,
    ) == expected
    # 開始時間剛過台北半夜：參考日尾在開始時間之前時，要先進到開始日當地
    assert _normalize_end_with_reference(
        start_at=datetime(2027, 1, 3, 16, tzinfo=UTC),
        end_at=None,
        schedule_options=[
            ScheduleOptionContext(
                start_at=datetime(2027, 1, 3, 16, tzinfo=UTC),
                end_at=reference_end,
            )
        ],
    ) == expected
    assert _normalize_end_with_reference(
        start_at=datetime(2027, 1, 3, 23, 30, tzinfo=UTC),
        end_at=None,
        schedule_options=[
            ScheduleOptionContext(
                start_at=datetime(2027, 1, 3, 23, 30, tzinfo=UTC),
                end_at=reference_end,
            )
        ],
    ) == expected
    # 表單 end_at 是手填的任意時刻（台北 10:00）時，優先用 schedule_options
    # 的日尾當參考，不可用表單 end_at 的時分秒（否則會推到 1/18 02:00）
    assert _normalize_end_with_reference(
        start_at=datetime(2027, 1, 4, 6, tzinfo=UTC),
        end_at=datetime(2027, 1, 6, 2, tzinfo=UTC),
        schedule_options=[
            ScheduleOptionContext(
                start_at=datetime(2027, 1, 3, 16, tzinfo=UTC),
                end_at=datetime(2027, 1, 5, 15, 59, 59, tzinfo=UTC),
            )
        ],
    ) == expected


def test_end_of_day_after_days_converts_offset_start_to_utc() -> None:
    # start_at 帶 +08:00（台北 1/4 14:00）時，先轉成 UTC 再套參考日尾的
    # 時分秒，不可把 UTC 的 15:59:59 套到當地日期（會變成台北 15:59:59）
    reference = datetime(2027, 1, 6, 15, 59, 59, tzinfo=UTC)
    assert _end_of_day_after_days(
        datetime(2027, 1, 4, 14, tzinfo=timezone(timedelta(hours=8))),
        14,
        reference_end_at=reference,
    ) == datetime(2027, 1, 17, 15, 59, 59, tzinfo=UTC)


def test_schedule_for_duration_picks_the_14_day_option_from_an_afternoon_start() -> None:
    fourteen = _afternoon_option(14)
    fifteen = _afternoon_option(15)
    assert _schedule_for_duration([fourteen, fifteen], 14) is fourteen


def test_normalizer_keeps_a_form_period_that_is_already_14_calendar_days() -> None:
    # 表單已是 1/4 14:00～1/17 23:59:59、duration_days 14：長度沒變，
    # 不可依 duration 重新規劃把結束日往後多算一天
    start = datetime(2027, 1, 4, 14, tzinfo=UTC)
    end = datetime(2027, 1, 17, 23, 59, 59, tzinfo=UTC)
    result = normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "mode": "scheduled"}},
        RecommendationRequest(
            goal="想要一台機器",
            duration_days=14,
            form_context=RecommendationFormContext(
                resource_type="vm",
                mode="scheduled",
                start_at=start,
                end_at=end,
                schedule_options=[_afternoon_option(14), _afternoon_option(15)],
            ),
        ),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [{"template_id": 9001, "label": "Ubuntu 24.04"}],
            "application_templates": [],
            "gpu_options": [],
        },
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert prefill["end_at"] == end.isoformat()
