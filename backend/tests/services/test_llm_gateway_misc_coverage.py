"""llm_gateway 套件入口、usage_writer 與 ai_usage_export 的補強測試。"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models import AIAPIUsage
from app.services import llm_gateway
from app.services.llm_gateway import ai_usage_export, usage_writer


def test_package_lazy_attribute_lookup() -> None:
    # 直接呼叫 __getattr__：子模組一旦載入就會成為套件屬性，
    # 經屬性存取不會經過延遲載入表，驗不到 _MODULES 是否正確。
    for name in llm_gateway.__all__:
        module = llm_gateway.__getattr__(name)
        assert module.__name__ == f"app.services.llm_gateway.{name}"
    with pytest.raises(AttributeError):
        llm_gateway.__getattr__("not_a_module")


# ---- usage_writer ------------------------------------------------------


@pytest.fixture
def isolated_writer(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(usage_writer, "_writer", None)
    yield
    writer = usage_writer._writer
    if writer is not None:
        writer.executor.shutdown(wait=True)


async def test_write_usage_returns_false_when_writer_closed(
    isolated_writer: None,
) -> None:
    writer = usage_writer.get_usage_writer()
    writer.closed = True

    assert await usage_writer.write_usage(lambda: True, source="api_key") is False


def _write_count(source: str, result: str) -> float:
    from app.core import metrics

    return float(
        metrics.AI_USAGE_WRITES.labels(source=source, result=result)._value.get()
    )


async def test_write_usage_counts_persisted_by_count(isolated_writer: None) -> None:
    before = _write_count("api_key", "persisted")

    assert await usage_writer.write_usage(lambda: True, source="api_key", count=5)
    assert _write_count("api_key", "persisted") == before + 5


async def test_write_usage_counts_false_result_as_failed_by_count(
    isolated_writer: None,
) -> None:
    before = _write_count("api_key", "failed")

    assert await usage_writer.write_usage(lambda: False, source="api_key", count=4)
    assert _write_count("api_key", "failed") == before + 4


async def test_write_usage_counts_exception_as_failed_by_count(
    isolated_writer: None,
) -> None:
    def fail() -> bool:
        raise RuntimeError("simulated write failure")

    before = _write_count("api_key", "failed")

    assert await usage_writer.write_usage(fail, source="api_key", count=3)
    assert _write_count("api_key", "failed") == before + 3


async def test_write_usage_rejection_counts_dropped_by_count(
    isolated_writer: None,
) -> None:
    writer = usage_writer.get_usage_writer()
    writer.closed = True
    before = _write_count("api_key", "dropped")

    assert (
        await usage_writer.write_usage(lambda: True, source="api_key", count=7) is False
    )
    assert _write_count("api_key", "dropped") == before + 7


# ---- ai_usage_export ---------------------------------------------------


def test_bool_text_handles_none() -> None:
    assert ai_usage_export._bool_text(None) == ""
    assert ai_usage_export._bool_text(True) == "true"
    assert ai_usage_export._bool_text(False) == "false"


def test_count_rows_applies_every_filter() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    user_id = uuid.uuid4()
    now = datetime.now(UTC)
    try:
        with Session(engine) as session:
            base = {
                "user_id": user_id,
                "source": "platform",
                "call_type": "chat",
                "status": "success",
                "created_at": now - timedelta(minutes=1),
            }
            for model_name in ("m1", "m2"):
                session.add(AIAPIUsage(**base, model_name=model_name))
            # 每筆不符的列只差一個篩選欄位（model_name 都是 m1），
            # 漏套任何一個條件都會讓下面的計數多算這筆。
            for overrides in (
                {"user_id": uuid.uuid4()},
                # api_key 來源的列依資料表約束必須帶憑證 id
                {"source": "api_key", "credential_id": uuid.uuid4()},
                {"status": "error"},
                {"call_type": "completion"},
                {"created_at": now - timedelta(hours=2)},
                {"created_at": now + timedelta(minutes=1)},
            ):
                session.add(AIAPIUsage(**{**base, "model_name": "m1", **overrides}))
            session.commit()

            common = {
                "session": session,
                "start_date": now - timedelta(hours=1),
                "end_date": now,
                "source": "platform",
                "status": "success",
                "call_type": "chat",
                "user_id": user_id,
            }
            assert ai_usage_export.count_rows(model_name="m1", **common) == 1
            assert ai_usage_export.count_rows(model_name=None, **common) == 2
    finally:
        engine.dispose()


def test_count_rows_failed_includes_cancelled_and_error() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    user_id = uuid.uuid4()
    now = datetime.now(UTC)
    try:
        with Session(engine) as session:
            for status in ("success", "error", "cancelled"):
                session.add(
                    AIAPIUsage(
                        user_id=user_id,
                        source="platform",
                        call_type="chat",
                        status=status,
                        model_name="m1",
                        created_at=now - timedelta(minutes=1),
                    )
                )
            session.commit()

            common = {
                "session": session,
                "start_date": now - timedelta(hours=1),
                "end_date": now,
                "source": "platform",
                "call_type": "chat",
                "user_id": user_id,
            }
            assert (
                ai_usage_export.count_rows(status="failed", model_name=None, **common)
                == 2
            )
            assert (
                ai_usage_export.count_rows(status="success", model_name=None, **common)
                == 1
            )
            assert (
                ai_usage_export.count_rows(status="error", model_name=None, **common)
                == 1
            )
    finally:
        engine.dispose()
