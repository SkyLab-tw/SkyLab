"""
設定層 - 使用 pydantic-settings 實現 .env > config 預設值 的優先級
所有參數集中管理，支持環境變數覆蓋
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.supervisor import (
    DEFAULT_BACKOFF_SECONDS,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RESET_AFTER_SECONDS,
)

# 專案根目錄
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"
SERVICE_ENV_FILE_VAR = "VLLM_SERVICE_ENV_FILE"


def resolve_env_file(env_file: str | Path | None = None) -> Path:
    """解析目前服務使用的 env 檔案路徑。"""
    configured = env_file or os.getenv(SERVICE_ENV_FILE_VAR) or DEFAULT_ENV_FILE
    path = Path(configured)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


# 範例／預設金鑰：只綁本機時不擋（開發用），對外監聽時必須換成真正的金鑰。
_PLACEHOLDER_API_KEYS = frozenset({"change-me", "vllm-secret-key-change-me"})


def _is_loopback_host(host: str) -> bool:
    """判斷監聽位址是否只綁本機（loopback）。

    0.0.0.0／:: 等萬用位址與任何非 loopback 的 IP 或主機名都視為對外監聽。
    """
    value = (host or "").strip()
    if value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value.strip("[]")).is_loopback
    except ValueError:
        return False


_WEIGHT_FILE_SUFFIXES = (".safetensors", ".bin", ".gguf", ".pt", ".pth")


def _has_incomplete_download(cache_root: Path) -> bool:
    """HF cache 底下有未完成的下載殘檔（``*.incomplete``）時回傳 True。

    huggingface_hub 下載中的檔案先以 ``.incomplete`` 留在 blobs，
    下載完才移到 snapshots 建立連結；只要還存在，就代表快取未完成。
    """
    try:
        return any(cache_root.rglob("*.incomplete"))
    except OSError:
        return True


# 分片檔名：<前綴>-NNNNN-of-MMMMM.<副檔名>，例如 model-00001-of-00002.safetensors
_SHARD_FILE_RE = re.compile(r"^(.+)-(\d+)-of-(\d+)\.(.+)$")


def _index_files_complete(model_dir: Path, pattern: str) -> bool | None:
    """檢查一種格式的索引檔：沒有此格式的索引時回傳 None。

    有索引時，全部索引都要能解析、``weight_map`` 是非空 dict 且每個
    值都是字串、列出的每個分片都存在，才回傳 True；任一索引不符
    都回傳 False。
    """
    try:
        index_files = sorted(model_dir.glob(pattern))
    except OSError:
        return False
    if not index_files:
        return None
    for index_path in index_files:
        try:
            data = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        weight_map = data.get("weight_map") if isinstance(data, dict) else None
        if not isinstance(weight_map, dict) or not weight_map:
            return False
        # 多個張量可以共用同一個分片，所以去重後的分片數本來就
        # 可能少於張量數；只檢查每個值是否都是字串，再核對去重後的
        # 分片是否都存在。
        if any(not isinstance(shard, str) for shard in weight_map.values()):
            return False
        if any(
            not (model_dir / shard).is_file() for shard in set(weight_map.values())
        ):
            return False
    return True


def _collect_shard_groups(
    model_dir: Path,
) -> tuple[dict[str, dict[tuple[str, int], set[int]]], set[str]]:
    """依副檔名收集編號分片：副檔名 → ((前綴, 總數) → 已有編號集合)。

    分片編號或總數不合法（例如 ``-00000-of-00000``）時，該副檔名
    記進第二個回傳值，視為該格式不完整；其他格式仍可獨立判斷。
    """
    groups: dict[str, dict[tuple[str, int], set[int]]] = {}
    invalid_suffixes: set[str] = set()
    try:
        entries = list(model_dir.iterdir())
    except OSError:
        return {}, set()
    for entry in entries:
        if not entry.is_file():
            continue
        match = _SHARD_FILE_RE.match(entry.name)
        if match is None:
            continue
        prefix, index_text, total_text, suffix = match.groups()
        ext = f".{suffix}"
        if ext not in _WEIGHT_FILE_SUFFIXES:
            continue
        total = int(total_text)
        shard_index = int(index_text)
        if total <= 0 or not 1 <= shard_index <= total:
            invalid_suffixes.add(ext)
            continue
        groups.setdefault(ext, {}).setdefault((prefix, total), set()).add(shard_index)
    return groups, invalid_suffixes


def _shard_suffix_is_complete(
    groups: dict[str, dict[tuple[str, int], set[int]]],
    invalid_suffixes: set[str],
    suffix: str,
) -> bool:
    """該副檔名的所有編號分片群組是否都齊全（1..總數）。"""
    if suffix in invalid_suffixes:
        return False
    suffix_groups = groups.get(suffix)
    if not suffix_groups:
        return False
    return all(
        indices == set(range(1, total + 1))
        for (_prefix, total), indices in suffix_groups.items()
    )


def _has_single_weight_file(model_dir: Path, suffix: str) -> bool:
    try:
        return next(model_dir.glob(f"*{suffix}"), None) is not None
    except OSError:
        return False


# 有索引的權重格式：副檔名 → 索引檔 glob。
_INDEX_PATTERNS = {
    ".safetensors": "*.safetensors.index.json",
    ".bin": "*.bin.index.json",
}


def _model_dir_is_complete(
    model_dir: Path, cache_root: Path, hf_hub_offline: int = 0
) -> bool:
    """判斷 HF 快取裡的一個模型目錄是否下載完整。

    不同權重格式分開判斷，只要其中一種格式齊全就算完整，不要求
    全部格式都齊全：safetensors 優先（索引、編號分片、單一檔案
    依序核對），齊全就採用且不看 ``*.bin.index.json``；只有
    safetensors 不齊全時，才用 ``*.bin.index.json`` 核對 .bin
    分片，safetensors 有索引但缺分片時也比照此例（除非 bin
    的索引與分片齊全）。沒有索引時依副檔名分組核對編號分片，
    safetensors 分片齊全時不因 .bin 分片不齊而否決。
    索引或分片編號已證明權重齊全、且有 ``config.json`` 時，就算
    blobs 裡有舊的 ``*.incomplete`` 殘檔（程序被強制結束後殘檔不會
    被清掉，續傳也不會清）也視為完整。無法由索引或分片編號判斷
    （例如單一 ``model.safetensors``）時，才把殘檔當作不完整的
    線索；離線模式（``hf_hub_offline`` 為 1）下則採用有權重的
    本機 snapshot，不要讓舊殘檔擋下離線啟動。
    同一種格式有索引時只以索引為準（單一檔案或分片編號不救援
    損壞或缺分片的索引），有編號分片時只以分片編號為準。
    索引損壞或缺少分片、或完全沒有權重檔，都視為不完整。
    不完整時呼叫端應回傳原始模型 ID，讓 huggingface_hub 續傳，
    而不是把半套 snapshot 交給 vLLM 載入。
    """
    if not model_dir.is_dir():
        return False

    def _proven_by_index_or_shards() -> bool:
        # 索引或分片編號已證明權重齊全；殘檔只是舊下載留下的，
        # 不否決。沒有 config.json 時殘檔仍是未完成的線索，
        # 保守視為不完整。
        has_incomplete = _has_incomplete_download(cache_root)
        has_config = (model_dir / "config.json").is_file()
        return not (has_incomplete and not has_config)

    shard_groups, invalid_suffixes = _collect_shard_groups(model_dir)
    for suffix in _WEIGHT_FILE_SUFFIXES:
        pattern = _INDEX_PATTERNS.get(suffix)
        if pattern is not None:
            index_complete = _index_files_complete(model_dir, pattern)
            if index_complete is not None:
                if index_complete and _proven_by_index_or_shards():
                    return True
                continue
        if shard_groups.get(suffix):
            if _shard_suffix_is_complete(
                shard_groups, invalid_suffixes, suffix
            ) and _proven_by_index_or_shards():
                return True
            continue
        if suffix in invalid_suffixes:
            continue
        if _has_single_weight_file(model_dir, suffix) and not (
            _has_incomplete_download(cache_root) and hf_hub_offline != 1
        ):
            return True
    return False


class Settings(BaseSettings):
    """應用程式設定 - .env 變數自動覆蓋預設值"""

    model_config = SettingsConfigDict(
        env_file=str(DEFAULT_ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # 驗證錯誤不可把整份輸入（含 API_KEY、HF_TOKEN）印進日誌；
        # 涵蓋各欄位驗證與 model_validator 的錯誤。
        hide_input_in_errors=True,
    )

    # ---- 模型設定 ----
    model_name: str = Field(
        default="nvidia/Qwen3-235B-A22B-NVFP4",
        description="HuggingFace 模型名稱或路徑",
    )
    served_model_name: str = Field(
        default="",
        description="vLLM OpenAI API 對外回報的模型名稱（對應 --served-model-name）",
    )
    hf_cache_dir: str = Field(
        default="/raid/hf-cache/hub",
        description="HuggingFace 快取目錄 (共用)",
    )
    trust_remote_code: bool = Field(
        default=True,
        description="是否信任遠端模型程式碼",
    )

    # ---- 伺服器設定 ----
    # 預設只監聽本機：vLLM 由同機的 LiteLLM 代理對外，避免以弱預設金鑰直接暴露
    api_host: str = Field(default="127.0.0.1", description="API 監聽地址")
    api_port: int = Field(default=8000, description="API 監聽埠", ge=1, le=65535)
    api_key: str = Field(
        default="vllm-secret-key-change-me",
        description="API 認證金鑰",
    )

    # ---- vLLM 引擎參數 ----
    dtype: str = Field(default="auto", description="模型資料類型")
    max_model_len: int = Field(default=4096, description="最大模型上下文長度", ge=128)
    gpu_memory_utilization: float = Field(
        default=0.95,
        description="GPU 記憶體使用率",
        ge=0.1,
        le=1.0,
    )
    max_num_seqs: int = Field(default=64, description="最大併發序列數", ge=1)
    max_num_batched_tokens: int = Field(default=8192, description="單批次最大 token 數", ge=128)
    tensor_parallel_size: int = Field(default=1, description="張量並行大小", ge=1)
    enforce_eager: bool = Field(default=False, description="強制使用 eager 模式")
    enable_prefix_caching: bool = Field(default=True, description="啟用前綴快取")
    disable_log_requests: bool = Field(default=False, description="停用請求日誌")
    disable_custom_all_reduce: bool = Field(default=False, description="停用自定義 all-reduce (提高穩定性)")
    quantization: str = Field(default="", description="量化方法 (awq, gptq, fp8 等)")
    kv_cache_dtype: str = Field(default="", description="KV Cache 資料型別 (fp8, auto 等)")
    mamba_ssm_cache_dtype: str = Field(
        default="",
        description="Mamba SSM cache 資料型別（Nemotron 建議 float32）",
    )
    speculative_config: str = Field(
        default="",
        description="Speculative decoding 設定 (JSON 字串)，對應 --speculative-config",
    )
    vllm_nvfp4_gemm_backend: str = Field(
        default="",
        description="NVFP4 GEMM backend (如 marlin)；空值表示交由 vLLM 自動選擇",
    )
    enable_auto_tool_choice: bool = Field(default=False, description="啟用自動工具呼叫 (Function Calling / Tool Use)")
    tool_call_parser: str = Field(default="", description="工具呼叫解析器 (openai, mistral, hermes, llama3_json 等)")
    reasoning_parser: str = Field(
        default="",
        description="Reasoning 輸出解析器 (qwen3, deepseek_r1 等)",
        validation_alias=AliasChoices("REASONING_PARSER", "reasoning-parser", "reasoning_parser"),
    )
    reasoning_config: str = Field(
        default="",
        description="Reasoning 邊界設定 JSON（對應 --reasoning-config）",
    )
    chat_template: str = Field(
        default="",
        description="Chat template 路徑 (Jinja2 格式)；啟用 tool-call-parser 或 reasoning-parser 時通常必填",
    )
    generation_config: str = Field(
        default="",
        description="生成設定來源（如 vllm，對應 --generation-config）",
    )
    enable_request_id_headers: bool = Field(
        default=False,
        description="啟用 X-Request-Id 標頭支援（對應 --enable-request-id-headers）",
    )
    scheduling_policy: str = Field(
        default="",
        description='排程策略（fcfs 或 priority；對應 --scheduling-policy）',
    )
    enable_chunked_prefill: bool = Field(
        default=False,
        description="顯式啟用 chunked prefill（對應 --enable-chunked-prefill）",
    )
    long_prefill_token_threshold: int | None = Field(
        default=None,
        description="超過此 token 數的 prompt 視為長 prompt",
        ge=0,
    )
    limit_mm_per_prompt: str = Field(
        default="",
        description='每個 prompt 允許的多模態輸入上限，JSON 格式，例如 \'{"image": 5, "video": 1, "audio": 0}\'',
    )
    moe_backend: str = Field(
        default="",
        description="MoE expert 層的計算後端 (marlin 等)；空值表示 vLLM 自動選擇",
    )

    # ---- 併發與效能 ----
    request_timeout: int = Field(default=300, description="請求逾時秒數", ge=10)

    # ---- 崩潰自動重啟（launcher 監看 vLLM 子程序，見 core/supervisor.py）----
    engine_restart_max_attempts: int = Field(
        default=DEFAULT_MAX_ATTEMPTS,
        description="vLLM 程序崩潰後自動重啟的次數上限；0＝不重啟",
        ge=0,
    )
    engine_restart_backoff_seconds: float = Field(
        default=DEFAULT_BACKOFF_SECONDS,
        description="第一次重啟前等待的秒數，之後每次加倍（上限 300 秒）",
        ge=0,
    )
    engine_restart_reset_seconds: float = Field(
        default=DEFAULT_RESET_AFTER_SECONDS,
        description="連續運行超過這麼多秒才崩潰時，重啟次數重新計算",
        ge=0,
    )

    # ---- Benchmark 設定 ----
    bench_total_requests: int = Field(default=60, description="Benchmark 總請求數", ge=1)
    bench_concurrency: int = Field(default=64, description="Benchmark 併發數", ge=1)
    bench_max_tokens: int = Field(default=2048, description="Benchmark 每次最大 token 數", ge=1)
    bench_prompt: str = Field(
        default="請用繁體中文簡要介紹什麼是人工智慧？",
        description="Benchmark 使用的 prompt",
    )

    # ---- 多模態 ----
    allowed_local_media_path: str = Field(
        default="",
        description=(
            "允許 vLLM 以 file:// 讀取本機媒體檔的目錄（對應 --allowed-local-media-path）。"
            "預設留空＝不開放；只能指定專用媒體目錄，不可設為根目錄 '/'"
        ),
    )

    # ---- HuggingFace 設定 ----
    hf_token: str = Field(
        default="",
        description="HuggingFace 登入 token（對應 HF_TOKEN；inject_env_vars 時匯出給 vLLM 子程序）",
    )
    hf_hub_offline: int = Field(default=0, description="HuggingFace 離線模式")
    vllm_usage_stats_enabled: bool = Field(
        default=False,
        description="是否啟用 vLLM 匿名使用統計（舊版相容欄位；會映射為 VLLM_NO_USAGE_STATS）",
    )
    vllm_no_usage_stats: bool | None = Field(
        default=None,
        description="vLLM 官方使用統計停用旗標（1 表示停用匿名使用統計）",
        validation_alias=AliasChoices("VLLM_NO_USAGE_STATS", "DO_NOT_TRACK"),
    )
    tokenizers_parallelism: bool = Field(default=False, description="Tokenizer 平行化")

    # ---- Triton/CUDA 設定 ----
    triton_ptxas_path: str = Field(default="/usr/local/cuda/bin/ptxas", description="Triton 使用的 ptxas 路徑")
    cuda_home: str = Field(default="/usr/local/cuda", description="CUDA 安裝目錄")
    triton_cache_dir: str = Field(default="/tmp/triton_cache", description="Triton kernel cache 目錄")
    tiktoken_encodings_base: str = Field(
        default="",
        description="gpt-oss 專用 tiktoken encodings 目錄（對應 TIKTOKEN_ENCODINGS_BASE）",
    )

    # 快取已解析的模型路徑
    _cached_model_path: str | None = None

    @field_validator(
        "quantization",
        "kv_cache_dtype",
        "speculative_config",
        "vllm_nvfp4_gemm_backend",
        "hf_token",
        "tool_call_parser",
        "reasoning_parser",
        "reasoning_config",
        "chat_template",
        "generation_config",
        "scheduling_policy",
        "limit_mm_per_prompt",
        "moe_backend",
        mode="before",
    )
    @classmethod
    def strip_optional_str(cls, v: str) -> str:
        """去除選用字串 CLI 參數的前後空白；未設定（None／空值）一律視為空字串＝不帶該參數。"""
        return v.strip() if v else ""

    @field_validator("long_prefill_token_threshold", mode="before")
    @classmethod
    def blank_threshold_is_unset(cls, v: object) -> object:
        """.env.example 預設寫 ``LONG_PREFILL_TOKEN_THRESHOLD=``；空值代表不帶該參數，
        不能當成整數解析失敗而讓整份設定載入不了。"""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("max_model_len")
    @classmethod
    def warn_large_max_model_len(cls, v: int) -> int:
        """上下文長度過大時提醒可能 OOM（下限 128 由 Field(ge=128) 檢查）。"""
        if v > 128000:
            import warnings
            warnings.warn(f"max_model_len={v} 過大，可能導致 OOM")
        return v

    @field_validator("allowed_local_media_path", mode="before")
    @classmethod
    def validate_allowed_local_media_path(cls, v: str | None) -> str:
        """拒絕把整個檔案系統開放給 file:// 媒體 URL。

        vLLM 開了 --allowed-local-media-path 後，任何能打到 API 的呼叫者
        （含經 LiteLLM 轉發的校園使用者）都能以 file:// 讀取該目錄下的檔案。
        """
        value = (v or "").strip()
        if value and not value.strip("/\\"):
            raise ValueError(
                "ALLOWED_LOCAL_MEDIA_PATH 不可設為根目錄 '/'：這會讓 API 呼叫者以 file:// "
                "讀取主機任意檔案；請留空，或改指定專用的媒體目錄"
            )
        return value

    @field_validator("scheduling_policy")
    @classmethod
    def validate_scheduling_policy(cls, v: str) -> str:
        if not v:
            return ""
        if v not in {"fcfs", "priority"}:
            raise ValueError("scheduling_policy 只能是 'fcfs' 或 'priority'")
        return v

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, v: str) -> str:
        """API_KEY 不可留空。

        空金鑰會讓就緒檢查送出結尾空白的 ``Bearer `` 標頭（h11 直接拒絕），
        引擎永遠等不到就緒；--no-wait 時則等於沒有認證。
        """
        value = (v or "").strip()
        if not value:
            raise ValueError(
                "API_KEY 不可為空：請設定非空的 Bearer 金鑰，"
                "留空會讓引擎等不到就緒或沒有認證"
            )
        return value

    @model_validator(mode="after")
    def validate_api_key_not_placeholder_on_public_host(self) -> Settings:
        """監聽非 loopback 時，拒絕範例金鑰。

        對外監聽的引擎唯一認證就是 API_KEY，範例值是公開的，
        用它啟動等於把引擎敞開給任何能連上的人。
        """
        if not _is_loopback_host(self.api_host) and self.api_key in _PLACEHOLDER_API_KEYS:
            raise ValueError(
                f"API_HOST={self.api_host} 不是 loopback 位址，但 API_KEY 仍是範例值"
                "（change-me／vllm-secret-key-change-me）：請先換成真正的金鑰再對外監聽"
            )
        return self

    @model_validator(mode="after")
    def validate_auto_tool_choice_requires_parser(self) -> Settings:
        """啟用自動工具選擇時必須有工具呼叫解析器。

        在載入設定時就檢查（load_model_instances 建立每個實例的 Settings
        時即失敗），而不是等 build_vllm_serve_args 在啟動該模型時才發現，
        否則 cluster 串行啟動會先載入前面所有模型再回滾全部。
        """
        if self.enable_auto_tool_choice and not self.tool_call_parser.strip():
            raise ValueError(
                "設定衝突: ENABLE_AUTO_TOOL_CHOICE=True 時必須設定 TOOL_CALL_PARSER"
            )
        return self

    @property
    def resolved_model_path(self) -> str:
        """解析模型實際路徑 - 優先使用快取中的本地目錄（帶快取）"""
        # 使用快取避免重複查找
        if self._cached_model_path is not None:
            return self._cached_model_path
        
        # 如果 model_name 是本機路徑（相對或絕對）且存在，直接使用
        model_path = Path(self.model_name)
        if model_path.exists():
            self._cached_model_path = str(model_path.resolve())
            return self._cached_model_path
        
        # 否則嘗試從 HF cache 中查找
        cache_dir = Path(self.hf_cache_dir)
        if not cache_dir.exists():
            # 快取目錄不存在，返回模型名稱
            self._cached_model_path = self.model_name
            return self._cached_model_path
        
        model_dir_name = f"models--{self.model_name.replace('/', '--')}"
        model_cache_path = cache_dir / model_dir_name

        # 檢查快取目錄是否存在且包含完整下載的模型文件。
        # 下載到一半的 snapshot 目錄也會存在（每個檔案完成就先建立連結），
        # 必須先驗證完整性；不完整時回傳原始模型名稱，讓 vLLM／
        # huggingface_hub 續傳，而不是把半套 snapshot 交給引擎載入。
        if model_cache_path.exists():
            snapshots_dir = model_cache_path / "snapshots"
            if snapshots_dir.is_dir():
                try:
                    candidates = sorted(
                        (
                            snapshot
                            for snapshot in snapshots_dir.iterdir()
                            if snapshot.is_dir()
                        ),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                except OSError:
                    candidates = []
                for candidate in candidates:
                    if _model_dir_is_complete(
                        candidate, model_cache_path, self.hf_hub_offline
                    ):
                        self._cached_model_path = str(candidate)
                        return self._cached_model_path
                # 只有不完整的 snapshot：不快取結果，下次存取重新檢查，
                # 下載完成後就能改用本機路徑。
                return self.model_name

            # 沒有 snapshots 結構：只有快取路徑本身就是完整模型目錄才用。
            if _model_dir_is_complete(
                model_cache_path, model_cache_path, self.hf_hub_offline
            ):
                self._cached_model_path = str(model_cache_path)
                return self._cached_model_path
            return self.model_name

        # 快取不存在，返回模型名稱讓 vLLM 嘗試下載
        self._cached_model_path = self.model_name
        return self._cached_model_path

    @property
    def api_model_name(self) -> str:
        """呼叫 OpenAI 相容 API 時要帶的 model 名稱。

        vLLM 帶了 --served-model-name 就只接受該名稱；沒設時接受的是 --model
        （resolved_model_path），直接送 MODEL_NAME 在相對路徑時會對不上而 404。
        """
        return self.served_model_name.strip() or self.resolved_model_path

    def _requires_tiktoken_encodings(self) -> bool:
        """判斷是否需要注入 TIKTOKEN_ENCODINGS_BASE（僅 gpt-oss）。"""
        candidates = [self.model_name, self.resolved_model_path]
        for candidate in candidates:
            if "gpt-oss" in candidate.lower():
                return True
        return False

    def _resolve_tiktoken_encodings_base(self) -> str | None:
        """解析 gpt-oss 需要的 encodings 目錄；未設定時回傳 None。"""
        configured = self.tiktoken_encodings_base.strip()
        if not configured:
            return None

        expanded = os.path.expandvars(os.path.expanduser(configured))
        if "$" in expanded:
            return None

        configured_path = Path(expanded)
        if not configured_path.is_absolute():
            configured_path = (PROJECT_ROOT / configured_path).resolve()
        return str(configured_path)

    def build_vllm_serve_args(self) -> list[str]:
        """構建 vllm serve 命令列參數"""
        args = [
            "--model", self.resolved_model_path,
            "--host", self.api_host,
            "--port", str(self.api_port),
            "--dtype", self.dtype,
            "--max-model-len", str(self.max_model_len),
            "--gpu-memory-utilization", str(self.gpu_memory_utilization),
            "--max-num-seqs", str(self.max_num_seqs),
            "--max-num-batched-tokens", str(self.max_num_batched_tokens),
            "--tensor-parallel-size", str(self.tensor_parallel_size),
            # API_KEY 不放進命令列（會被印進日誌、也能用 ps 看到），
            # 改由 inject_env_vars() 經 VLLM_API_KEY 環境變數傳給子程序。
        ]
        if self.served_model_name:
            args.extend(["--served-model-name", self.served_model_name])

        if self.trust_remote_code:
            args.append("--trust-remote-code")
        if self.enforce_eager:
            args.append("--enforce-eager")
        # vLLM 0.22.1 的 enable_prefix_caching 預設是 None，會依模型支援
        # 情形自動補成 True；只在 True 時帶旗標、False 時不帶，對一般
        # decoder 模型仍會開啟前綴快取。兩邊都要明確送出旗標。
        if self.enable_prefix_caching:
            args.append("--enable-prefix-caching")
        else:
            args.append("--no-enable-prefix-caching")
        # vLLM 0.22.1 只有 --enable-log-requests（BooleanOptionalAction，
        # 預設關閉），沒有 --disable-log-requests；送後者會讓 api_server
        # 以 unrecognized arguments 結束。disable_log_requests=False
        # 代表要記錄請求，必須明確啟用，True 則明確關閉。
        if self.disable_log_requests:
            args.append("--no-enable-log-requests")
        else:
            args.append("--enable-log-requests")
        if self.disable_custom_all_reduce:
            args.append("--disable-custom-all-reduce")
        if self.quantization:
            args.extend(["--quantization", self.quantization])
        if self.kv_cache_dtype:
            args.extend(["--kv-cache-dtype", self.kv_cache_dtype])
        if self.mamba_ssm_cache_dtype:
            args.extend(["--mamba-ssm-cache-dtype", self.mamba_ssm_cache_dtype])
        if self.speculative_config:
            args.extend(["--speculative-config", self.speculative_config])
        if self.allowed_local_media_path:
            args.extend(["--allowed-local-media-path", self.allowed_local_media_path])
        tool_call_parser = self.tool_call_parser.strip()
        # ENABLE_AUTO_TOOL_CHOICE 與 TOOL_CALL_PARSER 的衝突已在
        # validate_auto_tool_choice_requires_parser 載入設定時檢查。
        if self.enable_auto_tool_choice:
            args.append("--enable-auto-tool-choice")
        if tool_call_parser:
            args.extend(["--tool-call-parser", tool_call_parser])
        if self.reasoning_parser:
            args.extend(["--reasoning-parser", self.reasoning_parser])
        if self.reasoning_config:
            args.extend(["--reasoning-config", self.reasoning_config])
        if self.chat_template:
            tmpl_path = Path(self.chat_template)
            if not tmpl_path.is_absolute():
                tmpl_path = PROJECT_ROOT / tmpl_path
            args.extend(["--chat-template", str(tmpl_path)])
        if self.generation_config:
            args.extend(["--generation-config", self.generation_config])
        if self.enable_request_id_headers:
            args.append("--enable-request-id-headers")
        if self.scheduling_policy:
            args.extend(["--scheduling-policy", self.scheduling_policy])
        if self.enable_chunked_prefill:
            args.append("--enable-chunked-prefill")
        if self.long_prefill_token_threshold is not None:
            args.extend(["--long-prefill-token-threshold", str(self.long_prefill_token_threshold)])
        if self.limit_mm_per_prompt:
            args.extend(["--limit-mm-per-prompt", self.limit_mm_per_prompt])
        if self.moe_backend:
            args.extend(["--moe-backend", self.moe_backend])

        return args

    def inject_env_vars(self) -> None:
        """注入環境變數到當前程序"""
        cache_dir = Path(self.hf_cache_dir)
        if not cache_dir.is_absolute():
            cache_dir = (PROJECT_ROOT / cache_dir).resolve()
        cache_dir.mkdir(parents=True, exist_ok=True)

        runtime_hf_home = PROJECT_ROOT / ".runtime" / "huggingface"
        runtime_hf_home.mkdir(parents=True, exist_ok=True)
        modules_cache = runtime_hf_home / "modules" / "transformers_modules"
        modules_cache.mkdir(parents=True, exist_ok=True)

        # 改寫 HF_HOME 之前先保留 huggingface-cli 登入 token 的位置：
        # huggingface_hub 預設從 HF_HOME/token 讀 token，HF_HOME 改成
        # .runtime/huggingface 後，原本 ~/.cache/huggingface/token
        # （或操作者自訂的 HF_HOME/token）就讀不到了。已設 HF_TOKEN／
        # HUGGING_FACE_HUB_TOKEN 或 HF_TOKEN_PATH 時不覆寫：token 環境
        # 變數的優先順序本來就高於 token 檔。
        if (
            not (os.environ.get("HF_TOKEN_PATH") or "").strip()
            and not (os.environ.get("HF_TOKEN") or "").strip()
            and not (os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
            and not self.hf_token.strip()
        ):
            previous_hf_home = (os.environ.get("HF_HOME") or "").strip()
            if previous_hf_home:
                token_dir = Path(previous_hf_home).expanduser()
            else:
                xdg_cache_home = (os.environ.get("XDG_CACHE_HOME") or "").strip()
                if xdg_cache_home:
                    token_dir = Path(xdg_cache_home).expanduser() / "huggingface"
                else:
                    token_dir = Path.home() / ".cache" / "huggingface"
            os.environ["HF_TOKEN_PATH"] = str(token_dir / "token")

        os.environ["HF_HUB_CACHE"] = str(cache_dir)
        os.environ["HUGGINGFACE_HUB_CACHE"] = str(cache_dir)
        os.environ["HF_HOME"] = str(runtime_hf_home)
        os.environ["HF_MODULES_CACHE"] = str(modules_cache)
        if self.hf_token.strip():
            # .env 檔（單模型 .env.interface 不經 load_dotenv）裡的
            # HF_TOKEN 經 Settings 讀入，注入時匯出給子程序；環境變數
            # 已有的 HF_TOKEN 已由 pydantic-settings 優先讀入。
            os.environ["HF_TOKEN"] = self.hf_token.strip()
        os.environ.setdefault("HUGGING_FACE_HUB_TOKEN", "")
        os.environ.setdefault("HF_HUB_OFFLINE", str(self.hf_hub_offline))
        # vLLM 0.22.1 以 VLLM_API_KEY 環境變數取得 API 金鑰；engine.start()
        # 呼叫本方法後會把 os.environ 複製給子程序。直接指派（不 setdefault），
        # 讓 Settings 的 API_KEY 為準，不沿用外部環境裡可能不同的舊值。
        os.environ["VLLM_API_KEY"] = self.api_key
        # vLLM 0.22.1 以 VLLM_NO_USAGE_STATS / DO_NOT_TRACK 控制匿名統計，
        # 不再接受舊的 VLLM_USAGE_STATS_ENABLED。
        disable_usage_stats = (
            self.vllm_no_usage_stats
            if self.vllm_no_usage_stats is not None
            else (not self.vllm_usage_stats_enabled)
        )
        os.environ.pop("VLLM_USAGE_STATS_ENABLED", None)
        if disable_usage_stats:
            os.environ["VLLM_NO_USAGE_STATS"] = "1"
        else:
            os.environ.pop("VLLM_NO_USAGE_STATS", None)
        os.environ.setdefault("TOKENIZERS_PARALLELISM", str(self.tokenizers_parallelism).lower())
        
        # Triton/CUDA 設定 - 對 Blackwell 等新 GPU 至關重要
        if self.triton_ptxas_path:
            os.environ.setdefault("TRITON_PTXAS_PATH", self.triton_ptxas_path)
        if self.cuda_home:
            os.environ.setdefault("CUDA_HOME", self.cuda_home)
        if self.triton_cache_dir:
            os.environ.setdefault("TRITON_CACHE_DIR", self.triton_cache_dir)

        # 僅 gpt-oss 需要額外的 tiktoken encodings 路徑
        if self._requires_tiktoken_encodings():
            resolved_tiktoken_path = self._resolve_tiktoken_encodings_base()
            if resolved_tiktoken_path:
                os.environ["TIKTOKEN_ENCODINGS_BASE"] = resolved_tiktoken_path
            else:
                os.environ.pop("TIKTOKEN_ENCODINGS_BASE", None)
        else:
            os.environ.pop("TIKTOKEN_ENCODINGS_BASE", None)

        # 空值時移除，避免沿用外部環境中既有值，交由 vLLM 自動選擇
        if self.vllm_nvfp4_gemm_backend:
            os.environ["VLLM_NVFP4_GEMM_BACKEND"] = self.vllm_nvfp4_gemm_backend
        else:
            os.environ.pop("VLLM_NVFP4_GEMM_BACKEND", None)


@lru_cache(maxsize=8)
def _get_settings_cached(env_file: str) -> Settings:
    """依 env 檔案快取設定物件。"""
    settings = Settings(_env_file=env_file)
    settings.inject_env_vars()
    return settings


def get_settings(env_file: str | Path | None = None) -> Settings:
    """取得設定物件。

    env 檔不存在時直接報錯，不能默默改用內建預設值：預設模型與快取目錄
    寫在程式裡，少了設定檔就等於啟動一個沒人指定的模型（與多模型模式
    load_model_instances 的檢查一致）。
    """
    env_path = resolve_env_file(env_file)
    if not env_path.is_file():
        raise FileNotFoundError(f"設定檔不存在: {env_path}")
    return _get_settings_cached(str(env_path))
