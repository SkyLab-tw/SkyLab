#!/usr/bin/env python3
"""Generate a LiteLLM Proxy config from ``models.json``.

The generated config is intentionally a runtime artifact.  It must not be
committed because the deployment mode may contain infrastructure details and
literal upstream keys supplied through ``apikeys``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from model_deployment import (  # noqa: E402
    ENV_REFERENCE,
    deployment_kind,
    upstream_connection,
)

DEFAULT_MODELS = PROJECT_ROOT / "models.json"
DEFAULT_TEMPLATE = PROJECT_ROOT / "litellm" / "config.template.yaml"
DEFAULT_OUTPUT = PROJECT_ROOT / "litellm" / "config.yaml"
# Matches extra_hosts in litellm/docker-compose.yml.
LOCAL_ENGINE_HOST_FROM_GATEWAY = "host.docker.internal"
# 預設值的唯一可調來源；Campus 後端 model_capacity 的後備常數（FALLBACK_RPM、
# FALLBACK_SEATS）必須與這兩個值一致。
DEFAULT_RPM = 20
DEFAULT_REMOTE_PARALLEL = 16
# litellm.rpm: false 時寫進 model_info，Campus 後端只認這個標記判定「不限制」。
UNLIMITED_MARKER = "campus_unlimited"
# 改名過渡期的舊名稱（legacy_aliases）各自是一個 deployment，但背後是同一個模型。
# 在舊名稱的 model_info 寫上正式 alias，Campus 後端才知道要合併計算容量。
CANONICAL_MARKER = "campus_canonical_alias"


def _path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else Path.cwd() / path


def write_private_text(path: Path, text: str) -> None:
    """Write ``text`` so that only the file owner can read it (mode 0600).

    The config may carry literal upstream keys, so the mode is tightened on
    every write, before any content lands.  The file is rewritten in place
    (same inode) because LiteLLM bind-mounts this exact file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_BINARY (Windows): only the text layer translates newlines, as write_text does.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        # chmod fails (e.g. file owned by another account) before truncation,
        # so the previous config survives intact.
        os.chmod(path, 0o600)
        handle.truncate()
        handle.write(text)


def _require_str(model: dict[str, Any], field: str, index: int) -> str:
    value = model.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"模型配置 #{index} 的 '{field}' 必須是非空字串")
    return value.strip()


def _validate_legacy_aliases(
    legacy_aliases: Any,
    all_aliases: set[str],
    index: int,
) -> list[str]:
    if legacy_aliases is None:
        return []
    if not isinstance(legacy_aliases, list):
        raise ValueError(f"模型配置 #{index} 的 legacy_aliases 必須為陣列")

    names: list[str] = []
    today = date.today()
    minimum_remove_after = today + timedelta(days=30)
    for legacy_index, legacy in enumerate(legacy_aliases):
        if not isinstance(legacy, dict):
            raise ValueError(
                f"模型配置 #{index} 的 legacy_aliases #{legacy_index} 必須為物件"
            )
        name = legacy.get("name")
        remove_after = legacy.get("remove_after")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"模型配置 #{index} 的 legacy_aliases #{legacy_index} 缺少 name"
            )
        if not isinstance(remove_after, str):
            raise ValueError(
                f"模型配置 #{index} 的 legacy alias {name!r} 缺少 remove_after"
            )
        try:
            remove_date = date.fromisoformat(remove_after)
        except ValueError as exc:
            raise ValueError(
                f"模型配置 #{index} 的 legacy alias {name!r} remove_after 必須為 YYYY-MM-DD"
            ) from exc
        # 30 天保留期只能在新增 alias 時檢查；每次載入都拿今天比對，
        # 會讓 alias 在移除日前 30 天起卡死所有設定產生與 --check-only。
        if remove_date < today:
            raise ValueError(
                f"模型配置 #{index} 的 legacy alias {name!r} 已於 {remove_after} 到期，"
                "請從 models.json 移除"
            )
        if remove_date < minimum_remove_after:
            print(
                f"警告: 模型配置 #{index} 的 legacy alias {name!r} 將於 {remove_after} "
                "到期，請提醒呼叫端改用正式 alias",
                file=sys.stderr,
            )
        normalized = name.strip()
        if normalized in all_aliases:
            raise ValueError(f"公開 alias 重複: {normalized}")
        all_aliases.add(normalized)
        names.append(normalized)
    return names


def load_models(path: Path) -> list[dict[str, Any]]:
    try:
        # utf-8-sig: tolerate the BOM Windows editors add to hand-written files.
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        # 只帶位置與 parser 訊息，不帶檔案內容（可能含 apikeys）。
        raise ValueError(
            f"models.json 不是有效 JSON: {path}"
            f"（第 {exc.lineno} 行第 {exc.colno} 欄：{exc.msg}）"
        ) from exc
    if not isinstance(raw, list) or not raw:
        raise ValueError("models.json 必須是非空陣列")

    aliases: set[str] = set()
    served_names: set[str] = set()
    ports: set[int] = set()
    models: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"模型配置 #{index} 必須為物件")
        alias = _require_str(item, "alias", index)
        served_model_name = _require_str(item, "served_model_name", index)
        kind = deployment_kind(item)
        api_base, key_name = upstream_connection(item)
        if alias in aliases:
            raise ValueError(f"公開 alias 重複: {alias}")
        if kind == "local":
            _require_str(item, "model_name", index)
            port = item["api_port"]
            if served_model_name in served_names:
                raise ValueError(f"served_model_name 重複: {served_model_name}")
            if port in ports:
                raise ValueError(f"api_port 重複: {port}")
            served_names.add(served_model_name)
            ports.add(port)
        aliases.add(alias)

        metadata = item.get("litellm", {})
        if not isinstance(metadata, dict):
            raise ValueError(f"模型 {alias} 的 litellm 必須為物件")
        # 只認 rpm 與 max_parallel_requests：其他鍵（例如拼錯的欄位名）不會被
        # 寫進產生結果，若無聲丟棄就會靜靜退回預設容量，所以一律明確報錯。
        unknown = sorted(set(metadata) - {"rpm", "max_parallel_requests"})
        if unknown:
            raise ValueError(
                f"模型 {alias} 的 litellm 有不支援的欄位：{', '.join(unknown)}"
                "（只支援 rpm、max_parallel_requests）"
            )
        # 沒填時預設 DEFAULT_RPM。只有 false 代表不限制：不送 rpm 與同時處理數給 LiteLLM
        # （LiteLLM 不設即不限），並在 model_info 加 campus_unlimited 標記，Campus 後端只認這個標記；
        # 後端讀不到數字時一律用同樣的預設值，不會變成不限。
        rpm = metadata.get("rpm", DEFAULT_RPM)
        if rpm is not False and (isinstance(rpm, bool) or not isinstance(rpm, int) or rpm < 1):
            raise ValueError(f"模型 {alias} 的 litellm.rpm 必須為正整數或 false")
        unlimited = rpm is False
        if unlimited and "max_parallel_requests" in metadata:
            raise ValueError(
                f"模型 {alias} 的 litellm.rpm 為 false（不限制）時不可設定 max_parallel_requests"
            )
        # 同時處理數：本機模型預設等於 vLLM 的 max_num_seqs；遠端模型預設 DEFAULT_REMOTE_PARALLEL。
        # Campus relay 依它限制處理中的請求數，LiteLLM 也據此擋超量。
        parallel = (
            None
            if unlimited
            else metadata.get(
                "max_parallel_requests",
                item.get("max_num_seqs") if kind == "local" else DEFAULT_REMOTE_PARALLEL,
            )
        )
        if parallel is not None and (
            isinstance(parallel, bool) or not isinstance(parallel, int) or parallel < 1
        ):
            raise ValueError(f"模型 {alias} 的 litellm.max_parallel_requests 必須為正整數")
        capabilities = item.get("capabilities", {})
        if not isinstance(capabilities, dict):
            raise ValueError(f"模型 {alias} 的 capabilities 必須為物件")
        model_info = item.get("model_info", {})
        if not isinstance(model_info, dict):
            raise ValueError(f"模型 {alias} 的 model_info 必須為物件")
        if "capabilities" in model_info:
            raise ValueError(f"模型 {alias} 的 capabilities 請寫在頂層，不要放進 model_info")
        if UNLIMITED_MARKER in model_info:
            raise ValueError(
                f"模型 {alias} 的 model_info 不可自行設定 {UNLIMITED_MARKER}，不限制請用 litellm.rpm: false"
            )
        if CANONICAL_MARKER in model_info:
            raise ValueError(
                f"模型 {alias} 的 model_info 不可自行設定 {CANONICAL_MARKER}，舊名稱請寫在 legacy_aliases"
            )
        if "mode" in model_info and (
            not isinstance(model_info["mode"], str) or not model_info["mode"].strip()
        ):
            raise ValueError(f"模型 {alias} 的 model_info.mode 必須是非空字串")

        model = dict(item)
        model["alias"] = alias
        model["served_model_name"] = served_model_name
        model["deployment"] = kind
        model["api_base"] = api_base
        model["api_key_env"] = key_name
        if "apikeys" in model:
            model["apikeys"] = model["apikeys"].strip()
        model["litellm"] = {} if unlimited else {"rpm": rpm}
        if parallel is not None:
            model["litellm"]["max_parallel_requests"] = parallel
        model["capabilities"] = capabilities
        model["model_info"] = {**model_info, UNLIMITED_MARKER: True} if unlimited else model_info
        model["_legacy_alias_names"] = _validate_legacy_aliases(
            item.get("legacy_aliases"), aliases, index
        )
        models.append(model)
    return models


def load_template(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("LiteLLM template 必須為 YAML object")
    if "model_list" in data or "database_url" in data.get("general_settings", {}):
        raise ValueError("template 不得定義 model_list 或 database_url")
    return data


def gateway_api_base(model: dict[str, Any], mode: str) -> str:
    """Return the upstream URL as seen by the gateway process.

    ``api_base`` is the host view (local engines on 127.0.0.1).  The production
    gateway runs in a bridge-network container where loopback is the container
    itself, so local engines are reached through the Docker host mapping.
    """
    if mode == "production" and model["deployment"] == "local":
        return model["api_base"].replace("127.0.0.1", LOCAL_ENGINE_HOST_FROM_GATEWAY, 1)
    return model["api_base"]


def vllm_scrape_targets(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prometheus ``file_sd`` target groups for each distinct vLLM upstream.

    Prometheus runs in the same bridge network as the gateway, so it uses the
    gateway's view of each upstream.  vLLM serves ``/metrics`` next to ``/v1``
    without the API key; a path prefix before ``/v1`` (reverse proxy) is kept.
    """
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for model in models:
        url = urlsplit(gateway_api_base(model, "production"))
        prefix = url.path.rstrip("/").removesuffix("/v1")
        key = (url.scheme, url.netloc, f"{prefix}/metrics")
        group = groups.setdefault(
            key,
            {
                "targets": [url.netloc],
                "labels": {
                    "__scheme__": url.scheme,
                    "__metrics_path__": f"{prefix}/metrics",
                    "deployment": model["deployment"],
                    "skylab_models": "",
                },
            },
        )
        aliases = [a for a in group["labels"]["skylab_models"].split(",") if a]
        group["labels"]["skylab_models"] = ",".join([*aliases, model["alias"]])
    return list(groups.values())


def _deployment(model: dict[str, Any], public_name: str, mode: str) -> dict[str, Any]:
    return {
        "model_name": public_name,
        "litellm_params": {
            "model": f"hosted_vllm/{model['served_model_name']}",
            # The current hosted_vllm provider appends its OpenAI endpoint
            # path directly to api_base. vLLM itself serves those routes below
            # /v1, so the version prefix must be part of the generated base.
            "api_base": gateway_api_base(model, mode),
            "api_key": model.get("apikeys", f"os.environ/{model['api_key_env']}"),
            # 比 Campus relay 的生成時限（1800 秒）長，避免 LiteLLM 先斷；
            # 與 config.template.yaml 的兩處 timeout 同值，原因見該檔註解。
            "timeout": 1860,
            **model["litellm"],
        },
        # models.json 的 model_info（例如 mode: embedding）覆蓋預設值。
        "model_info": {
            "mode": "chat",
            "capabilities": model["capabilities"],
            **model["model_info"],
            **({CANONICAL_MARKER: model["alias"]} if public_name != model["alias"] else {}),
        },
    }


def render_config(
    models: list[dict[str, Any]], template: dict[str, Any], mode: str
) -> dict[str, Any]:
    config = dict(template)
    general_settings = dict(config.get("general_settings", {}))
    general_settings["master_key"] = "os.environ/LITELLM_MASTER_KEY"
    if mode == "production":
        general_settings["database_url"] = "os.environ/DATABASE_URL"
    config["general_settings"] = general_settings
    config["model_list"] = [
        _deployment(model, public_name, mode)
        for model in models
        for public_name in [model["alias"], *model["_legacy_alias_names"]]
    ]
    return config


def validate_generated_config(config: dict[str, Any]) -> None:
    if not config.get("model_list") or not config.get("general_settings", {}).get("master_key"):
        raise ValueError("產生設定缺少必要的環境變數 reference")

    def check(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"master_key", "database_url", "salt_key"}:
                    if not isinstance(child, str) or not ENV_REFERENCE.fullmatch(child):
                        raise ValueError("管理與資料庫 secret 必須使用環境變數 reference")
                elif key == "api_key" and (not isinstance(child, str) or not child.strip()):
                    raise ValueError("模型 api_key 必須為非空字串")
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)

    check(config)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", default=str(DEFAULT_MODELS))
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--mode", choices=("integration", "production"), default="integration")
    parser.add_argument("--bootstrap", action="store_true", help="首次建立 gateway、尚未核發 service key 時只產生 production 設定")
    args = parser.parse_args()

    if args.bootstrap and args.mode != "production":
        parser.error("--bootstrap requires --mode production")
    if args.mode == "production" and not args.bootstrap and not os.getenv("LITELLM_SERVICE_API_KEY"):
        parser.error("production mode requires LITELLM_SERVICE_API_KEY to be injected")

    try:
        models = load_models(_path(args.models))
        template = load_template(_path(args.template))
        config = render_config(models, template, args.mode)
        validate_generated_config(config)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    output = _path(args.output)
    try:
        write_private_text(output, yaml.safe_dump(config, sort_keys=False))
    except OSError as exc:
        parser.error(f"無法寫入 {output}：{exc}")
    print(f"Generated LiteLLM {args.mode} config: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
