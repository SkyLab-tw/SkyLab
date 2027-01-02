"""PyO3 基準保護網：Python 參考實作的 CPU 時間必須可量測。"""

import pytest

from tests.native import benchmarks


def test_baseline_records_rfb_and_replay_cpu_time() -> None:
    result = benchmarks.run_benchmark("rfb")
    assert result["cpu_seconds"] > 0
    assert result["messages"] > 0


def test_baseline_records_replay_cpu_time() -> None:
    result = benchmarks.run_benchmark("replay")
    assert result["cpu_seconds"] > 0
    assert result["messages"] > 0


def test_baseline_records_diagnostics_cpu_time() -> None:
    result = benchmarks.run_benchmark("diagnostics")
    assert result["cpu_seconds"] > 0
    assert result["messages"] > 0


def test_run_benchmark_rejects_unknown_name() -> None:
    with pytest.raises(ValueError, match="unknown benchmark"):
        benchmarks.run_benchmark("unknown")
