"""worker 與本機 fallback 必須載入同一份任務模組清單。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.infrastructure.queue import modules, registry
from app.services.resource import backup_service, deletion_service, reset_service
from app.services.scheduling import provision_pool
from app.services.template import clone_service, template_service
from app.services.vm import batch_provision_service


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


# 用各 service 的 TASK_* 常數組成，避免清單與註冊用的常數分岔；
# 漏列或改名都會讓下面的相等比對失敗。
EXPECTED_TASK_TYPES = {
    "queue.ping",
    template_service.TASK_CONVERT,
    template_service.TASK_DELETE,
    template_service.TASK_UPDATE_CLONE,
    template_service.TASK_UPDATE_CONVERT,
    template_service.TASK_UPDATE_CANCEL,
    clone_service.TASK_CLONE,
    reset_service.TASK_RESET,
    deletion_service.TASK_DELETE,
    backup_service.TASK_BACKUP,
    backup_service.TASK_RESTORE,
    batch_provision_service.TASK_RUN_BATCH_JOB,
    provision_pool.TASK_PROVISION,
}


def _modules_defining_queue_tasks() -> set[str]:
    """掃描 ``app/`` 下所有以 ``@queue_task`` 裝飾函式的模組（不 import，只讀來源）。"""
    app_root = Path(__file__).resolve().parents[2] / "app"
    found: set[str] = set()
    for path in app_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                func = (
                    decorator.func if isinstance(decorator, ast.Call) else decorator
                )
                if isinstance(func, ast.Name) and func.id == "queue_task":
                    found.add(
                        "app."
                        + ".".join(path.relative_to(app_root).with_suffix("").parts)
                    )
                    break
    return found


def test_import_task_modules_registers_every_queue_task() -> None:
    modules.import_task_modules()

    assert set(registry._registry) == EXPECTED_TASK_TYPES


def test_every_queue_task_module_is_listed_in_task_modules() -> None:
    assert _modules_defining_queue_tasks() == set(modules.TASK_MODULES)


def test_import_task_modules_is_idempotent() -> None:
    modules.import_task_modules()
    before = dict(registry._registry)

    modules.import_task_modules()  # 第二次不得因重複註冊而拋錯

    assert registry._registry == before


def test_worker_settings_expose_all_registered_functions() -> None:
    from app.infrastructure.queue.worker import WorkerSettings

    names = {fn.name for fn in WorkerSettings.functions}
    assert names == EXPECTED_TASK_TYPES


def test_worker_on_startup_enlarges_default_executor() -> None:
    """預設執行緒池要比 max_jobs 大，否則心跳與狀態寫入會餓死。"""
    import asyncio

    from app.infrastructure.queue.worker import WorkerSettings

    async def main() -> None:
        ctx: dict[str, object] = {}
        await WorkerSettings.on_startup(ctx)
        executor = ctx["thread_pool_executor"]
        assert executor._max_workers == WorkerSettings.max_jobs + 4  # type: ignore[attr-defined]
        assert asyncio.get_running_loop()._default_executor is executor  # type: ignore[attr-defined]
        assert await asyncio.to_thread(lambda: 42) == 42
        await WorkerSettings.on_shutdown(ctx)
        assert "thread_pool_executor" not in ctx

    asyncio.run(main())


class _FakeRedisPool:
    """只實作 on_startup 清理殘留 key 需要的 scan_iter／delete。"""

    def __init__(self, keys: list[str]) -> None:
        self.keys = list(keys)
        self.deleted: list[list[str]] = []

    async def scan_iter(self, *, match: str | None = None):  # type: ignore[no-untyped-def]
        assert match == "arq:in-progress:*"
        for key in self.keys:
            yield key

    async def delete(self, *keys: str) -> int:
        self.deleted.append(list(keys))
        return len(keys)


def test_worker_on_startup_clears_stale_in_progress_keys() -> None:
    """硬殺留下的 in-progress key 要在啟動時清掉，佇列裡的 job 才能接手。"""
    import asyncio

    from app.infrastructure.queue.worker import WorkerSettings

    async def main() -> None:
        pool = _FakeRedisPool(
            ["arq:in-progress:vm_request:abc", "arq:in-progress:batch:1"]
        )
        ctx: dict[str, object] = {"redis": pool}
        await WorkerSettings.on_startup(ctx)
        try:
            assert pool.deleted == [
                ["arq:in-progress:vm_request:abc", "arq:in-progress:batch:1"]
            ]
        finally:
            await WorkerSettings.on_shutdown(ctx)

    asyncio.run(main())


def test_worker_on_startup_without_stale_keys_does_not_delete() -> None:
    import asyncio

    from app.infrastructure.queue.worker import WorkerSettings

    async def main() -> None:
        pool = _FakeRedisPool([])
        ctx: dict[str, object] = {"redis": pool}
        await WorkerSettings.on_startup(ctx)
        try:
            assert pool.deleted == []
        finally:
            await WorkerSettings.on_shutdown(ctx)

    asyncio.run(main())
