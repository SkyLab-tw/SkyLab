"""需要 GPU 時，規劃挑的 VM 來源要是申請表單上真的能選 GPU 的那種。

申請表單只在來源需要 GPU 時才顯示 GPU 欄位（名稱結尾 -GPU，或範本標記需要 GPU）；
挑到一般的來源，規劃出來的 GPU 填進表單時會被擋下。
"""

from __future__ import annotations

from typing import Any

from app.ai.template_recommendation import recommendation_service as svc
from app.ai.template_recommendation.schemas import (
    RecommendationFormContext,
    RecommendationRequest,
)

_GPU = {
    "mapping_id": "gpu-a",
    "description": "NVIDIA L4",
    "model": "L4",
    "available_count": 1,
}


def _resources(**overrides: Any) -> dict[str, Any]:
    resources: dict[str, Any] = {
        "lxc_os_images": [
            {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
        ],
        "vm_operating_systems": [
            {"template_id": 9001, "label": "Windows 11"},
            {"template_id": 9002, "label": "Ubuntu 24.04 Desktop"},
            {"template_id": 9003, "label": "Ubuntu-24.04-GPU"},
            {"template_id": 9004, "label": "Windows-11-gpu"},
        ],
        "application_templates": [],
        "gpu_options": [_GPU],
    }
    resources.update(overrides)
    return resources


def _plan(
    request: RecommendationRequest, ai: dict[str, Any] | None = None, **overrides: Any
) -> dict[str, Any]:
    result = svc.normalize_ai_result(
        ai or {}, request, [], resource_options=_resources(**overrides)
    )
    return result["final_plan"]["form_prefill"]


def test_gpu_request_picks_a_gpu_marked_source() -> None:
    prefill = _plan(RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True))
    assert prefill["resource_type"] == "vm"
    assert prefill["vm_template_id"] == 9003
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_gpu_request_for_windows_picks_the_windows_gpu_source() -> None:
    prefill = _plan(
        RecommendationRequest(
            goal="跑 CUDA 範例", requires_gpu=True, needs_windows=True
        )
    )
    assert prefill["vm_template_id"] == 9004


def test_a_template_flagged_as_requiring_gpu_counts_without_the_name_marker() -> None:
    prefill = _plan(
        RecommendationRequest(goal="訓練影像模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9001, "label": "Windows 11"},
            {"template_id": 9002, "label": "Ubuntu 24.04 Desktop"},
        ],
        application_templates=[
            {
                "template_id": 500,
                "name": "PyTorch 訓練環境",
                "resource_type": "vm",
                "requires_gpu": True,
            }
        ],
    )
    assert prefill["vm_template_id"] == 500


def test_model_choice_of_a_non_gpu_source_is_replaced_when_gpu_is_needed() -> None:
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        {"form_prefill": {"resource_type": "vm", "vm_template_id": 9002}},
    )
    assert prefill["vm_template_id"] == 9003


def test_model_choice_of_a_gpu_source_is_kept() -> None:
    prefill = _plan(
        RecommendationRequest(goal="跑 CUDA 範例", requires_gpu=True),
        {"form_prefill": {"resource_type": "vm", "vm_template_id": 9004}},
    )
    assert prefill["vm_template_id"] == 9004


def test_source_the_user_already_selected_in_the_form_is_not_overridden() -> None:
    request = RecommendationRequest(
        goal="訓練 YOLO 模型",
        requires_gpu=True,
        form_context=RecommendationFormContext(resource_type="vm", vm_template_id=9002),
    )
    assert _plan(request)["vm_template_id"] == 9002


def test_without_any_gpu_capable_source_the_previous_choice_stands() -> None:
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9001, "label": "Windows 11"},
            {"template_id": 9002, "label": "Ubuntu 24.04 Desktop"},
        ],
    )
    assert prefill["vm_template_id"] == 9002
    assert prefill["gpu_mapping_id"] == "gpu-a"


def _result(
    request: RecommendationRequest, ai: dict[str, Any] | None = None, **overrides: Any
) -> dict[str, Any]:
    return svc.normalize_ai_result(
        ai or {}, request, [], resource_options=_resources(**overrides)
    )


# --- 需要 Windows 時，來源也要真的 Windows ----------------------------------


def test_windows_request_replaces_form_selected_linux_source() -> None:
    request = RecommendationRequest(
        goal="我要 Windows 桌面",
        needs_windows=True,
        form_context=RecommendationFormContext(resource_type="vm", vm_template_id=9002),
    )
    assert _plan(request)["vm_template_id"] == 9001


def test_windows_request_replaces_model_selected_linux_source() -> None:
    prefill = _plan(
        RecommendationRequest(goal="我要 Windows 桌面", needs_windows=True),
        {"form_prefill": {"resource_type": "vm", "vm_template_id": 9002}},
    )
    assert prefill["vm_template_id"] == 9001


def test_windows_request_without_windows_source_says_so() -> None:
    result = _result(
        RecommendationRequest(goal="我要 Windows 桌面", needs_windows=True),
        vm_operating_systems=[{"template_id": 9002, "label": "Ubuntu 24.04 Desktop"}],
    )
    assert result["final_plan"]["form_prefill"]["vm_template_id"] == 9002
    assert svc.t("recommendation.summary.windowsUnavailable") in result["summary"]


def test_windows_application_template_with_is_windows_is_kept_over_win11_base() -> None:
    # 名稱不含 windows 的 Windows 應用範本靠 is_windows 分辨：模型選了它
    # 就保留，不要改選空白的 Win11 base，也不要說沒有 Windows
    result = _result(
        RecommendationRequest(goal="我要 Windows 桌面", needs_windows=True),
        {"form_prefill": {"resource_type": "vm", "vm_template_id": 500}},
        application_templates=[
            {
                "template_id": 500,
                "name": "Excel VBA 教室",
                "resource_type": "vm",
                "is_windows": True,
                "requires_gpu": False,
            }
        ],
    )
    assert result["final_plan"]["form_prefill"]["vm_template_id"] == 500
    assert svc.t("recommendation.summary.windowsUnavailable") not in result["summary"]


def test_windows_request_with_gpu_prefers_windows_over_gpu_linux_source() -> None:
    # GPU 條件把 pool 縮小成只有 Ubuntu-GPU 時，要 Windows 仍要回到
    # 全部候選挑 Windows，不要退回 pool[0] 選 Linux
    result = _result(
        RecommendationRequest(
            goal="跑 CUDA 範例", requires_gpu=True, needs_windows=True
        ),
        vm_operating_systems=[
            {"template_id": 9001, "label": "Windows 11"},
            {"template_id": 9003, "label": "Ubuntu-24.04-GPU"},
        ],
    )
    assert result["final_plan"]["form_prefill"]["vm_template_id"] == 9001
    assert svc.t("recommendation.summary.windowsUnavailable") not in result["summary"]


def test_windows_request_with_gpu_declined_prefers_windows_gpu_source() -> None:
    # 使用者說不需要 GPU 時 pool 只剩非 GPU 版 Ubuntu：要 Windows 時
    # 仍要回到全部候選挑 Windows 版，不要留下 Ubuntu
    prefill = _plan(
        RecommendationRequest(
            goal="我要 Windows 桌面", needs_windows=True, gpu_declined=True
        ),
        vm_operating_systems=[
            {"template_id": 9002, "label": "Ubuntu 24.04 Desktop"},
            {"template_id": 9004, "label": "Windows-11-GPU"},
        ],
    )
    assert prefill["vm_template_id"] == 9004


# --- 使用者改口說不需要 GPU ---------------------------------------------------


def test_gpu_declined_clears_form_gpu_and_gpu_source() -> None:
    request = RecommendationRequest(
        goal="改成不用 GPU",
        form_context=RecommendationFormContext(
            resource_type="vm",
            vm_template_id=9003,
            selected_gpu_mapping_id="gpu-a",
        ),
    )
    prefill = _plan(request)
    assert prefill["vm_template_id"] == 9002
    assert prefill["gpu_mapping_id"] == ""


def test_gpu_declined_does_not_swap_to_another_card_when_form_card_is_full() -> None:
    request = RecommendationRequest(
        goal="改成不用 GPU",
        form_context=RecommendationFormContext(
            resource_type="vm",
            vm_template_id=9002,
            selected_gpu_mapping_id="gpu-a",
        ),
    )
    prefill = _plan(
        request,
        gpu_options=[
            {**_GPU, "available_count": 0},
            {
                "mapping_id": "gpu-b",
                "description": "NVIDIA A100",
                "available_count": 1,
            },
        ],
    )
    assert prefill["gpu_mapping_id"] == ""


def test_formal_gpu_declined_clears_form_gpu_without_chat_negation() -> None:
    # intake 的結構化答案說不需要 GPU，對話文字沒提否定時也要清掉表單殘留的卡
    request = RecommendationRequest(
        goal="架設網站",
        gpu_declined=True,
        form_context=RecommendationFormContext(
            resource_type="vm",
            vm_template_id=9003,
            selected_gpu_mapping_id="gpu-a",
        ),
    )
    prefill = _plan(request)
    assert prefill["vm_template_id"] == 9002
    assert prefill["gpu_mapping_id"] == ""


def test_form_gpu_is_kept_when_gpu_is_not_mentioned() -> None:
    request = RecommendationRequest(
        goal="架設網站",
        form_context=RecommendationFormContext(
            resource_type="vm",
            vm_template_id=9002,
            selected_gpu_mapping_id="gpu-a",
        ),
    )
    assert _plan(request)["gpu_mapping_id"] == "gpu-a"


# --- GPU 只能掛在來源同一個連線 ----------------------------------------------


def test_gpu_picked_only_from_selected_sources_node() -> None:
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9001, "label": "Ubuntu 24.04", "node": "pve-a"},
            {"template_id": 9002, "label": "Ubuntu-24.04-GPU", "node": "pve-a"},
        ],
        gpu_options=[
            {**_GPU, "node": "pve-a", "available_count": 1},
            {
                "mapping_id": "gpu-b",
                "description": "NVIDIA A100",
                "node": "pve-b",
                "available_count": 5,
            },
        ],
    )
    assert prefill["vm_template_id"] == 9002
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_model_gpu_on_another_node_is_replaced_by_same_node_card() -> None:
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        {
            "form_prefill": {
                "resource_type": "vm",
                "vm_template_id": 9002,
                "gpu_mapping_id": "gpu-b",
            }
        },
        vm_operating_systems=[
            {"template_id": 9001, "label": "Ubuntu 24.04", "node": "pve-a"},
            {"template_id": 9002, "label": "Ubuntu-24.04-GPU", "node": "pve-a"},
        ],
        gpu_options=[
            {**_GPU, "node": "pve-a", "available_count": 1},
            {
                "mapping_id": "gpu-b",
                "description": "NVIDIA A100",
                "node": "pve-b",
                "available_count": 1,
            },
        ],
    )
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_application_template_node_filters_gpu_to_same_node() -> None:
    # 應用範本帶節點時，GPU 只從同節點的卡裡挑，不能配到別條連線的卡
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9002, "label": "Ubuntu 24.04 Desktop", "node": "pve-a"}
        ],
        application_templates=[
            {
                "template_id": 500,
                "name": "PyTorch 訓練環境",
                "resource_type": "vm",
                "requires_gpu": True,
                "node": "pve-a",
            }
        ],
        gpu_options=[
            {**_GPU, "node": "pve-a", "available_count": 1},
            {
                "mapping_id": "gpu-b",
                "description": "NVIDIA A100",
                "node": "pve-b",
                "available_count": 5,
            },
        ],
    )
    assert prefill["vm_template_id"] == 500
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_gpu_picked_from_same_connection_on_another_node() -> None:
    # 來源在 pve-a1、卡在 pve-a2 但同一連線：要選到那張卡，
    # 不要因為節點不同就濾掉並說沒有可用的 GPU
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9002, "label": "Ubuntu-24.04-GPU", "node": "pve-a1"}
        ],
        gpu_options=[{**_GPU, "node": "pve-a2", "available_count": 1}],
        node_connections={"pve-a1": 1, "pve-a2": 1},
    )
    assert prefill["vm_template_id"] == 9002
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_gpu_on_another_connection_is_not_picked() -> None:
    result = _result(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9002, "label": "Ubuntu-24.04-GPU", "node": "pve-a1"}
        ],
        gpu_options=[
            {
                "mapping_id": "gpu-b",
                "description": "NVIDIA A100",
                "node": "pve-b",
                "available_count": 5,
            }
        ],
        node_connections={"pve-a1": 1, "pve-b": 2},
    )
    assert result["final_plan"]["form_prefill"]["gpu_mapping_id"] == ""
    assert svc.t("recommendation.summary.gpuUnavailable") in result["summary"]


def test_gpu_not_filtered_when_connection_is_unknown() -> None:
    # 卡的節點查不到連線（不在對應裡）時不過濾，照舊選得到
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9002, "label": "Ubuntu-24.04-GPU", "node": "pve-a1"}
        ],
        gpu_options=[{**_GPU, "node": "pve-a2", "available_count": 1}],
        node_connections={"pve-a1": 1},
    )
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_default_source_counts_same_connection_gpu_on_another_node() -> None:
    # 挑預設來源時，來源自己的節點沒有卡、但同連線另一個節點有卡，
    # 那個來源要算可用：別的連線的 GPU 版來源不能搶走
    prefill = _plan(
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        vm_operating_systems=[
            {"template_id": 9001, "label": "Ubuntu-24.04-GPU", "node": "pve-b"},
            {"template_id": 9002, "label": "Ubuntu-22.04-GPU", "node": "pve-a1"},
        ],
        gpu_options=[{**_GPU, "node": "pve-a2", "available_count": 1}],
        node_connections={"pve-b": 2, "pve-a1": 1, "pve-a2": 1},
    )
    assert prefill["vm_template_id"] == 9002
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_gpu_lookup_failed_not_shown_for_non_gpu_lxc() -> None:
    result = _result(
        RecommendationRequest(goal="架設網站"),
        {"form_prefill": {"resource_type": "lxc"}},
        gpu_options=[],
        gpu_lookup_failed=True,
    )
    assert result["final_plan"]["form_prefill"]["resource_type"] == "lxc"
    assert svc.t("recommendation.summary.gpuLookupFailed") not in result["summary"]
    assert svc.t("recommendation.summary.gpuUnavailable") not in result["summary"]


# --- 來源本身需要 GPU 時，就算需求旗標沒說也要配 GPU ------------------------


def _ollama_resources(gpu_options: list[dict[str, Any]]) -> dict[str, Any]:
    return _resources(
        vm_operating_systems=[{"template_id": 9002, "label": "Ubuntu 24.04 Desktop"}],
        application_templates=[
            {
                "template_id": 500,
                "name": "Ollama",
                "resource_type": "vm",
                "requires_gpu": True,
            }
        ],
        gpu_options=gpu_options,
    )


def test_template_flagged_as_requiring_gpu_gets_a_gpu_without_gpu_flag() -> None:
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "vm_template_id": 500}},
        RecommendationRequest(goal="用 Ollama 做聊天機器人"),
        [],
        resource_options=_ollama_resources([_GPU]),
    )
    assert result["final_plan"]["form_prefill"]["gpu_mapping_id"] == "gpu-a"
    assert result["final_plan"]["gpu_recommendation"]["should_use_gpu"] is True


def test_template_flagged_as_requiring_gpu_says_so_when_no_card_is_free() -> None:
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "vm_template_id": 500}},
        RecommendationRequest(goal="用 Ollama 做聊天機器人"),
        [],
        resource_options=_ollama_resources([{**_GPU, "available_count": 0}]),
    )
    assert result["final_plan"]["form_prefill"]["gpu_mapping_id"] == ""
    assert svc.t("recommendation.summary.gpuUnavailable") in result["summary"]


def test_gpu_source_is_not_preferred_when_no_gpu_is_needed_or_none_is_free() -> None:
    assert (
        _plan(RecommendationRequest(goal="遠端桌面寫報告", needs_desktop=True))[
            "vm_template_id"
        ]
        == 9002
    )
    no_free_card = _plan(
        RecommendationRequest(
            goal="訓練 YOLO 模型", requires_gpu=True, needs_desktop=True
        ),
        gpu_options=[{**_GPU, "available_count": 0}],
    )
    assert no_free_card["vm_template_id"] == 9002
    assert no_free_card["gpu_mapping_id"] == ""
