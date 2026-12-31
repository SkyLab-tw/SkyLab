"""Coverage tests for app.ai.utils coercion and guard helpers."""



from app.ai import utils


def test_safe_int_branches() -> None:
    assert utils.safe_int(None, 7) == 7
    assert utils.safe_int("2 vCPU", extract_digits=True) == 2
    assert utils.safe_int("abc", 5, extract_digits=True) == 5
    assert utils.safe_int("12") == 12
    assert utils.safe_int(object(), 3) == 3
    assert utils.safe_int(-4, minimum=0) == 0
    assert utils.safe_int(4, minimum=0) == 4


def test_safe_int_extract_digits_takes_first_number_only() -> None:
    """extract_digits 只取第一個數字，不能把小數或範圍裡的數字黏起來。"""
    assert utils.safe_int("4.0", extract_digits=True) == 4
    assert utils.safe_int("4.9", extract_digits=True) == 4
    assert utils.safe_int("20-40 GB", extract_digits=True) == 20
    assert utils.safe_int("2-4", extract_digits=True) == 2
    assert utils.safe_int("4096 MB（建議 8192 MB）", extract_digits=True) == 4096
    assert utils.safe_int("約 1.5 倍", extract_digits=True) == 1
    assert utils.safe_int("沒有數字", 7, extract_digits=True) == 7
    assert utils.safe_int("", 7, extract_digits=True) == 7
    assert utils.safe_int("8,192 MB", extract_digits=True) == 8192
    assert utils.safe_int("1,024", extract_digits=True) == 1024
    assert utils.safe_int("2, 4", extract_digits=True) == 2


def test_safe_float_branches() -> None:
    assert utils.safe_float(None, 1.5) == 1.5
    assert utils.safe_float("2.5") == 2.5
    assert utils.safe_float("bad", 9.0) == 9.0
