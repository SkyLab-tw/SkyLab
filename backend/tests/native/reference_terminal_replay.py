"""Python 參考實作（Task 0 基準）：逐字複製自 ``backend/app/services/resource/terminal_replay.py``。

供後續 Rust 實作做差異比對；行為與原始碼一致，勿在此修改邏輯，
要改行為請改原始碼後重新複製。

LXC 終端機輸出的重播緩衝。

後端替每台機器留住最近一段終端輸出，瀏覽器重新接上時整段重播，畫面就接得回來。
緩衝有上限，舊的輸出會被淘汰；淘汰掉的部分如果切換過終端模式（進了全螢幕程式的
替代畫面、隱藏游標、開了滑鼠回報…），重播就得先把那些模式補回來，否則新接上的終端
會用錯的狀態去畫後面的輸出。
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable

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

# ``CSI ? n ; n h|l`` 切換模式；``ESC c`` 是整個終端重設，``CSI ! p`` 是軟重設。
# 參數長度設上限：輸出來自容器裡的程式，不能讓一個超長的假序列拖慢比對或
# 讓數字轉換失敗
_MODE_SWITCH = re.compile(rb"\x1b\[\?([0-9;]{1,32})([hl])|\x1bc|\x1b\[!p")
# 結尾可能是被切開的模式序列前半段（軟重設的 ``ESC [ !`` 也是）。同樣有
# 長度上限：永遠不結束的序列不能一直被扣著不進緩衝
_UNFINISHED_SWITCH = re.compile(rb"\x1b(?:\[(?:\?[0-9;]{0,32}|!)?)?\Z")

# 一次模式變化：(模式編號, 開或關)；None 代表整個終端重設
_Change = tuple[int, bool] | None


class ReplayBuffer:
    """保留最近 ``max_bytes`` 位元組的終端輸出，並記住被淘汰部分留下的終端模式。"""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(max_bytes, 0)
        self._chunks: deque[tuple[bytes, tuple[_Change, ...]]] = deque()
        self._size = 0
        # 緩衝開頭那一刻的模式狀態（只含被淘汰的輸出切換過的模式）
        self._head_modes: dict[int, bool] = {}
        # 上一塊結尾還沒寫完的模式序列，等下一塊進來再一起存，序列才不會被切成兩塊
        self._unfinished = b""

    def append(self, data: bytes) -> None:
        data = self._unfinished + data
        self._unfinished = b""
        unfinished = _UNFINISHED_SWITCH.search(data)
        if unfinished is not None:
            self._unfinished = data[unfinished.start() :]
            data = data[: unfinished.start()]
        if not data:
            return

        switches = [
            (match.start(), match.end(), change)
            for match in _MODE_SWITCH.finditer(data)
            for change in _changes_of(match)
        ]
        cut = len(data) - self._max_bytes
        if cut > 0:
            # 這一塊自己就超過上限：前面的全部淘汰，這一塊只留尾巴。
            # 切點落在序列中間就往後挪到序列結尾，留下來的部分不能以半截序列開頭
            for start, end, _change in switches:
                if start < cut < end:
                    cut = end
            self._evict_all()
            self._apply(change for _start, end, change in switches if end <= cut)
            switches = [switch for switch in switches if switch[1] > cut]
            data = data[cut:]
            if not data:
                return

        self._chunks.append((data, tuple(change for _s, _e, change in switches)))
        self._size += len(data)
        while self._size > self._max_bytes:
            old, changes = self._chunks.popleft()
            self._size -= len(old)
            self._apply(changes)

    def snapshot(self) -> bytes:
        """重播給新接上的終端的內容：先補回模式，再接緩衝裡的輸出。"""
        return b"".join(
            (
                self._restore_modes(),
                *(chunk for chunk, _changes in self._chunks),
                self._unfinished,
            )
        )

    def _evict_all(self) -> None:
        for _chunk, changes in self._chunks:
            self._apply(changes)
        self._chunks.clear()
        self._size = 0

    def _apply(self, changes: Iterable[_Change]) -> None:
        for change in changes:
            if change is None:
                self._head_modes.clear()
                continue
            mode, enabled = change
            group = next((group for group in _MODE_GROUPS if mode in group), None)
            if group is None:
                self._head_modes[mode] = enabled
            elif enabled:
                # 後設的蓋掉先設的：同組只留最後設的那一個
                for other in group:
                    if other != mode:
                        self._head_modes.pop(other, None)
                self._head_modes[mode] = True
            else:
                # 任一個關閉都關掉整組
                for other in group:
                    self._head_modes.pop(other, None)

    def _restore_modes(self) -> bytes:
        # 替代畫面先切，其他模式才會設在正確的那一個畫面上
        ordered = sorted(
            self._head_modes, key=lambda mode: (mode not in _ALT_SCREEN_MODES, mode)
        )
        return b"".join(
            b"\x1b[?%d%s" % (mode, b"h" if self._head_modes[mode] else b"l")
            for mode in ordered
            if self._head_modes[mode] != (mode in _ON_BY_DEFAULT)
        )


def _changes_of(match: re.Match[bytes]) -> list[_Change]:
    """一個序列帶來的模式變化；不追蹤的模式回空串列。"""
    numbers, action = match.group(1), match.group(2)
    if numbers is None:
        if match.group(0) == b"\x1b[!p":
            # 軟重設只把這些模式設回預設；替代畫面與滑鼠模式不受影響
            return [(mode, mode in _ON_BY_DEFAULT) for mode in _SOFT_RESET_MODES]
        return [None]
    enabled = action == b"h"
    return [
        (int(number), enabled)
        for number in numbers.split(b";")
        if number and int(number) in _TRACKED_MODES
    ]
