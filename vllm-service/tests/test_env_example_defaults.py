"""`.env.example` 的預設值與說明回歸測試。

範本會被複製成 `.env.API`／`.env.interface`，models.json 沒寫的欄位會沿用
`.env.API` 的值，所以範本預設不能寫死某個模型的工具解析器（L-875、L-1637），
調優指南也不能把停用 CUDA graph 的 `ENFORCE_EAGER` 列為提高吞吐量的解法
（L-876）。
"""

from __future__ import annotations

import re
from pathlib import Path

from config.settings import Settings

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def _example_text() -> str:
    return EXAMPLE.read_text(encoding="utf-8")


def _section(text: str, heading: str, next_heading: str) -> str:
    """取調優指南中從 heading 到 next_heading 之間的段落文字。"""
    start = text.index(heading)
    end = text.index(next_heading, start + len(heading))
    return text[start:end]


def test_env_example_tool_defaults_do_not_force_a_parser(monkeypatch) -> None:
    """照範本載入時不啟用自動工具選擇，也不帶任何工具解析器。

    環境變數優先於 .env 檔，先清掉，避免本機環境污染結果。
    """
    monkeypatch.delenv("ENABLE_AUTO_TOOL_CHOICE", raising=False)
    monkeypatch.delenv("TOOL_CALL_PARSER", raising=False)

    settings = Settings(_env_file=str(EXAMPLE))

    assert settings.enable_auto_tool_choice is False
    assert settings.tool_call_parser == ""
    args = settings.build_vllm_serve_args()
    assert "--enable-auto-tool-choice" not in args
    assert "--tool-call-parser" not in args


def test_env_example_does_not_hardcode_a_tool_call_parser() -> None:
    """範本文字上：預設關閉自動工具選擇，解析器留空，不能寫死 qwen3_coder。"""
    text = _example_text()

    assert "ENABLE_AUTO_TOOL_CHOICE=false" in text
    assert re.search(r"^TOOL_CALL_PARSER=$", text, re.MULTILINE)
    assert "TOOL_CALL_PARSER=qwen3_coder" not in text
    # Qwen3-14B（非 Coder 版）應引導用 hermes，qwen3_coder 只給 Coder 版。
    assert "hermes" in text
    assert "Qwen3-Coder" in text


def test_env_example_documents_models_json_inheritance() -> None:
    """models.json 說明要寫沿用 .env.API，不能寫 tool_call_parser 預設空。"""
    text = _example_text()

    parser_doc = next(
        line for line in text.splitlines() if "tool_call_parser:" in line
    )
    assert "沿用 .env.API" in parser_doc
    assert "預設空" not in parser_doc
    assert "沒寫的欄位會沿用 .env.API" in text


def test_env_example_documents_cluster_gpu_util_hard_limit() -> None:
    """多模型 cluster 的總和上限要寫在 gpu_memory_utilization 說明附近。

    上限預設 0.95、總和等於上限可以通過；單一模型省略該欄位時採預設
    0.95，總和正好等於預設上限，因此文件不可暗示等於上限會被擋下。
    """
    text = _example_text()

    assert re.search(r"^CLUSTER_GPU_UTIL_HARD_LIMIT=0\.95$", text, re.MULTILINE)
    gpu_doc = next(
        line for line in text.splitlines() if "gpu_memory_utilization:" in line
    )
    assert "CLUSTER_GPU_UTIL_HARD_LIMIT" in gpu_doc
    assert "總和等於上限可以通過" in gpu_doc
    assert "總和不得超過此上限" in text
    assert "單模型模式不檢查此總和" in text


def test_env_example_defaults_to_disabling_request_logs(monkeypatch) -> None:
    """範本預設停用請求日誌，避免高併發時日誌量暴增。

    ``DISABLE_LOG_REQUESTS=false`` 現在會真的送出 ``--enable-log-requests``
    （vLLM 0.22.1 預設不記請求日誌），範本預設因此改為 ``true``，
    說明也要寫清楚這個對應。
    """
    monkeypatch.delenv("DISABLE_LOG_REQUESTS", raising=False)
    text = _example_text()

    assert re.search(r"^DISABLE_LOG_REQUESTS=true$", text, re.MULTILINE)
    assert "--enable-log-requests" in text
    assert "vLLM 0.22.1" in text

    settings = Settings(_env_file=str(EXAMPLE))
    assert settings.disable_log_requests is True
    args = settings.build_vllm_serve_args()
    assert "--no-enable-log-requests" in args
    assert "--enable-log-requests" not in args


def test_env_example_documents_hf_token() -> None:
    """HF_TOKEN 說明要寫受限模型用，且 .env.interface／.env.API 皆可寫。"""
    text = _example_text()

    assert re.search(r"^HF_TOKEN=$", text, re.MULTILINE)
    assert "受限" in text
    assert ".env.interface" in text
    assert ".env.API" in text
    assert "huggingface-cli login" in text


def test_env_example_tuning_guide_puts_enforce_eager_under_oom() -> None:
    """ENFORCE_EAGER 停用 CUDA graph：列在 OOM 並註明降低吞吐量，不列吞吐量低。"""
    text = _example_text()

    oom = _section(text, "顯存不足 (OOM)", "延遲過高")
    assert "ENFORCE_EAGER=true" in oom
    assert "降低吞吐量" in oom

    throughput = _section(text, "吞吐量低", "視覺模型輸入過多")
    assert "ENFORCE_EAGER" not in throughput
