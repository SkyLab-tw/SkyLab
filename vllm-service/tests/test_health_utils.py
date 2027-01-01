"""啟動前 GPU 檢查必須讀整張卡的實際用量，而不是 launcher 自己的配置。"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

from utils import health_utils

_GIB = 1024 ** 3


def _fake_psutil() -> ModuleType:
    module = ModuleType("psutil")
    module.cpu_percent = lambda interval=None: 10.0
    module.virtual_memory = lambda: SimpleNamespace(percent=20.0, available=64 * _GIB)
    module.disk_usage = lambda path: SimpleNamespace(percent=30.0)
    return module


def _fake_pynvml(calls: list[str]) -> ModuleType:
    module = ModuleType("pynvml")
    module.nvmlInit = lambda: calls.append("init")
    module.nvmlShutdown = lambda: calls.append("shutdown")
    module.nvmlDeviceGetCount = lambda: 1
    module.nvmlDeviceGetHandleByIndex = lambda index: f"gpu{index}"
    module.nvmlDeviceGetMemoryInfo = lambda handle: SimpleNamespace(used=78 * _GIB, total=80 * _GIB)
    module.nvmlDeviceGetUtilizationRates = lambda handle: SimpleNamespace(gpu=87)
    return module


def _torch_must_not_be_used() -> ModuleType:
    module = ModuleType("torch")

    def fail(*args, **kwargs):
        raise AssertionError("NVML 可用時不應透過 torch 建立 CUDA context")

    module.cuda = SimpleNamespace(
        is_available=fail, device_count=fail, memory_allocated=fail, mem_get_info=fail
    )
    return module


def test_gpu_memory_comes_from_nvml_device_totals(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil())
    monkeypatch.setitem(sys.modules, "pynvml", _fake_pynvml(calls))
    monkeypatch.setitem(sys.modules, "torch", _torch_must_not_be_used())

    health = health_utils.check_system_health()

    assert health.gpu_count == 1
    assert health.gpu_memory_used_gb == [78.0]
    assert health.gpu_memory_total_gb == [80.0]
    assert health.gpu_utilization == [87.0]
    assert health.gpu_memory_used_unknown == [False]
    assert health.gpu_utilization_unknown == [False]
    assert any("GPU 0 記憶體使用率過高" in warning for warning in health.get_warnings())
    assert calls == ["init", "shutdown"]


def test_falls_back_to_torch_totals_when_nvml_is_missing(monkeypatch, capsys) -> None:
    broken_nvml = ModuleType("pynvml")

    def init_fails() -> None:
        raise RuntimeError("NVML Shared Library Not Found")

    broken_nvml.nvmlInit = init_fails
    torch = ModuleType("torch")
    torch.cuda = SimpleNamespace(
        is_available=lambda: True,
        device_count=lambda: 2,
        get_device_properties=lambda index: SimpleNamespace(total_memory=48 * _GIB),
    )
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil())
    monkeypatch.setitem(sys.modules, "pynvml", broken_nvml)
    monkeypatch.setitem(sys.modules, "torch", torch)

    health = health_utils.check_system_health()

    assert health.gpu_count == 2
    assert health.gpu_memory_total_gb == [48.0, 48.0]
    # 佔位 0.0 不代表真的沒用量：旗標要標示未知，警告也要說出來。
    assert health.gpu_memory_used_gb == [0.0, 0.0]
    assert health.gpu_memory_used_unknown == [True, True]
    assert health.gpu_utilization_unknown == [True, True]
    assert any(
        "GPU 0 記憶體已用量未知（NVML 不可用）" in warning
        for warning in health.get_warnings()
    )
    assert health.is_healthy()
    assert "NVML Shared Library Not Found" in capsys.readouterr().err


def _torch_totals() -> ModuleType:
    torch = ModuleType("torch")
    torch.cuda = SimpleNamespace(
        is_available=lambda: True,
        device_count=lambda: 1,
        get_device_properties=lambda index: SimpleNamespace(total_memory=80 * _GIB),
    )
    return torch


def test_nvml_memory_read_failure_falls_back_and_logs(monkeypatch, capsys) -> None:
    nvml = ModuleType("pynvml")
    nvml.nvmlInit = lambda: None
    nvml.nvmlShutdown = lambda: None
    nvml.nvmlDeviceGetCount = lambda: 1
    nvml.nvmlDeviceGetHandleByIndex = lambda index: f"gpu{index}"

    def memory_fails(handle) -> None:
        raise RuntimeError("GPU is experiencing an uncorrectable issue")

    nvml.nvmlDeviceGetMemoryInfo = memory_fails
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil())
    monkeypatch.setitem(sys.modules, "pynvml", nvml)
    monkeypatch.setitem(sys.modules, "torch", _torch_totals())

    health = health_utils.check_system_health()

    assert health.gpu_count == 1
    assert health.gpu_memory_total_gb == [80.0]
    assert health.gpu_memory_used_unknown == [True]
    assert "uncorrectable issue" in capsys.readouterr().err


def test_nvml_utilization_failure_marks_only_utilization_unknown(monkeypatch) -> None:
    nvml = _fake_pynvml([])

    def utilization_fails(handle) -> None:
        raise RuntimeError("unsupported")

    nvml.nvmlDeviceGetUtilizationRates = utilization_fails
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil())
    monkeypatch.setitem(sys.modules, "pynvml", nvml)
    monkeypatch.setitem(sys.modules, "torch", _torch_must_not_be_used())

    health = health_utils.check_system_health()

    assert health.gpu_memory_used_gb == [78.0]
    assert health.gpu_memory_used_unknown == [False]
    assert health.gpu_utilization == [0.0]
    assert health.gpu_utilization_unknown == [True]


def test_unknown_used_does_not_count_as_healthy_or_high_usage() -> None:
    health = health_utils.SystemHealth(
        cpu_percent=10.0,
        memory_percent=20.0,
        memory_available_gb=64.0,
        disk_usage_percent=30.0,
        gpu_count=1,
        gpu_memory_used_gb=[0.0],
        gpu_memory_total_gb=[80.0],
        gpu_utilization=[0.0],
        gpu_memory_used_unknown=[True],
        gpu_utilization_unknown=[True],
    )

    assert health.is_healthy()
    assert health.get_warnings() == ["GPU 0 記憶體已用量未知（NVML 不可用）"]


def test_torch_failure_logs_and_returns_no_gpu(monkeypatch, capsys) -> None:
    broken_nvml = ModuleType("pynvml")
    broken_nvml.nvmlInit = lambda: (_ for _ in ()).throw(RuntimeError("no NVML"))
    torch = ModuleType("torch")

    def torch_fails() -> bool:
        raise RuntimeError("torch CUDA 不可用")

    torch.cuda = SimpleNamespace(is_available=torch_fails)
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil())
    monkeypatch.setitem(sys.modules, "pynvml", broken_nvml)
    monkeypatch.setitem(sys.modules, "torch", torch)

    health = health_utils.check_system_health()

    assert health.gpu_count == 0
    assert health.gpu_memory_used_gb == []
    assert "torch CUDA 不可用" in capsys.readouterr().err
