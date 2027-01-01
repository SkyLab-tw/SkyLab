from __future__ import annotations

import copy
import http.client
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from config.multi_model import load_model_instances, validate_cluster_resources
from model_deployment import upstream_connection

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from generate_litellm_config import (
    load_models,
    render_config,
    validate_generated_config,
)
from prepare_ai_stack import check_upstreams, validate_environment


def local_model() -> dict:
    return {"alias": "local", "served_model_name": "shared-model", "model_name": "model", "api_port": 8103, "gpu_memory_utilization": 0.4}


def remote_model() -> dict:
    return {"alias": "remote", "deployment": "remote", "served_model_name": "shared-model", "api_base": "http://192.0.2.20:8103/v1/", "api_key_env": "REMOTE_LAB_API_KEY", "gpu_memory_utilization": 0.9}


def test_remote_route_does_not_launch_engine_or_allocate_local_gpu(tmp_path, monkeypatch):
    path = tmp_path / "models.json"
    path.write_text(json.dumps([local_model(), remote_model()]))
    env = tmp_path / ".env.API"
    env.write_text("API_KEY=test-upstream\nAPI_HOST=127.0.0.1\n")
    instances = load_model_instances(env, path)
    assert [m.alias for m in instances] == ["local"]
    monkeypatch.setenv("CLUSTER_GPU_UTIL_HARD_LIMIT", "0.95")
    validate_cluster_resources(instances)
    config = render_config(load_models(path), {}, "production")
    validate_generated_config(config)
    params = config["model_list"][1]["litellm_params"]
    assert params["api_base"] == "http://192.0.2.20:8103/v1"
    assert params["api_key"] == "os.environ/REMOTE_LAB_API_KEY"
    assert params["model"] == "hosted_vllm/shared-model"


def test_remote_routes_support_default_and_literal_api_keys(tmp_path):
    models_path = tmp_path / "models.json"
    default_key_model = {
        **remote_model(),
        "alias": "remote-default-key",
    }
    default_key_model.pop("api_key_env")
    literal_key_model = {
        **remote_model(),
        "alias": "remote-literal-key",
        "api_base": "http://192.0.2.21:8103/v1",
        "apikeys": "literal-remote-key",
    }
    literal_key_model.pop("api_key_env")
    models_path.write_text(json.dumps([default_key_model, literal_key_model]))

    config = render_config(load_models(models_path), {}, "production")

    assert config["model_list"][0]["litellm_params"]["api_key"] == (
        "os.environ/VLLM_UPSTREAM_API_KEY"
    )
    assert config["model_list"][1]["litellm_params"]["api_key"] == (
        "literal-remote-key"
    )
    validate_generated_config(config)


@pytest.mark.parametrize(("update", "remove", "expected"), [
    ({"api_base": "http://192.0.2.20:8103"}, (), "remote api_base 必須是含 /v1 的"),
    ({"api_base": "http://user:password@192.0.2.20/v1"}, (), "remote api_base 必須是含 /v1 的"),
    ({"api_base": "http://192.0.2.20/v1?key=secret"}, (), "remote api_base 必須是含 /v1 的"),
    ({"api_base": "http://0.0.0.0:8103/v1"}, (), "remote api_base 必須是含 /v1 的"),
    ({"api_base": "http://192.0.2.20:99999/v1"}, (), "remote api_base 必須是含 /v1 的"),
    ({"api_key_env": "LITELLM_MASTER_KEY"}, (), "api_key_env 必須為上游金鑰的環境變數名稱"),
    ({"api_key_env": "os.environ/REMOTE_KEY"}, (), "api_key_env 必須為上游金鑰的環境變數名稱"),
    ({"api_key": "a-secret"}, (), "models.json 不支援 api_key"),
    ({"apikeys": ""}, ("api_key_env",), "apikeys 必須為非空字串"),
    ({"apikeys": ["a-secret"]}, ("api_key_env",), "apikeys 必須為非空字串"),
    ({"apikeys": "a-secret", "api_key_env": "REMOTE_LAB_API_KEY"}, (), "apikeys 與 api_key_env 不可同時設定"),
    ({"apikeys": "a-secret", "deployment": "local", "api_port": 8103}, ("api_key_env", "api_base"), "apikeys 只可用於 deployment=remote"),
    ({"deployment": "remtoe"}, (), "deployment 必須為 local 或 remote"),
])
def test_invalid_remote_connection_rejected_without_echoing_secret(update, remove, expected):
    model = {**remote_model(), **update}
    for key in remove:
        model.pop(key, None)
    with pytest.raises(ValueError, match=expected) as error:
        upstream_connection(model)
    assert "password" not in str(error.value)
    assert "a-secret" not in str(error.value)


@pytest.mark.parametrize(
    "apikeys",
    [
        "os.environ/LITELLM_MASTER_KEY",
        "  os.environ/LITELLM_MASTER_KEY  ",
        "os.environ/REMOTE_LAB_API_KEY",
        "os.environ/UNSET_VARIABLE",
    ],
)
def test_apikeys_rejects_env_references(apikeys):
    model = {**remote_model(), "apikeys": apikeys}
    model.pop("api_key_env")

    with pytest.raises(ValueError, match="api_key_env") as error:
        upstream_connection(model)

    # 錯誤訊息不可把引用字串（可能指向管理金鑰）原樣回顯。
    assert apikeys.strip() not in str(error.value)


def test_generated_config_requires_admin_secret_env_references():
    config = {"model_list": [{"litellm_params": {"api_key": "prefix os.environ/REMOTE_KEY secret"}}], "general_settings": {"master_key": "os.environ/LITELLM_MASTER_KEY"}}
    validate_generated_config(config)
    config["general_settings"]["master_key"] = "literal-master-key"
    with pytest.raises(ValueError, match="環境變數 reference"):
        validate_generated_config(config)


def test_bootstrap_can_generate_production_config_before_key_provisioning(tmp_path):
    models_path = tmp_path / "models.json"
    output_path = tmp_path / "config.yaml"
    models_path.write_text(json.dumps([local_model(), remote_model()]))
    service_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env.pop("LITELLM_SERVICE_API_KEY", None)
    command = [sys.executable, str(service_root / "tools/generate_litellm_config.py"), "--models", str(models_path), "--output", str(output_path), "--mode", "production"]
    normal = subprocess.run(command, env=env, capture_output=True, text=True)
    assert normal.returncode != 0
    assert not output_path.exists()
    bootstrap = subprocess.run([*command, "--bootstrap"], env=env, capture_output=True, text=True)
    assert bootstrap.returncode == 0
    import yaml
    config = yaml.safe_load(output_path.read_text())
    assert config["general_settings"]["database_url"] == "os.environ/DATABASE_URL"
    validate_generated_config(config)


def environment_fixture():
    root = {"AI_API_API_KEY": "sk-service-secret"}
    campus = {
        **root, "AI_API_BASE_URL": "http://litellm:4000",
        "LITELLM_RUNTIME_BASE_URL": "http://litellm:4000",
        "LITELLM_RUNTIME_API_KEY": "sk-service-secret",
        "POSTGRES_DB": "campus", "POSTGRES_USER": "campus",
    }
    gateway = {
        "LITELLM_MASTER_KEY": "sk-master-secret", "LITELLM_SALT_KEY": "salt-secret",
        "VLLM_UPSTREAM_API_KEY": "upstream-secret",
        "DATABASE_URL": "postgresql://litellm:db-secret@db:5432/litellm",
    }
    services = {name: {"environment": copy.deepcopy(campus)} for name in ("backend", "worker", "prestart")}
    services["litellm"] = {"environment": gateway, "ports": [{"target": 4000, "published": "4100", "host_ip": "127.0.0.1"}]}
    models = [{**local_model(), "deployment": "local", "api_key_env": "VLLM_UPSTREAM_API_KEY", "_legacy_alias_names": []}]
    return root, services, models, {"API_KEY": "upstream-secret", "API_HOST": "0.0.0.0"}


def test_preflight_accepts_isolated_credentials():
    validate_environment(*environment_fixture())


def test_preflight_accepts_remote_literal_key_without_gateway_env():
    root, services, models, engine = environment_fixture()
    literal_model = {
        **remote_model(),
        "apikeys": "literal-remote-key",
    }
    literal_model.pop("api_key_env")
    models.append(literal_model)

    validate_environment(root, services, models, engine)


@pytest.mark.parametrize(("failure", "expected"), [
    ("root-secret", "留在 litellm"),
    ("backend-secret", "worker 不可注入 LiteLLM 管理或上游金鑰"),
    ("loopback", "AI_API_BASE_URL 請改用"),
    ("host-gateway", "LITELLM_RUNTIME_BASE_URL 請改用"),
    ("same-db", "LiteLLM 必須使用與 Campus 不同的資料庫名稱及帳號"),
    ("same-key", "Campus service key 必須與 LiteLLM master"),
    ("wrong-upstream", "本機模型 local 上游金鑰"),
    ("remote-key-missing", "請設定有效的 REMOTE_LAB_API_KEY"),
    ("literal-key-placeholder", "的 apikeys 尚未設定有效金鑰"),
    ("pgbouncer", "不可經 PgBouncer"),
    ("db-loopback", "DATABASE_URL 的 loopback"),
    ("service-key-format", "AI_API_API_KEY 必須是 LiteLLM virtual key 格式"),
    ("engine-loopback", "API_HOST 只綁 loopback"),
])
def test_preflight_rejects_unsafe_or_inconsistent_deployment(failure, expected):
    root, services, models, engine = environment_fixture()
    if failure == "root-secret":
        root["LITELLM_MASTER_KEY"] = services["litellm"]["environment"]["LITELLM_MASTER_KEY"]
    elif failure == "backend-secret":
        services["worker"]["environment"]["DATABASE_URL"] = "db-secret"
    elif failure == "loopback":
        services["backend"]["environment"]["AI_API_BASE_URL"] = "http://127.0.0.1:4000"
    elif failure == "host-gateway":
        services["worker"]["environment"]["LITELLM_RUNTIME_BASE_URL"] = "http://host.docker.internal:4000"
    elif failure == "same-db":
        services["litellm"]["environment"]["DATABASE_URL"] = "postgresql://litellm:db-secret@db:5432/campus"
    elif failure == "same-key":
        services["backend"]["environment"]["AI_API_API_KEY"] = services["litellm"]["environment"]["LITELLM_MASTER_KEY"]
        services["backend"]["environment"]["LITELLM_RUNTIME_API_KEY"] = services["litellm"]["environment"]["LITELLM_MASTER_KEY"]
    elif failure == "wrong-upstream":
        engine["API_KEY"] = "wrong-secret"
    elif failure == "pgbouncer":
        services["litellm"]["environment"]["DATABASE_URL"] = "postgresql://litellm:db-secret@pgbouncer:5432/litellm"
    elif failure == "db-loopback":
        services["litellm"]["environment"]["DATABASE_URL"] = "postgresql://litellm:db-secret@127.0.0.1:5433/litellm"
    elif failure == "service-key-format":
        for name in ("backend", "worker", "prestart"):
            services[name]["environment"].update(AI_API_API_KEY="service-secret", LITELLM_RUNTIME_API_KEY="service-secret")
    elif failure == "engine-loopback":
        engine["API_HOST"] = "127.0.0.1"
    elif failure == "literal-key-placeholder":
        model = {**remote_model(), "apikeys": "replace-with-remote-key"}
        model.pop("api_key_env")
        models.append(model)
    else:
        models.append(remote_model())
    with pytest.raises(ValueError, match=expected) as error:
        validate_environment(root, services, models, engine)
    assert all(secret not in str(error.value) for secret in ("sk-master-secret", "db-secret", "service-secret", "upstream-secret"))


def test_upstream_check_validates_served_name_without_inference(monkeypatch):
    requested = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"data":[{"id":"shared-model"}]}'

    class Opener:
        def open(self, request, timeout):
            requested.append(request)
            return Response()

    import prepare_ai_stack
    monkeypatch.setattr(prepare_ai_stack, "build_opener", lambda *args: Opener())
    model = {**remote_model(), "api_base": "http://192.0.2.20:8103/v1"}
    check_upstreams([model], {"REMOTE_LAB_API_KEY": "remote-secret"})
    assert requested[0].full_url.endswith("/v1/models")
    assert requested[0].get_method() == "GET"
    assert requested[0].get_header("Authorization") == "Bearer remote-secret"


def test_upstream_check_rejects_unexpected_served_name(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"data":[{"id":"other-model"}]}'

    class Opener:
        def open(self, request, timeout):
            return Response()

    import prepare_ai_stack
    monkeypatch.setattr(prepare_ai_stack, "build_opener", lambda *args: Opener())
    model = {**remote_model(), "api_base": "http://192.0.2.20:8103/v1"}
    with pytest.raises(ValueError, match="未提供指定的 served_model_name"):
        check_upstreams([model], {"REMOTE_LAB_API_KEY": "remote-secret"})


def test_upstream_check_uses_remote_literal_key(monkeypatch):
    requested = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"data":[{"id":"shared-model"}]}'

    class Opener:
        def open(self, request, timeout):
            requested.append(request)
            return Response()

    import prepare_ai_stack

    monkeypatch.setattr(prepare_ai_stack, "build_opener", lambda *args: Opener())
    model = {
        **remote_model(),
        "api_base": "http://192.0.2.20:8103/v1",
        "apikeys": "literal-remote-key",
    }
    model.pop("api_key_env")

    check_upstreams([model], {})

    assert requested[0].get_header("Authorization") == "Bearer literal-remote-key"


def _start_workspace(tmp_path, monkeypatch):
    import prepare_ai_stack
    root_env, services, _, engine = environment_fixture()
    monkeypatch.setenv("API_KEY", engine["API_KEY"])
    monkeypatch.setenv("API_HOST", engine["API_HOST"])
    service_root = tmp_path / "vllm-service"
    gateway_root = service_root / "litellm"
    gateway_root.mkdir(parents=True)
    (tmp_path / ".env").write_text("\n".join(f"{k}={v}" for k, v in root_env.items()))
    (gateway_root / ".env").write_text("# isolated gateway\n")
    (service_root / ".env.API").write_text(f"API_KEY={engine['API_KEY']}\n")
    models_path = service_root / "models.json"
    models_path.write_text(json.dumps([local_model()]))
    template_path = gateway_root / "config.template.yaml"
    template_path.write_text("{}\n")
    monkeypatch.setattr(prepare_ai_stack, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(prepare_ai_stack, "PROJECT_ROOT", service_root)
    monkeypatch.setattr(prepare_ai_stack, "DEFAULT_MODELS", models_path)
    monkeypatch.setattr(prepare_ai_stack, "DEFAULT_TEMPLATE", template_path)
    monkeypatch.setattr(prepare_ai_stack, "DEFAULT_OUTPUT", gateway_root / "config.yaml")
    monkeypatch.setattr(prepare_ai_stack, "VLLM_TARGETS_FILE", tmp_path / "monitoring/prometheus/targets/vllm.json")
    monkeypatch.setattr(prepare_ai_stack, "check_upstreams", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["prepare_ai_stack.py", "--start"])
    return prepare_ai_stack, services


def test_start_refuses_standalone_gateway_without_stopping_it(tmp_path, monkeypatch, capsys):
    prepare_ai_stack, services = _start_workspace(tmp_path, monkeypatch)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[:3] == ["docker", "compose", "config"]:
            output = json.dumps({"name": "campus", "services": services})
        elif command[:2] == ["docker", "ps"]:
            output = "campus-litellm\n"
        else:
            pytest.fail("Preflight must not stop or start containers during an ownership conflict")
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(prepare_ai_stack.subprocess, "run", run)
    assert prepare_ai_stack.main() == 1
    assert len(calls) == 2
    assert "既有 gateway 未被停止" in capsys.readouterr().err


def test_start_bootstraps_database_and_service_key_before_the_application(tmp_path, monkeypatch):
    prepare_ai_stack, services = _start_workspace(tmp_path, monkeypatch)
    events = []

    def run(command, **kwargs):
        if command[:3] == ["docker", "compose", "config"]:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"name": "campus", "services": services}))
        if command[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(command, 0, stdout="")
        if command[1:2] == ["scripts/init-litellm-db.sh"]:
            # The DB password travels only through the environment, never argv.
            assert kwargs["env"]["LITELLM_DB_PASSWORD"] == "db-secret"
            assert "db-secret" not in " ".join(command)
            command = ["bash", *command[1:]]
        if "exec" in command:
            command = ["db tcp ready"]
        events.append(" ".join(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(prepare_ai_stack.subprocess, "run", run)
    monkeypatch.setattr(prepare_ai_stack, "wait_for_gateway", lambda base: events.append(f"ready {base}"))
    monkeypatch.setattr(
        prepare_ai_stack, "ensure_service_key",
        lambda base, master, key, models: events.append(f"key {base} {master} {key} {models}"),
    )
    assert prepare_ai_stack.main() == 0
    targets = json.loads((tmp_path / "monitoring/prometheus/targets/vllm.json").read_text())
    assert targets[0]["targets"] == ["host.docker.internal:8103"]
    assert events == [
        "docker compose up -d --wait db",
        "db tcp ready",
        "bash scripts/init-litellm-db.sh --database litellm --role litellm",
        "docker compose up -d --force-recreate litellm",
        "ready http://127.0.0.1:4100",
        "key http://127.0.0.1:4100 sk-master-secret sk-service-secret ['local']",
        "docker compose up -d --build",
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_start_writes_owner_only_config(tmp_path, monkeypatch):
    prepare_ai_stack, services = _start_workspace(tmp_path, monkeypatch)
    output = tmp_path / "vllm-service/litellm/config.yaml"
    output.write_text("stale\n")
    output.chmod(0o644)
    monkeypatch.setattr(sys, "argv", ["prepare_ai_stack.py"])

    def run(command, **kwargs):
        if command[:3] == ["docker", "compose", "config"]:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"name": "campus", "services": services}))
        if command[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(command, 0, stdout="")
        raise AssertionError(f"unexpected command {command}")

    monkeypatch.setattr(prepare_ai_stack.subprocess, "run", run)
    assert prepare_ai_stack.main() == 0
    assert "model_list" in output.read_text()
    assert output.stat().st_mode & 0o777 == 0o600


def test_external_database_is_not_created(monkeypatch, capsys):
    import prepare_ai_stack
    monkeypatch.setattr(prepare_ai_stack.subprocess, "run", lambda *a, **k: pytest.fail("must not touch Compose db"))
    prepare_ai_stack.ensure_litellm_database("postgresql://litellm:pw@192.0.2.30:5432/litellm")
    assert "略過自動建立" in capsys.readouterr().out


def test_production_config_reaches_local_engines_through_docker_host():
    from generate_litellm_config import gateway_api_base
    local = {"deployment": "local", "api_base": "http://127.0.0.1:8103/v1"}
    remote = {"deployment": "remote", "api_base": "http://127.0.0.1:8103/v1"}
    assert gateway_api_base(local, "production") == "http://host.docker.internal:8103/v1"
    assert gateway_api_base(local, "integration") == "http://127.0.0.1:8103/v1"
    assert gateway_api_base(remote, "production") == "http://127.0.0.1:8103/v1"


def test_vllm_scrape_targets_follow_the_gateway_view_and_dedupe_upstreams():
    from generate_litellm_config import vllm_scrape_targets
    models = [
        {"alias": "local-a", "deployment": "local", "api_base": "http://127.0.0.1:8103/v1"},
        {"alias": "dgx-a", "deployment": "remote", "api_base": "http://192.0.2.20:8103/v1"},
        {"alias": "dgx-b", "deployment": "remote", "api_base": "http://192.0.2.20:8103/v1"},
        {"alias": "proxied", "deployment": "remote", "api_base": "https://llm.example.edu/lab/v1"},
    ]
    groups = {tuple(g["targets"]): g["labels"] for g in vllm_scrape_targets(models)}
    assert groups[("host.docker.internal:8103",)] == {
        "__scheme__": "http", "__metrics_path__": "/metrics", "deployment": "local", "skylab_models": "local-a",
    }
    assert groups[("192.0.2.20:8103",)]["skylab_models"] == "dgx-a,dgx-b"
    assert groups[("llm.example.edu",)]["__scheme__"] == "https"
    assert groups[("llm.example.edu",)]["__metrics_path__"] == "/lab/metrics"
    assert len(groups) == 3


def test_models_json_with_a_bom_is_accepted(tmp_path):
    path = tmp_path / "models.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps([remote_model()]).encode())
    assert load_models(path)[0]["alias"] == "remote"


def test_init_env_fills_placeholders_without_touching_real_values(tmp_path):
    import prepare_ai_stack
    root_path = tmp_path / ".env"
    root_path.write_bytes(
        b"# Campus\r\nSECRET_KEY=keep-me\r\nAI_API_BASE_URL=http://host.docker.internal:4000\r\n"
        b"AI_API_API_KEY=ai-api-secret-key-change-me\r\nLITELLM_RUNTIME_BASE_URL=http://host.docker.internal:4000\r\n"
        b"# LITELLM_RUNTIME_API_KEY=\r\n"
    )
    gateway_path = tmp_path / "litellm" / ".env"  # created from the tracked template
    engine_path = tmp_path / ".env.API"
    engine_path.write_text("API_KEY=engine-secret\n")

    assert prepare_ai_stack.init_env(root_path, gateway_path, engine_path) == 0
    from dotenv import dotenv_values
    root, gateway = dotenv_values(root_path), dotenv_values(gateway_path)
    assert root["SECRET_KEY"] == "keep-me"
    assert root["AI_API_BASE_URL"] == root["LITELLM_RUNTIME_BASE_URL"] == "http://litellm:4000"
    assert root["AI_API_API_KEY"].startswith("sk-") and root["LITELLM_RUNTIME_API_KEY"] == root["AI_API_API_KEY"]
    assert b"\r\nLITELLM_RUNTIME_API_KEY=sk-" in root_path.read_bytes()  # template line reused, CRLF kept
    assert gateway["LITELLM_MASTER_KEY"].startswith("sk-")
    assert gateway["VLLM_UPSTREAM_API_KEY"] == "engine-secret"
    database = prepare_ai_stack.urlsplit(gateway["DATABASE_URL"])
    assert (database.hostname, database.port, database.username, database.path) == ("db", 5432, "litellm", "/litellm")
    assert len({gateway["LITELLM_MASTER_KEY"], gateway["LITELLM_SALT_KEY"], database.password, root["AI_API_API_KEY"]}) == 4

    before = (root_path.read_bytes(), gateway_path.read_bytes())
    assert prepare_ai_stack.init_env(root_path, gateway_path, engine_path) == 0
    assert (root_path.read_bytes(), gateway_path.read_bytes()) == before  # idempotent: salt never rotates


def test_init_env_moves_former_host_port_database_to_compose_network_and_reports_missing_upstream(tmp_path, capsys):
    import prepare_ai_stack
    root_path = tmp_path / ".env"
    root_path.write_text("AI_API_API_KEY=sk-existing\nAI_API_BASE_URL=http://litellm:4000\nLITELLM_RUNTIME_BASE_URL=http://litellm:4000\nLITELLM_RUNTIME_API_KEY=sk-existing\n")
    gateway_path = tmp_path / "gateway.env"
    gateway_path.write_text(
        "LITELLM_MASTER_KEY=sk-master\nLITELLM_SALT_KEY=salt\n"
        "DATABASE_URL=postgresql://litellm:p%40ss@127.0.0.1:5433/litellm\n"
        "VLLM_UPSTREAM_API_KEY=replace-with-the-vllm-api-key-from-.env.API\n"
    )
    assert prepare_ai_stack.init_env(root_path, gateway_path, tmp_path / "missing.env") == 1
    assert "DATABASE_URL=postgresql://litellm:p%40ss@db:5432/litellm" in gateway_path.read_text()
    assert "sk-existing" in root_path.read_text()
    out = capsys.readouterr().out
    assert "VLLM_UPSTREAM_API_KEY" in out and "p%40ss" not in out and "sk-master" not in out


@pytest.mark.parametrize("legacy_key", ["engine-secret", "sk-master"])
def test_init_env_replaces_a_legacy_service_key_that_collides_with_gateway_keys(tmp_path, capsys, legacy_key):
    import prepare_ai_stack
    root_path = tmp_path / ".env"
    # Pre-LiteLLM deployments pointed the backend at vLLM with its API_KEY.
    root_path.write_text(
        f"AI_API_BASE_URL=http://litellm:4000\nLITELLM_RUNTIME_BASE_URL=http://litellm:4000\n"
        f"AI_API_API_KEY={legacy_key}\nLITELLM_RUNTIME_API_KEY={legacy_key}\nLITELLM_SERVICE_API_KEY={legacy_key}\n"
    )
    gateway_path = tmp_path / "gateway.env"
    gateway_path.write_text(
        "LITELLM_MASTER_KEY=sk-master\nLITELLM_SALT_KEY=salt\n"
        "DATABASE_URL=postgresql://litellm:pw@db:5432/litellm\n"
        "VLLM_UPSTREAM_API_KEY=replace-with-the-vllm-api-key-from-.env.API\n"
    )
    engine_path = tmp_path / ".env.API"
    engine_path.write_text("API_KEY=engine-secret\n")

    assert prepare_ai_stack.init_env(root_path, gateway_path, engine_path) == 0
    from dotenv import dotenv_values
    root, gateway = dotenv_values(root_path), dotenv_values(gateway_path)
    service_key = root["AI_API_API_KEY"]
    assert service_key.startswith("sk-") and service_key not in {"engine-secret", "sk-master"}
    assert root["LITELLM_RUNTIME_API_KEY"] == root["LITELLM_SERVICE_API_KEY"] == service_key
    assert gateway["VLLM_UPSTREAM_API_KEY"] == "engine-secret"
    out = capsys.readouterr().out
    assert "舊部署殘留" in out and legacy_key not in out and service_key not in out

    before = (root_path.read_bytes(), gateway_path.read_bytes())
    assert prepare_ai_stack.init_env(root_path, gateway_path, engine_path) == 0
    assert (root_path.read_bytes(), gateway_path.read_bytes()) == before


def test_init_env_names_the_unwritable_file_and_writes_nothing(tmp_path, monkeypatch, capsys):
    import prepare_ai_stack
    root_path = tmp_path / ".env"
    root_path.write_text("SECRET_KEY=keep-me\n")
    gateway_path = tmp_path / "gateway.env"
    gateway_path.write_text("LITELLM_MASTER_KEY=replace-with-master\n")
    before = (root_path.read_bytes(), gateway_path.read_bytes())
    # The runner can read /opt/skylab but only the gateway file is writable.
    monkeypatch.setattr(prepare_ai_stack.os, "access", lambda path, mode: Path(path) != root_path)
    monkeypatch.setattr(sys, "argv", [
        "prepare_ai_stack.py", "--init-env", "--root-env", str(root_path),
        "--gateway-env", str(gateway_path), "--engine-env", str(tmp_path / "missing.env"),
    ])
    assert prepare_ai_stack.main() == 1
    assert (root_path.read_bytes(), gateway_path.read_bytes()) == before
    err = capsys.readouterr().err
    assert str(root_path) in err and "無法寫入" in err and "keep-me" not in err


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PermissionError(13, "Permission denied", "/opt/skylab/.env"), "沒有權限存取 /opt/skylab/.env"),
        (FileNotFoundError(2, "No such file or directory", "/opt/x"), "無法存取 /opt/x：No such file or directory"),
        (UnicodeDecodeError("utf-8", b"\xff secret", 0, 1, "invalid start byte"), "不是 UTF-8 編碼"),
    ],
)
def test_os_level_failures_explain_the_cause_without_file_contents(monkeypatch, capsys, error, expected):
    import prepare_ai_stack

    def fail(*args):
        raise error

    monkeypatch.setattr(prepare_ai_stack, "init_env", fail)
    monkeypatch.setattr(sys, "argv", ["prepare_ai_stack.py", "--init-env"])
    assert prepare_ai_stack.main() == 1
    err = capsys.readouterr().err
    assert expected in err and "secret" not in err


@pytest.mark.parametrize("update_status, expected", [(200, ["/key/update"]), (404, ["/key/update", "/key/generate"])])
def test_service_key_is_synced_or_created(monkeypatch, update_status, expected):
    import prepare_ai_stack
    calls = []

    def call(base, path, master=None, payload=None):
        calls.append((path, master, payload))
        return (update_status if path == "/key/update" else 200), {}

    monkeypatch.setattr(prepare_ai_stack, "_gateway_call", call)
    prepare_ai_stack.ensure_service_key("http://127.0.0.1:4000", "sk-master", "sk-service", ["a", "b"])
    assert [path for path, _, _ in calls] == expected
    assert all(master == "sk-master" and payload["key"] == "sk-service" and payload["models"] == ["a", "b"] for _, master, payload in calls)
    if len(calls) == 2:
        assert calls[1][2]["key_alias"] == "campus-ai-api-service"


def test_service_key_errors_do_not_echo_secrets(monkeypatch):
    import prepare_ai_stack
    monkeypatch.setattr(prepare_ai_stack, "_gateway_call", lambda *a, **k: (401, None))
    with pytest.raises(ValueError) as error:
        prepare_ai_stack.ensure_service_key("http://127.0.0.1:4000", "sk-master", "sk-service", ["a"])
    assert "sk-master" not in str(error.value) and "sk-service" not in str(error.value)


def test_gateway_wait_requires_connected_database(monkeypatch):
    import prepare_ai_stack
    responses = iter([(0, None), (200, {"db": "Not connected"}), (200, {"db": "connected"})])
    monkeypatch.setattr(prepare_ai_stack, "_gateway_call", lambda *a, **k: next(responses))
    prepare_ai_stack.wait_for_gateway("http://127.0.0.1:4000", timeout=60, interval=0)
    monkeypatch.setattr(prepare_ai_stack, "_gateway_call", lambda *a, **k: (200, {"db": "Not connected"}))
    with pytest.raises(ValueError, match="未在"):
        prepare_ai_stack.wait_for_gateway("http://127.0.0.1:4000", timeout=0, interval=0)


def test_placeholder_recognises_vllm_example_keys():
    from prepare_ai_stack import is_placeholder

    assert is_placeholder("change-me")
    assert is_placeholder("vllm-secret-key-change-me")
    assert not is_placeholder("real-secret-123")


def test_preflight_rejects_vllm_example_upstream_keys():
    root, services, models, engine = environment_fixture()
    services["litellm"]["environment"]["VLLM_UPSTREAM_API_KEY"] = "change-me"
    with pytest.raises(ValueError, match="請設定有效的 VLLM_UPSTREAM_API_KEY"):
        validate_environment(root, services, models, engine)

    root, services, models, engine = environment_fixture()
    engine["API_KEY"] = "vllm-secret-key-change-me"
    with pytest.raises(ValueError, match="請設定有效的 API_KEY"):
        validate_environment(root, services, models, engine)


def test_plan_env_updates_does_not_copy_example_engine_key():
    from prepare_ai_stack import plan_env_updates

    root_env = {
        "AI_API_API_KEY": "sk-existing",
        "LITELLM_RUNTIME_API_KEY": "sk-existing",
        "AI_API_BASE_URL": "http://litellm:4000",
        "LITELLM_RUNTIME_BASE_URL": "http://litellm:4000",
    }
    gateway_env = {
        "LITELLM_MASTER_KEY": "sk-master",
        "LITELLM_SALT_KEY": "salt",
        "DATABASE_URL": "postgresql://litellm:pw@db:5432/litellm",
        "VLLM_UPSTREAM_API_KEY": "replace-with-the-vllm-api-key-from-.env.API",
    }
    _, gateway, manual = plan_env_updates(root_env, gateway_env, {"API_KEY": "change-me"})
    assert "VLLM_UPSTREAM_API_KEY" not in gateway
    assert any("VLLM_UPSTREAM_API_KEY" in name for name in manual)


@pytest.mark.parametrize("error", [
    lambda: http.client.BadStatusLine("SSH-2.0-OpenSSH_9.6"),
    lambda: http.client.IncompleteRead(b'{"data":', 20),
])
def test_upstream_check_converts_http_protocol_errors_to_value_error(monkeypatch, error):
    import prepare_ai_stack

    class Opener:
        def open(self, request, timeout):
            raise error()

    monkeypatch.setattr(prepare_ai_stack, "build_opener", lambda *args: Opener())
    model = {**remote_model(), "api_base": "http://192.0.2.20:8103/v1"}
    with pytest.raises(ValueError, match="無法取得 /v1/models"):
        check_upstreams([model], {"REMOTE_LAB_API_KEY": "remote-secret"})


@pytest.mark.parametrize("error", [
    lambda: http.client.BadStatusLine("SSH-2.0-OpenSSH_9.6"),
    lambda: http.client.IncompleteRead(b'{"db":', 20),
])
def test_gateway_call_returns_unavailable_for_http_protocol_errors(monkeypatch, error):
    import prepare_ai_stack

    class Opener:
        def open(self, request, timeout):
            raise error()

    monkeypatch.setattr(prepare_ai_stack, "build_opener", lambda *args: Opener())
    assert prepare_ai_stack._gateway_call("http://127.0.0.1:4000", "/health/readiness") == (0, None)


def test_write_env_values_quotes_special_values_and_round_trips(tmp_path):
    from dotenv import dotenv_values
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("VLLM_UPSTREAM_API_KEY=old\nPLAIN_KEY=old\nSECRET_KEY=keep-me\n")
    _write_env_values(path, {
        "VLLM_UPSTREAM_API_KEY": "pa$word",
        "PLAIN_KEY": "sk-plain_123",
        "EXTRA_KEY": "pa word # not a comment",
    })
    values = dotenv_values(path)
    assert values["VLLM_UPSTREAM_API_KEY"] == "pa$word"
    assert values["PLAIN_KEY"] == "sk-plain_123"
    assert values["EXTRA_KEY"] == "pa word # not a comment"
    assert values["SECRET_KEY"] == "keep-me"
    text = path.read_text()
    assert "VLLM_UPSTREAM_API_KEY='pa$word'" in text
    assert "EXTRA_KEY='pa word # not a comment'" in text
    assert "PLAIN_KEY=sk-plain_123\n" in text


@pytest.mark.parametrize(
    "value",
    ["it's", "a\nb", "a\rb", "${FOO}bar", "trailing\\", "double\\\\backslash"],
)
def test_write_env_values_rejects_unrepresentable_value_without_touching_file(tmp_path, value):
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\n")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="API_KEY"):
        _write_env_values(path, {"API_KEY": value})
    assert path.read_bytes() == before


def test_write_env_values_updates_every_duplicate_assignment(tmp_path):
    from dotenv import dotenv_values
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text(
        "AI_API_API_KEY=ai-api-secret-key-change-me\nOTHER=keep\nAI_API_API_KEY=stale-old-value\n"
    )
    _write_env_values(path, {"AI_API_API_KEY": "sk-new-service"})
    assert dotenv_values(path)["AI_API_API_KEY"] == "sk-new-service"
    assert path.read_text().count("AI_API_API_KEY=sk-new-service") == 2
    assert "stale-old-value" not in path.read_text()


def test_init_env_preserves_dollar_sign_in_upstream_key(tmp_path):
    import prepare_ai_stack
    from dotenv import dotenv_values

    root_path = tmp_path / ".env"
    root_path.write_text(
        "AI_API_API_KEY=sk-existing\nAI_API_BASE_URL=http://litellm:4000\n"
        "LITELLM_RUNTIME_BASE_URL=http://litellm:4000\nLITELLM_RUNTIME_API_KEY=sk-existing\n"
    )
    gateway_path = tmp_path / "gateway.env"
    gateway_path.write_text(
        "LITELLM_MASTER_KEY=sk-master\nLITELLM_SALT_KEY=salt\n"
        "DATABASE_URL=postgresql://litellm:pw@db:5432/litellm\n"
        "VLLM_UPSTREAM_API_KEY=replace-with-the-vllm-api-key-from-.env.API\n"
    )
    engine_path = tmp_path / ".env.API"
    engine_path.write_text("API_KEY=pa$word\n")

    assert prepare_ai_stack.init_env(root_path, gateway_path, engine_path) == 0
    assert dotenv_values(gateway_path)["VLLM_UPSTREAM_API_KEY"] == "pa$word"
    assert "VLLM_UPSTREAM_API_KEY='pa$word'" in gateway_path.read_text()


def test_init_env_updates_last_duplicate_service_key(tmp_path):
    import prepare_ai_stack
    from dotenv import dotenv_values

    root_path = tmp_path / ".env"
    root_path.write_text(
        "AI_API_BASE_URL=http://litellm:4000\nLITELLM_RUNTIME_BASE_URL=http://litellm:4000\n"
        "AI_API_API_KEY=ai-api-secret-key-change-me\nLITELLM_RUNTIME_API_KEY=sk-old\n"
        "AI_API_API_KEY=stale-old-value\n"
    )
    gateway_path = tmp_path / "gateway.env"
    gateway_path.write_text(
        "LITELLM_MASTER_KEY=sk-master\nLITELLM_SALT_KEY=salt\n"
        "DATABASE_URL=postgresql://litellm:pw@db:5432/litellm\n"
        "VLLM_UPSTREAM_API_KEY=engine-secret\n"
    )
    engine_path = tmp_path / ".env.API"
    engine_path.write_text("API_KEY=engine-secret\n")

    assert prepare_ai_stack.init_env(root_path, gateway_path, engine_path) == 0
    root = dotenv_values(root_path)
    assert root["AI_API_API_KEY"].startswith("sk-")
    assert root["AI_API_API_KEY"] != "stale-old-value"
    assert root["LITELLM_RUNTIME_API_KEY"] == root["AI_API_API_KEY"]
    assert "stale-old-value" not in root_path.read_text()


@pytest.mark.parametrize("failure", ["replace", "fsync"])
def test_write_env_values_failure_keeps_original_file_and_cleans_temp(tmp_path, monkeypatch, failure):
    import prepare_ai_stack
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\nAI_API_API_KEY=old\n")
    before = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("write failed")

    if failure == "replace":
        monkeypatch.setattr(prepare_ai_stack.os, "replace", fail)
    else:
        monkeypatch.setattr(prepare_ai_stack.os, "fsync", fail)
    with pytest.raises(OSError, match="write failed"):
        _write_env_values(path, {"AI_API_API_KEY": "sk-new-service"})
    assert path.read_bytes() == before
    assert [entry.name for entry in tmp_path.iterdir()] == [".env"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_write_env_values_preserves_file_mode(tmp_path):
    import stat as stat_module

    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\n")
    path.chmod(0o640)
    _write_env_values(path, {"NEW_KEY": "value"})
    assert stat_module.S_IMODE(path.stat().st_mode) == 0o640
    assert "NEW_KEY=value" in path.read_text()


def test_init_env_rejects_unrepresentable_upstream_key_before_writing_either_file(tmp_path):
    import prepare_ai_stack

    root_path = tmp_path / ".env"
    root_path.write_text(
        "AI_API_API_KEY=sk-existing\nAI_API_BASE_URL=http://127.0.0.1:4000\n"
        "LITELLM_RUNTIME_BASE_URL=http://litellm:4000\nLITELLM_RUNTIME_API_KEY=sk-existing\n"
    )
    gateway_path = tmp_path / "gateway.env"
    gateway_path.write_text(
        "LITELLM_MASTER_KEY=sk-master\nLITELLM_SALT_KEY=salt\n"
        "DATABASE_URL=postgresql://litellm:pw@db:5432/litellm\n"
        "VLLM_UPSTREAM_API_KEY=replace-with-the-vllm-api-key-from-.env.API\n"
    )
    engine_path = tmp_path / ".env.API"
    engine_path.write_text("API_KEY=it's\n")
    before = (root_path.read_bytes(), gateway_path.read_bytes())

    with pytest.raises(ValueError, match="VLLM_UPSTREAM_API_KEY"):
        prepare_ai_stack.init_env(root_path, gateway_path, engine_path)

    # The root file also needed an update, but the gateway value cannot be
    # represented safely, so neither file may be touched.
    assert (root_path.read_bytes(), gateway_path.read_bytes()) == before


def test_write_env_values_backs_up_and_updates_when_directory_is_unwritable(
    tmp_path, monkeypatch, capsys
):
    import prepare_ai_stack
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\nAI_API_API_KEY=old\n")
    before = path.read_bytes()

    def access(target, mode):
        # The file itself is writable, but its directory is not.
        return not Path(target).is_dir()

    monkeypatch.setattr(prepare_ai_stack.os, "access", access)
    _write_env_values(path, {"AI_API_API_KEY": "sk-new-service"})

    assert "AI_API_API_KEY=sk-new-service" in path.read_text()
    assert "SECRET_KEY=keep-me" in path.read_text()
    out = capsys.readouterr().out
    import re

    match = re.search(r"已先備份 .*? 至 ([^\s（]+)", out)
    assert match, out
    backup_path = Path(match.group(1))
    assert backup_path.read_bytes() == before
    if os.name != "nt":
        import stat as stat_module

        assert stat_module.S_IMODE(backup_path.stat().st_mode) == 0o600


def test_write_env_values_in_place_failure_names_the_backup(tmp_path, monkeypatch):
    import prepare_ai_stack
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\nAI_API_API_KEY=old\n")
    before = path.read_bytes()
    monkeypatch.setattr(
        prepare_ai_stack.os, "access", lambda target, mode: not Path(target).is_dir()
    )

    def fail_in_place(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(prepare_ai_stack, "_write_in_place", fail_in_place)
    with pytest.raises(ValueError) as error:
        _write_env_values(path, {"AI_API_API_KEY": "sk-new-service"})
    assert "已備份至" in str(error.value) and "disk full" in str(error.value)
    assert path.read_bytes() == before


def test_write_env_values_warns_when_chown_fails_without_printing_values(
    tmp_path, monkeypatch, capsys
):
    import getpass

    import prepare_ai_stack
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\nAI_API_API_KEY=old\n")

    def fail_chown(*args, **kwargs):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(prepare_ai_stack.os, "chown", fail_chown, raising=False)
    _write_env_values(path, {"AI_API_API_KEY": "sk-new-service"})

    assert "AI_API_API_KEY=sk-new-service" in path.read_text()
    out = capsys.readouterr().out
    assert "擁有者" in out
    assert str(path) in out
    assert getpass.getuser() in out
    assert "sk-new-service" not in out
    assert "keep-me" not in out


def test_write_env_values_tries_owner_and_group_separately(
    tmp_path, monkeypatch, capsys
):
    import prepare_ai_stack
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\nAI_API_API_KEY=old\n")
    original = path.stat()
    calls = []

    def fake_chown(target, uid, gid):
        calls.append((uid, gid))
        if uid != -1:
            raise PermissionError("operation not permitted")

    monkeypatch.setattr(prepare_ai_stack.os, "chown", fake_chown, raising=False)
    _write_env_values(path, {"AI_API_API_KEY": "sk-new-service"})

    assert "AI_API_API_KEY=sk-new-service" in path.read_text()
    # 擁有者改不了時，群組仍要另外嘗試還原，不能因為一次 chown 失敗就放棄。
    assert calls == [(original.st_uid, -1), (-1, original.st_gid)]
    assert "擁有者" in capsys.readouterr().out


def test_write_env_values_backup_message_reminds_to_delete_after_confirming(
    tmp_path, monkeypatch, capsys
):
    import re
    import tempfile

    import prepare_ai_stack
    from prepare_ai_stack import _write_env_values

    path = tmp_path / ".env"
    path.write_text("SECRET_KEY=keep-me\nAI_API_API_KEY=old\n")

    backup_dir = tmp_path / "system temp"
    backup_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(backup_dir))

    def access(target, mode):
        # The file itself is writable, but its directory is not.
        return not Path(target).is_dir()

    monkeypatch.setattr(prepare_ai_stack.os, "access", access)
    _write_env_values(path, {"AI_API_API_KEY": "sk-new-service"})

    assert "AI_API_API_KEY=sk-new-service" in path.read_text()
    out = capsys.readouterr().out
    assert "確認" in out and "刪除" in out
    match = re.search(r"備份 (.+?) 含有原設定內容", out)
    assert match, out
    backup_path = Path(match.group(1))
    assert backup_path.exists()
    assert backup_path.parent == backup_dir


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_write_env_values_follows_symlink_and_preserves_it(tmp_path):
    from prepare_ai_stack import _write_env_values

    real_path = tmp_path / "real.env"
    real_path.write_text("SECRET_KEY=keep-me\nAI_API_API_KEY=old\n")
    link_path = tmp_path / ".env"
    link_path.symlink_to(real_path)

    _write_env_values(link_path, {"AI_API_API_KEY": "sk-new-service"})

    assert link_path.is_symlink()
    assert "AI_API_API_KEY=sk-new-service" in real_path.read_text()
    assert link_path.read_text() == real_path.read_text()


def test_compose_dollar_escaping_is_undone_recursively():
    from prepare_ai_stack import _unescape_compose_dollars

    result = _unescape_compose_dollars({
        "services": {
            "litellm": {
                "environment": {
                    "DATABASE_URL": "postgresql://litellm:p$$ss@db:5432/litellm",
                    "VLLM_UPSTREAM_API_KEY": "up$$stream",
                    "NESTED": ["a$$b", 42, None, True],
                }
            }
        }
    })
    environment = result["services"]["litellm"]["environment"]
    assert environment["DATABASE_URL"] == "postgresql://litellm:p$ss@db:5432/litellm"
    assert environment["VLLM_UPSTREAM_API_KEY"] == "up$stream"
    assert environment["NESTED"] == ["a$b", 42, None, True]


def test_start_uses_single_dollar_database_password_from_compose_config(tmp_path, monkeypatch):
    prepare_ai_stack, services = _start_workspace(tmp_path, monkeypatch)
    services["litellm"]["environment"]["DATABASE_URL"] = (
        "postgresql://litellm:p$$ss@db:5432/litellm"
    )
    passwords = []

    def run(command, **kwargs):
        if command[:3] == ["docker", "compose", "config"]:
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps({"name": "campus", "services": services})
            )
        if command[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(command, 0, stdout="")
        if command[1:2] == ["scripts/init-litellm-db.sh"]:
            passwords.append(kwargs["env"]["LITELLM_DB_PASSWORD"])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(prepare_ai_stack.subprocess, "run", run)
    monkeypatch.setattr(prepare_ai_stack, "wait_for_gateway", lambda base: None)
    monkeypatch.setattr(
        prepare_ai_stack, "ensure_service_key", lambda *args: None
    )
    assert prepare_ai_stack.main() == 0
    assert passwords == ["p$ss"]
