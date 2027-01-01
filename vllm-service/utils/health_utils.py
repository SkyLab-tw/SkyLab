"""
健康檢查工具 - 系統資源和模型狀態監控
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SystemHealth:
    """系統健康狀態。

    ``gpu_memory_used_unknown``／``gpu_utilization_unknown`` 為 True 時，
    對應的 ``gpu_memory_used_gb``／``gpu_utilization`` 數值只是佔位（0.0），
    代表 NVML 讀不到、無法得知實際用量，不可當成真的 0 使用。呼叫端
    計算可用量或格式化顯示前要先檢查旗標。
    """
    cpu_percent: float
    memory_percent: float
    memory_available_gb: float
    disk_usage_percent: float
    gpu_count: int
    gpu_memory_used_gb: list[float]
    gpu_memory_total_gb: list[float]
    gpu_utilization: list[float]
    gpu_memory_used_unknown: list[bool] = field(default_factory=list)
    gpu_utilization_unknown: list[bool] = field(default_factory=list)

    def is_healthy(self) -> bool:
        """判斷系統是否健康"""
        # CPU 使用率不應持續超過 95%
        if self.cpu_percent > 95:
            return False
        
        # 記憶體使用率不應超過 95%
        if self.memory_percent > 95:
            return False
        
        # 可用記憶體至少 1GB
        if self.memory_available_gb < 1.0:
            return False
        
        # 磁碟使用率不應超過 95%
        if self.disk_usage_percent > 95:
            return False
        
        # 所有 GPU 記憶體使用率不應超過 98%（已用量未知時不以佔位 0 判斷）
        for i, (used, total) in enumerate(
            zip(self.gpu_memory_used_gb, self.gpu_memory_total_gb)
        ):
            if i < len(self.gpu_memory_used_unknown) and self.gpu_memory_used_unknown[i]:
                continue
            if total > 0 and (used / total) > 0.98:
                return False

        return True
    
    def get_warnings(self) -> list[str]:
        """獲取健康警告"""
        warnings = []
        
        if self.cpu_percent > 90:
            warnings.append(f"CPU 使用率過高: {self.cpu_percent:.1f}%")
        
        if self.memory_percent > 90:
            warnings.append(f"記憶體使用率過高: {self.memory_percent:.1f}%")
        
        if self.memory_available_gb < 2.0:
            warnings.append(f"可用記憶體過低: {self.memory_available_gb:.1f} GB")
        
        if self.disk_usage_percent > 90:
            warnings.append(f"磁碟使用率過高: {self.disk_usage_percent:.1f}%")
        
        for i, (used, total) in enumerate(zip(self.gpu_memory_used_gb, self.gpu_memory_total_gb)):
            if i < len(self.gpu_memory_used_unknown) and self.gpu_memory_used_unknown[i]:
                warnings.append(f"GPU {i} 記憶體已用量未知（NVML 不可用）")
                continue
            if total > 0:
                usage_percent = (used / total) * 100
                if usage_percent > 95:
                    warnings.append(f"GPU {i} 記憶體使用率過高: {usage_percent:.1f}%")

        return warnings


_GIB = 1024 ** 3


def _warn_gpu_stats_fallback(message: str) -> None:
    """退路時以 WARNING 記下原因，不可無聲退回。"""
    from utils.logging_utils import get_logger

    get_logger("Health").warning(message)


def _collect_gpu_stats() -> tuple[
    int,
    list[float],
    list[float],
    list[float],
    list[bool],
    list[bool],
]:
    """回傳 (GPU 數, 已用 GB, 總量 GB, 使用率 %, 已用量未知, 使用率未知)。

    優先用 NVML：它讀的是驅動層的整卡用量（含其他 vLLM 實例或工作），
    而且不會在 launcher 建立 CUDA context。torch.cuda.memory_allocated 只算
    本程序的配置（launcher 永遠是 0），torch.cuda.mem_get_info 則會在每張卡
    建立 CUDA context、長期佔用數百 MB 顯存，兩者都不適合這裡。
    NVML 不可用時退回 torch 只取卡數與總量；已用量與使用率未知時，
    對應的旗標為 True，數值只是 0.0 佔位，不代表真的沒用量。
    """
    try:
        import pynvml

        pynvml.nvmlInit()
    except Exception as exc:
        _warn_gpu_stats_fallback(f"NVML 初始化失敗，退回 torch 讀取 GPU 資訊: {exc}")
        return _collect_gpu_stats_from_torch()

    used_gb: list[float] = []
    total_gb: list[float] = []
    utilization: list[float] = []
    used_unknown: list[bool] = []
    utilization_unknown: list[bool] = []
    try:
        count = pynvml.nvmlDeviceGetCount()
        for i in range(count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(i)
            memory = pynvml.nvmlDeviceGetMemoryInfo(handle)
            used_gb.append(memory.used / _GIB)
            total_gb.append(memory.total / _GIB)
            used_unknown.append(False)
            try:
                utilization.append(float(pynvml.nvmlDeviceGetUtilizationRates(handle).gpu))
                utilization_unknown.append(False)
            except Exception as util_exc:
                _warn_gpu_stats_fallback(
                    f"NVML 讀取 GPU {i} 使用率失敗，標記為未知: {util_exc}"
                )
                utilization.append(0.0)
                utilization_unknown.append(True)
    except Exception as exc:
        _warn_gpu_stats_fallback(f"NVML 讀取 GPU 資訊失敗，退回 torch 讀取 GPU 資訊: {exc}")
        return _collect_gpu_stats_from_torch()
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass  # 關閉 NVML 失敗不影響已讀到的數據
    return count, used_gb, total_gb, utilization, used_unknown, utilization_unknown


def _collect_gpu_stats_from_torch() -> tuple[
    int,
    list[float],
    list[float],
    list[float],
    list[bool],
    list[bool],
]:
    """NVML 不可用時的退路：只有卡數與總顯存可信，已用量與使用率未知。"""
    try:
        import torch

        if not torch.cuda.is_available():
            return 0, [], [], [], [], []
        count = torch.cuda.device_count()
        total_gb = [
            torch.cuda.get_device_properties(i).total_memory / _GIB for i in range(count)
        ]
    except Exception as exc:
        _warn_gpu_stats_fallback(f"以 torch 讀取 GPU 資訊失敗: {exc}")
        return 0, [], [], [], [], []
    return (
        count,
        [0.0] * count,
        total_gb,
        [0.0] * count,
        [True] * count,
        [True] * count,
    )


def check_system_health() -> SystemHealth:
    """檢查系統健康狀態"""
    import psutil
    
    # CPU 和記憶體
    cpu_percent = psutil.cpu_percent(interval=1)
    mem = psutil.virtual_memory()
    memory_percent = mem.percent
    memory_available_gb = mem.available / (1024 ** 3)
    
    # 磁碟
    disk = psutil.disk_usage('/')
    disk_usage_percent = disk.percent
    
    (
        gpu_count,
        gpu_memory_used_gb,
        gpu_memory_total_gb,
        gpu_utilization,
        gpu_memory_used_unknown,
        gpu_utilization_unknown,
    ) = _collect_gpu_stats()

    return SystemHealth(
        cpu_percent=cpu_percent,
        memory_percent=memory_percent,
        memory_available_gb=memory_available_gb,
        disk_usage_percent=disk_usage_percent,
        gpu_count=gpu_count,
        gpu_memory_used_gb=gpu_memory_used_gb,
        gpu_memory_total_gb=gpu_memory_total_gb,
        gpu_utilization=gpu_utilization,
        gpu_memory_used_unknown=gpu_memory_used_unknown,
        gpu_utilization_unknown=gpu_utilization_unknown,
    )


# ============================================================
# 測試
# ============================================================

if __name__ == "__main__":
    from utils.logging_utils import get_logger
    
    logger = get_logger("Health")
    
    logger.section("系統健康檢查")
    
    # 檢查系統健康
    health = check_system_health()
    
    logger.info(f"CPU 使用率: {health.cpu_percent:.1f}%")
    logger.info(f"記憶體使用率: {health.memory_percent:.1f}%")
    logger.info(f"可用記憶體: {health.memory_available_gb:.1f} GB")
    logger.info(f"磁碟使用率: {health.disk_usage_percent:.1f}%")
    
    if health.gpu_count > 0:
        logger.info(f"GPU 數量: {health.gpu_count}")
        for i in range(health.gpu_count):
            total = health.gpu_memory_total_gb[i]
            if i < len(health.gpu_memory_used_unknown) and health.gpu_memory_used_unknown[i]:
                used_text = "已用量未知（NVML 不可用）"
            else:
                used_text = f"{health.gpu_memory_used_gb[i]:.1f}/{total:.1f} GB"
            if i < len(health.gpu_utilization_unknown) and health.gpu_utilization_unknown[i]:
                util_text = "使用率未知"
            else:
                util_text = f"{health.gpu_utilization[i]:.1f}% 使用率"
            logger.info(f"  GPU {i}: {used_text} ({util_text})")
    
    # 檢查健康狀態
    if health.is_healthy():
        logger.success("系統健康狀態良好")
    else:
        logger.warning("系統健康狀態異常")
        for warning in health.get_warnings():
            logger.warning(f"  - {warning}")

