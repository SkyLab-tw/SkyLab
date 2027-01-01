"""Python 參考實作（Task 0 基準）：逐字複製自 ``backend/app/infrastructure/vnc/messages.py``。

供後續 Rust 實作做差異比對；行為與原始碼一致，勿在此修改邏輯，
要改行為請改原始碼後重新複製。

RFB 訊息切框器：把任意分片的位元組流切成完整的 RFB 訊息。

fan-out 需要以「完整訊息」為單位廣播（尤其 FramebufferUpdate），
因此必須知道每種訊息的長度規則。像素格式固定 32bpp（PIXEL_BYTES）。
"""

import struct
from collections.abc import Generator
from dataclasses import dataclass

PIXEL_BYTES = 4

# KeyEvent, PointerEvent, ClientCutText
CLIENT_INPUT_TYPES = frozenset({4, 5, 6})

# QEMU Client Message（PVE 的 noVNC 會用 submessage 0 = Extended Key Event 送按鍵）
CLIENT_QEMU_TYPE = 255

# client->server 訊息的防護上限：長度欄位是 client 可控的 u32，沒有上限的話
# 一個 ClientCutText(length=0xFFFFFFFF) 就能讓緩衝區無限成長。
MAX_CLIENT_CUT_TEXT = 1 << 20  # 1 MiB，遠大於實務上的剪貼簿內容
MAX_CLIENT_BUFFER = 4 << 20  # 緩衝區硬上限，超過即視為協議錯誤

# 主控台握手（client 端）
_CLIENT_VERSIONS = (b"RFB 003.007\n", b"RFB 003.008\n")
_SECURITY_NONE = 1
_SECURITY_VNC_AUTH = 2

# pveproxy 拒收 payload 超過 128 KiB 的 WebSocket 訊框
_MAX_UPSTREAM_FRAME = 64 << 10
# 同時按著的鍵實際上只有幾個；上限避免惡意 client 讓紀錄無限成長
_MAX_HELD_KEYS = 256

_HEXTILE_RAW = 0x01
_HEXTILE_BACKGROUND = 0x02
_HEXTILE_FOREGROUND = 0x04
_HEXTILE_ANY_SUBRECTS = 0x08
_HEXTILE_SUBRECTS_COLOURED = 0x10

_ENC_RAW = 0
_ENC_COPYRECT = 1
_ENC_HEXTILE = 5
_ENC_DESKTOP_SIZE = -223


class RfbStreamError(Exception):
    """RFB 資料流不符合協議，或含不支援的訊息/編碼。"""


@dataclass(frozen=True)
class FramebufferSize:
    width: int
    height: int


class _NeedMore(Exception):
    """緩衝區資料不足以構成完整訊息（等待下一次 feed）。"""


class _Reader:
    """緩衝區上的游標；讀取越界丟 _NeedMore（而非錯誤）。"""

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

    解析是可續傳的：資料不足時保留游標與目前階段，下一次 feed 從中斷處
    繼續，不重走已看過的 rect／圖塊；略過像素資料時只移動游標，不複製
    位元組。否則大畫面更新切成許多小訊框時，每個分片都要從頭重新解析
    並複製走過的像素，成本以訊息大小與分片數的平方成長。
    """

    def __init__(self, width: int, height: int) -> None:
        self._buf = bytearray()
        self._size = FramebufferSize(width, height)
        self._reset_pending()

    @property
    def size(self) -> FramebufferSize:
        return self._size

    def _reset_pending(self) -> None:
        self._pos = 0
        self._stage = "type"
        self._rects_remaining = 0
        self._new_size: FramebufferSize | None = None
        self._skip_remaining = 0
        self._rect_width = 0
        self._rect_height = 0
        self._tile_x = 0
        self._tile_y = 0
        self._tile_w = 0
        self._tile_h = 0
        self._subencoding = 0

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        messages: list[bytes] = []
        while True:
            try:
                length, new_size = self._advance()
            except _NeedMore:
                break
            except RfbStreamError:
                # 還原成未開始解析，緩衝區保留原樣，下次 feed 會從頭
                # 重新判定並再次報同一個錯誤，不會從中間錯位繼續。
                self._reset_pending()
                raise
            messages.append(bytes(self._buf[:length]))
            del self._buf[:length]
            if new_size is not None:
                self._size = new_size
            self._reset_pending()
        return messages

    def _require(self, n: int) -> None:
        if len(self._buf) - self._pos < n:
            raise _NeedMore

    def _read_u8(self) -> int:
        self._require(1)
        value = self._buf[self._pos]
        self._pos += 1
        return value

    def _read_u16(self) -> int:
        self._require(2)
        value = struct.unpack_from(">H", self._buf, self._pos)[0]
        self._pos += 2
        return value

    def _read_i32(self) -> int:
        self._require(4)
        value = struct.unpack_from(">i", self._buf, self._pos)[0]
        self._pos += 4
        return value

    def _skip(self, n: int) -> None:
        """只移動游標，不複製被略過的位元組；資料不足時游標不動。"""
        self._require(n)
        self._pos += n

    def _finish_rect(self) -> bool:
        """目前 rect 已看完；回傳 True 表示這則 FramebufferUpdate 已完成。"""
        self._rects_remaining -= 1
        if self._rects_remaining:
            self._stage = "rect_header"
            return False
        return True

    def _advance(self) -> tuple[int, FramebufferSize | None]:
        """推進目前訊息的解析，直到完成（回傳長度與新尺寸）或資料不足。"""
        while True:
            if self._stage == "type":
                msg_type = self._read_u8()
                if msg_type == 0:  # FramebufferUpdate
                    self._stage = "fb_header"
                elif msg_type == 1:  # SetColourMapEntries
                    self._stage = "colormap_header"
                elif msg_type == 2:  # Bell
                    return self._pos, None
                elif msg_type == 3:  # ServerCutText
                    self._stage = "cuttext_header"
                else:
                    raise RfbStreamError(f"unsupported server message type {msg_type}")
            elif self._stage == "colormap_header":
                self._require(5)
                self._pos += 3  # padding + first-colour
                ncolours = self._read_u16()
                self._skip_remaining = 6 * ncolours
                self._stage = "tail_skip"
            elif self._stage == "cuttext_header":
                self._require(7)
                self._pos += 3  # padding
                # Extended Clipboard 偽編碼把長度寫成負數（資料長度取絕對值）
                self._skip_remaining = abs(self._read_i32())
                self._stage = "tail_skip"
            elif self._stage == "tail_skip":
                self._skip(self._skip_remaining)
                return self._pos, None
            elif self._stage == "fb_header":
                self._require(3)
                self._pos += 1  # padding
                self._rects_remaining = self._read_u16()
                self._new_size = None
                if self._rects_remaining == 0:
                    return self._pos, None
                self._stage = "rect_header"
            elif self._stage == "rect_header":
                self._require(12)
                self._pos += 4  # x, y
                self._rect_width = self._read_u16()
                self._rect_height = self._read_u16()
                encoding = self._read_i32()
                if encoding == _ENC_RAW:
                    self._skip_remaining = (
                        self._rect_width * self._rect_height * PIXEL_BYTES
                    )
                    self._stage = "rect_skip"
                elif encoding == _ENC_COPYRECT:
                    self._skip_remaining = 4
                    self._stage = "rect_skip"
                elif encoding == _ENC_HEXTILE:
                    self._tile_x = 0
                    self._tile_y = 0
                    self._stage = "hextile_tile"
                elif encoding == _ENC_DESKTOP_SIZE:
                    self._new_size = FramebufferSize(
                        self._rect_width, self._rect_height
                    )
                    if self._finish_rect():
                        return self._pos, self._new_size
                else:
                    raise RfbStreamError(f"unsupported encoding {encoding}")
            elif self._stage == "rect_skip":
                self._skip(self._skip_remaining)
                if self._finish_rect():
                    return self._pos, self._new_size
            elif self._stage == "hextile_tile":
                if self._rect_width == 0 or self._rect_height == 0:
                    if self._finish_rect():
                        return self._pos, self._new_size
                elif self._tile_x >= self._rect_width:
                    self._tile_x = 0
                    self._tile_y += 16
                    if self._tile_y >= self._rect_height:
                        if self._finish_rect():
                            return self._pos, self._new_size
                    else:
                        self._tile_w = min(16, self._rect_width - self._tile_x)
                        self._tile_h = min(16, self._rect_height - self._tile_y)
                        self._stage = "hextile_subencoding"
                else:
                    self._tile_w = min(16, self._rect_width - self._tile_x)
                    self._tile_h = min(16, self._rect_height - self._tile_y)
                    self._stage = "hextile_subencoding"
            elif self._stage == "hextile_subencoding":
                self._subencoding = self._read_u8()
                if self._subencoding & _HEXTILE_RAW:
                    self._skip_remaining = self._tile_w * self._tile_h * PIXEL_BYTES
                    self._stage = "hextile_raw"
                else:
                    self._stage = "hextile_background"
            elif self._stage == "hextile_raw":
                self._skip(self._skip_remaining)
                self._tile_x += 16
                self._stage = "hextile_tile"
            elif self._stage == "hextile_background":
                if self._subencoding & _HEXTILE_BACKGROUND:
                    self._skip(PIXEL_BYTES)
                self._stage = "hextile_foreground"
            elif self._stage == "hextile_foreground":
                if self._subencoding & _HEXTILE_FOREGROUND:
                    self._skip(PIXEL_BYTES)
                self._stage = "hextile_subrect_count"
            elif self._stage == "hextile_subrect_count":
                if self._subencoding & _HEXTILE_ANY_SUBRECTS:
                    nsubrects = self._read_u8()
                    per_subrect = 2 + (
                        PIXEL_BYTES
                        if self._subencoding & _HEXTILE_SUBRECTS_COLOURED
                        else 0
                    )
                    self._skip_remaining = nsubrects * per_subrect
                    self._stage = "hextile_subrect_data"
                else:
                    self._tile_x += 16
                    self._stage = "hextile_tile"
            elif self._stage == "hextile_subrect_data":
                self._skip(self._skip_remaining)
                self._tile_x += 16
                self._stage = "hextile_tile"
            else:  # pragma: no cover - 階段只由本類別設定
                raise AssertionError(f"unknown stage {self._stage!r}")


class ClientMessageSplitter:
    """切出完整的 client->server 訊息，回傳 (msg_type, full_message_bytes)。"""

    _FIXED_LENGTHS = {
        0: 20,  # SetPixelFormat
        3: 10,  # FramebufferUpdateRequest
        4: 8,  # KeyEvent
        5: 6,  # PointerEvent
    }

    def __init__(self) -> None:
        self._buf = bytearray()

    @property
    def pending(self) -> bytes:
        """還沒由 feed 回傳的緩衝 bytes（失去同步後要原樣接續時用）。"""
        return bytes(self._buf)

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buf.extend(data)
        if len(self._buf) > MAX_CLIENT_BUFFER:
            self._buf.clear()
            raise RfbStreamError(
                f"client message buffer exceeded {MAX_CLIENT_BUFFER} bytes"
            )
        messages: list[tuple[int, bytes]] = []
        while self._buf:
            try:
                msg_type, length = self._parse_one()
            except _NeedMore:
                break
            except RfbStreamError:
                # 這次已切好的訊息沒有機會回傳，放回去，pending 才不會少一段
                self._buf[:0] = b"".join(message for _, message in messages)
                raise
            messages.append((msg_type, bytes(self._buf[:length])))
            del self._buf[:length]
        return messages

    def _parse_one(self) -> tuple[int, int]:
        reader = _Reader(self._buf)
        msg_type = reader.u8()
        fixed = self._FIXED_LENGTHS.get(msg_type)
        if fixed is not None:
            reader.take(fixed - 1)
            return msg_type, reader.pos
        if msg_type == 2:  # SetEncodings
            reader.take(1)  # padding
            nencodings = reader.u16()
            reader.take(4 * nencodings)
            return msg_type, reader.pos
        if msg_type == 6:  # ClientCutText
            reader.take(3)  # padding
            # noVNC 走 Extended Clipboard（notify／provide／request）時長度為負，
            # 資料長度是絕對值；當成 u32 會誤判超長而失去同步。
            length = abs(reader.i32())
            if length > MAX_CLIENT_CUT_TEXT:
                raise RfbStreamError(f"ClientCutText length {length} exceeds limit")
            reader.take(length)
            return msg_type, reader.pos
        if msg_type == CLIENT_QEMU_TYPE:
            submessage = reader.u8()
            if submessage == 0:  # Extended Key Event
                reader.take(10)  # down-flag(2) + keysym(4) + keycode(4)
                return msg_type, reader.pos
            raise RfbStreamError(f"unsupported QEMU client submessage {submessage}")
        raise RfbStreamError(f"unsupported client message type {msg_type}")


def _client_handshake() -> Generator[int, bytes, None]:
    """RFB 3.7／3.8 握手時 client 端依序送出的資料：yield 下一段的長度，收回那一段內容。

    版本不接受 3.3：那個版本由伺服器單方面決定安全類型，只看 client 這一側
    無法知道後面有沒有 16 bytes 的驗證回應，算錯就會從錯的邊界開始切框。
    """
    version = yield 12
    if version not in _CLIENT_VERSIONS:
        raise RfbStreamError(f"unsupported client version banner: {version!r}")
    security_type = (yield 1)[0]
    if security_type == _SECURITY_VNC_AUTH:
        yield 16  # challenge 的回應
    elif security_type != _SECURITY_NONE:
        raise RfbStreamError(f"unsupported security type {security_type}")
    yield 1  # ClientInit（shared flag）


class ConsoleInputFilter:
    """瀏覽器→PVE 整條 RFB 連線的過濾器：``blocked`` 時擋下鍵盤、滑鼠與剪貼簿。

    主控台是原樣代理，client 位元組流從握手開始；握手資料沒有訊息型別，要先依長度
    略過（照樣轉發），之後才能切框。沒有攔截時也必須持續 feed，攔截中途開啟時
    才會停在正確的訊息邊界。

    遇到不認得的資料就再也找不到訊息邊界（``out_of_sync``）：沒有攔截時改成原樣轉發，
    不影響平常使用；攔截中則拋 RfbStreamError，呼叫端必須斷線，不可放行。
    """

    def __init__(self) -> None:
        self.out_of_sync = False
        self._splitter = ClientMessageSplitter()
        self._handshake = _client_handshake()
        self._step_length = next(self._handshake)  # 0 表示握手已結束
        self._step = b""
        # 已經送進機器、還沒放開的按鍵（值是對應的放開訊息）與滑鼠按鈕
        self._held_keys: dict[bytes, bytes] = {}
        self._held_pointer: bytes | None = None

    def feed(self, data: bytes, *, blocked: bool) -> list[bytes]:
        """回傳要依序送往 PVE 的訊框。"""
        if self.out_of_sync:
            if blocked:
                raise RfbStreamError("client stream is out of sync")
            return _to_frames(data)
        try:
            handshake_length = self._skip_handshake(data)
        except RfbStreamError:
            self.out_of_sync = True
            if blocked:
                raise
            # 握手資料一到就轉發，之前的都送出了，只剩這一段
            return _to_frames(data)

        out = bytearray(data[:handshake_length])
        if blocked:
            out += self._release_held_input()
        try:
            messages = self._splitter.feed(data[handshake_length:])
        except RfbStreamError:
            self.out_of_sync = True
            remainder = self._splitter.pending
            # 緩衝區超過上限時 splitter 已把資料清掉，沒有東西可以原樣接續
            if blocked or not remainder:
                raise
            return _to_frames(bytes(out) + remainder)
        for msg_type, message in messages:
            if msg_type in CLIENT_INPUT_TYPES or msg_type == CLIENT_QEMU_TYPE:
                if blocked:
                    continue
                self._track_held_input(msg_type, message)
            out += message
        return _to_frames(bytes(out))

    def _skip_handshake(self, data: bytes) -> int:
        """``data`` 開頭有幾個 bytes 屬於握手。"""
        taken = 0
        while self._step_length and taken < len(data):
            piece = data[taken : taken + self._step_length - len(self._step)]
            self._step += piece
            taken += len(piece)
            if len(self._step) == self._step_length:
                step, self._step = self._step, b""
                try:
                    self._step_length = self._handshake.send(step)
                except StopIteration:
                    self._step_length = 0
        return taken

    def _track_held_input(self, msg_type: int, message: bytes) -> None:
        if msg_type == 5:  # PointerEvent
            self._held_pointer = message if message[1] else None
            return
        if msg_type == 4:  # KeyEvent：以 keysym 辨識
            key = message[:1] + message[4:8]
            down = message[1] != 0
            release = message[:1] + b"\x00" + message[2:]
        elif msg_type == CLIENT_QEMU_TYPE:  # Extended Key Event：以 keycode 辨識
            key = message[:1] + message[8:12]
            down = message[2:4] != b"\x00\x00"
            release = message[:2] + b"\x00\x00" + message[4:]
        else:
            return
        if not down:
            self._held_keys.pop(key, None)
        elif len(self._held_keys) < _MAX_HELD_KEYS:
            self._held_keys[key] = release

    def _release_held_input(self) -> bytes:
        """開始攔截後使用者的「放開」也會被擋下，由這裡代為放開。

        否則接管那一刻按著的 Ctrl／Shift 或滑鼠按鈕會一直卡在機器裡，
        混進接管者的操作。
        """
        out = b"".join(self._held_keys.values())
        if self._held_pointer is not None:
            out += b"\x05\x00" + self._held_pointer[2:]
        self._held_keys.clear()
        self._held_pointer = None
        return out


def _to_frames(data: bytes) -> list[bytes]:
    """分成 pveproxy 收得下的 WebSocket 訊框（RFB 是位元組流，切在哪裡都可以）。"""
    return [
        data[start : start + _MAX_UPSTREAM_FRAME]
        for start in range(0, len(data), _MAX_UPSTREAM_FRAME)
    ]
