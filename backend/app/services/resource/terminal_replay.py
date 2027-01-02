"""LXC 終端機輸出的重播緩衝。

後端替每台機器留住最近一段終端輸出，瀏覽器重新接上時整段重播，畫面就接得回來。
緩衝有上限，舊的輸出會被淘汰；淘汰掉的部分如果切換過終端模式（進了全螢幕程式的
替代畫面、隱藏游標、開了滑鼠回報…），重播就得先把那些模式補回來，否則新接上的終端
會用錯的狀態去畫後面的輸出。

模式掃描與淘汰邏輯委派給 Rust 擴充套件 ``skylab_native.terminal_replay``
（行為與原 Python 實作一致，見 ``backend/tests/native/reference_terminal_replay.py``）；
這裡只保留常數與既有測試檢查用的內部存取，不負責解析。
"""

from __future__ import annotations

from typing import cast

import skylab_native.terminal_replay as _native

# 重播時補回的 DEC 私有模式；不在這裡的模式不追蹤、也不重播
_ALT_SCREEN_MODES = (47, 1047, 1049)
# xterm.js 裡共用同一個狀態的模式群組：後設的蓋掉先設的，任一個 ``l`` 都
# 關掉整組。替代畫面、滑鼠回報協定與滑鼠編碼各是一個群組
_MOUSE_PROTOCOL_MODES = (1000, 1002, 1003)
_MOUSE_ENCODING_MODES = (1006, 1016)
_MODE_GROUPS: tuple[tuple[int, ...], ...] = (
    _ALT_SCREEN_MODES,
    _MOUSE_PROTOCOL_MODES,
    _MOUSE_ENCODING_MODES,
)
# 軟重設（``CSI ! p``）會恢復預設的模式；不動替代畫面與滑鼠模式
_SOFT_RESET_MODES = (1, 7, 25, 1004, 2004)
_TRACKED_MODES = frozenset(
    {
        1,
        7,
        25,
        1000,
        1002,
        1003,
        1004,
        1005,
        1006,
        1015,
        1016,
        2004,
        *_ALT_SCREEN_MODES,
    }
)
# 終端剛開啟時就是開著的模式（自動換行、顯示游標），其餘預設關閉
_ON_BY_DEFAULT = frozenset({7, 25})


class ReplayBuffer:
    """保留最近 ``max_bytes`` 位元組的終端輸出，並記住被淘汰部分留下的終端模式。"""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(max_bytes, 0)
        self._inner = _native.ReplayBuffer(max_bytes)

    def append(self, data: bytes) -> None:
        self._inner.append(data)

    def snapshot(self) -> bytes:
        """重播給新接上的終端的內容：先補回模式，再接緩衝裡的輸出。"""
        return cast(bytes, self._inner.snapshot())

    # 以下內部存取只供既有 property 測試檢查緩衝狀態，委派給 Rust 側；
    # 生產路徑只用 append／snapshot。
    @property
    def _size(self) -> int:
        return cast(int, self._inner._size)

    @property
    def _chunks(self) -> list[tuple[bytes, list[object]]]:
        return cast(list[tuple[bytes, list[object]]], self._inner._chunks)

    @property
    def _unfinished(self) -> bytes:
        return cast(bytes, self._inner._unfinished)

    def _restore_modes(self) -> bytes:
        return cast(bytes, self._inner._restore_modes())
