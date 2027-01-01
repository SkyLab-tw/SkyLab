"""RFB 訊息切框器：把任意分片的位元組流切成完整的 RFB 訊息。

fan-out 需要以「完整訊息」為單位廣播（尤其 FramebufferUpdate），
因此必須知道每種訊息的長度規則。像素格式固定 32bpp（PIXEL_BYTES）。

切框與輸入過濾的狀態機委派給 Rust 擴充套件 ``skylab_native.vnc``；
這裡只負責把尺寸換成 ``FramebufferSize``、把 Rust 側的錯誤換回本模組的
``RfbStreamError``，呼叫端不需要知道底層實作。
"""

import struct
from dataclasses import dataclass

import skylab_native.vnc as _native_vnc

PIXEL_BYTES = 4

# KeyEvent, PointerEvent, ClientCutText
CLIENT_INPUT_TYPES = frozenset({4, 5, 6})

# QEMU Client Message（PVE 的 noVNC 會用 submessage 0 = Extended Key Event 送按鍵）
CLIENT_QEMU_TYPE = 255

# client->server 訊息的防護上限：長度欄位是 client 可控的 u32，沒有上限的話
# 一個 ClientCutText(length=0xFFFFFFFF) 就能讓緩衝區無限成長。
MAX_CLIENT_CUT_TEXT = 1 << 20  # 1 MiB，遠大於實務上的剪貼簿內容
MAX_CLIENT_BUFFER = 4 << 20  # 緩衝區硬上限，超過即視為協議錯誤


class RfbStreamError(Exception):
    """RFB 資料流不符合協議，或含不支援的訊息/編碼。"""


@dataclass(frozen=True)
class FramebufferSize:
    width: int
    height: int


class _NeedMore(Exception):
    """緩衝區資料不足以構成完整訊息（等待下一次 feed）。"""


class _Reader:
    """緩衝區上的游標；讀取越界丟 _NeedMore（而非錯誤）。

    切框已委派給 Rust 擴充套件，本 helper 只保留給既有單元測試使用。
    """

    def __init__(self, buf: bytearray) -> None:
        self._buf = buf
        self.pos = 0

    def take(self, n: int) -> bytes:
        end = self.pos + n
        if end > len(self._buf):
            raise _NeedMore
        out = bytes(self._buf[self.pos : end])
        self.pos = end
        return out

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return int(struct.unpack(">H", self.take(2))[0])

    def u32(self) -> int:
        return int(struct.unpack(">I", self.take(4))[0])

    def i32(self) -> int:
        return int(struct.unpack(">i", self.take(4))[0])


class ServerMessageSplitter:
    """切出完整的 server->client 訊息；追蹤 DesktopSize 造成的尺寸變更。

    實際切框委派給 Rust 擴充套件 ``skylab_native.vnc``（行為與原 Python
    狀態機一致），這裡只負責把 ``size`` 換成 ``FramebufferSize``，並把
    Rust 側的錯誤換回本模組的 ``RfbStreamError``，呼叫端不需要知道底層
    實作。解析是可續傳的：資料不足時保留游標與目前階段，略過像素資料
    時只移動游標，不複製位元組。
    """

    def __init__(self, width: int, height: int) -> None:
        self._inner = _native_vnc.ServerMessageSplitter(width, height)

    @property
    def size(self) -> FramebufferSize:
        width, height = self._inner.size
        return FramebufferSize(width, height)

    def feed(self, data: bytes) -> list[bytes]:
        try:
            return self._inner.feed(data)
        except _native_vnc.RfbStreamError as exc:
            raise RfbStreamError(str(exc)) from None


class ClientMessageSplitter:
    """切出完整的 client->server 訊息，回傳 (msg_type, full_message_bytes)。

    實際切框委派給 Rust 擴充套件 ``skylab_native.vnc``，行為與原 Python
    實作一致（固定長度訊息、SetEncodings、ClientCutText 長度取絕對值、
    QEMU Extended Key Event、防護上限）。
    """

    def __init__(self) -> None:
        self._inner = _native_vnc.ClientMessageSplitter()

    @property
    def pending(self) -> bytes:
        """還沒由 feed 回傳的緩衝 bytes（失去同步後要原樣接續時用）。"""
        return self._inner.pending

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        try:
            return self._inner.feed(data)
        except _native_vnc.RfbStreamError as exc:
            raise RfbStreamError(str(exc)) from None


class ConsoleInputFilter:
    """瀏覽器→PVE 整條 RFB 連線的過濾器：``blocked`` 時擋下鍵盤、滑鼠與剪貼簿。

    實際過濾委派給 Rust 擴充套件 ``skylab_native.vnc``，行為與原 Python
    實作一致：握手依長度略過（照樣轉發）後才切框，攔截時代為放開
    已經送進機器、還沒放開的按鍵與滑鼠按鈕；遇到不認得的資料就失去
    同步（``out_of_sync``），不攔截時原樣轉發、攔截中則拋錯。
    """

    def __init__(self) -> None:
        self._inner = _native_vnc.ConsoleInputFilter()

    @property
    def out_of_sync(self) -> bool:
        return self._inner.out_of_sync

    def feed(self, data: bytes, *, blocked: bool) -> list[bytes]:
        """回傳要依序送往 PVE 的訊框。"""
        try:
            return self._inner.feed(data, blocked=blocked)
        except _native_vnc.RfbStreamError as exc:
            raise RfbStreamError(str(exc)) from None
