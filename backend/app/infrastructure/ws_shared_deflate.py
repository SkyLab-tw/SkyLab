"""同一則 WebSocket 訊息送給很多人時，只壓縮一次、大家共用結果。

教室觀看把同一份畫面廣播給全班。WebSocket 壓縮（permessage-deflate）是
每條連線各有一個壓縮器，40 人看同一張 2 MB 畫面就在 event loop 上壓 40 次。
這裡把要廣播的訊息標成 ``SharedMessage``：第一條連線壓完記在訊息上，其餘
連線直接送同一份。沒有標記的訊息照原本的方式壓，其他 WebSocket 不受影響。

為什麼可以共用：共用的那份用全新的壓縮器壓，只會參照自己這一則裡的內容，
所以任何連線、不管之前收過什麼都解得開，不必更改連線協商的參數。但對方的
解壓視窗會多出這一則，這條連線自己的壓縮器並不知道，繼續用下去就會參照到
錯的位置，所以之後要壓一般訊息時必須換一個新的壓縮器。
"""

from __future__ import annotations

import zlib
from collections.abc import Sequence
from typing import Any

import uvicorn.protocols.websockets.websockets_sansio_impl as uvicorn_websockets
from websockets.extensions import Extension
from websockets.extensions.permessage_deflate import (
    PerMessageDeflate,
    ServerPerMessageDeflateFactory,
)
from websockets.frames import Frame
from websockets.typing import ExtensionParameter

# 每則訊息壓完的結尾固定是這四個位元組，依 RFC 7692 送出前要拿掉
_SYNC_FLUSH_TAIL = b"\x00\x00\xff\xff"


def _deflate(
    data: bytes, *, window_bits: int, compress_settings: dict[Any, Any]
) -> bytes:
    encoder = zlib.compressobj(wbits=-window_bits, **compress_settings)
    return (encoder.compress(data) + encoder.flush(zlib.Z_SYNC_FLUSH)).removesuffix(
        _SYNC_FLUSH_TAIL
    )


class SharedMessage(bytes):
    """要原樣送給多條連線的訊息，壓縮結果記在物件上。"""

    def deflated(
        self, *, window_bits: int, compress_settings: dict[Any, Any]
    ) -> bytes:
        # 視窗大小由連線協商，少數用戶端會要求比較小的，各留一份；
        # 壓縮設定是 uvicorn 寫死的，同一個行程裡都一樣，不必當成鍵
        cache: dict[int, bytes] = self.__dict__.setdefault("_deflated", {})
        if window_bits not in cache:
            cache[window_bits] = _deflate(
                self, window_bits=window_bits, compress_settings=compress_settings
            )
        return cache[window_bits]


class SharedPerMessageDeflate(PerMessageDeflate):
    """遇到 ``SharedMessage`` 就送共用的壓縮結果，其餘照 websockets 原本的做法。"""

    # 送過共用訊息之後，這條連線的壓縮器就和對方的解壓視窗對不上了
    _encoder_out_of_sync = False

    def encode(self, frame: Frame) -> Frame:
        if isinstance(frame.data, SharedMessage) and frame.fin:
            self._encoder_out_of_sync = True
            return Frame(
                frame.opcode,
                frame.data.deflated(
                    window_bits=self.local_max_window_bits,
                    compress_settings=self.compress_settings,
                ),
                fin=True,
                rsv1=True,
                rsv2=frame.rsv2,
                rsv3=frame.rsv3,
            )
        if self._encoder_out_of_sync and not self.local_no_context_takeover:
            self.encoder = zlib.compressobj(
                wbits=-self.local_max_window_bits, **self.compress_settings
            )
            self._encoder_out_of_sync = False
        return super().encode(frame)


class SharedPerMessageDeflateFactory(ServerPerMessageDeflateFactory):
    """協商方式完全沿用 websockets，只把結果換成會共用壓縮的版本。"""

    def process_request_params(
        self,
        params: Sequence[ExtensionParameter],
        accepted_extensions: Sequence[Extension],
    ) -> tuple[list[ExtensionParameter], PerMessageDeflate]:
        response_params, negotiated = super().process_request_params(
            params, accepted_extensions
        )
        return response_params, SharedPerMessageDeflate(
            negotiated.remote_no_context_takeover,
            negotiated.local_no_context_takeover,
            negotiated.remote_max_window_bits,
            negotiated.local_max_window_bits,
            negotiated.compress_settings,
        )


def install_shared_deflate() -> None:
    """讓 uvicorn 之後建立的 WebSocket 連線使用共用壓縮。

    uvicorn 沒有提供更換壓縮元件的設定，只能換掉它模組裡的名稱；它改寫這段
    時 ``tests/infrastructure/test_ws_shared_deflate.py`` 會失敗。
    """
    uvicorn_websockets.ServerPerMessageDeflateFactory = (  # type: ignore[attr-defined]
        SharedPerMessageDeflateFactory
    )
