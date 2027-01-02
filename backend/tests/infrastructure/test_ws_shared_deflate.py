"""廣播訊息只壓縮一次、每條連線收到的內容都正確。

最後兩個測試開真的 uvicorn 與真的 WebSocket 用戶端：共用壓縮是換掉 uvicorn
模組裡的元件做到的，uvicorn 改寫那一段時這裡會失敗。
"""

import asyncio
import contextlib
import random
import struct
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
import uvicorn
import websockets
from fastapi import FastAPI, WebSocket
from websockets.extensions.permessage_deflate import (
    ClientPerMessageDeflateFactory,
    PerMessageDeflate,
)
from websockets.frames import Frame, Opcode

from app.infrastructure import ws_shared_deflate
from app.infrastructure.vnc.handshake import (
    PIXEL_FORMAT_32BPP,
    RFB_VERSION,
    ServerInitInfo,
)
from app.infrastructure.ws_shared_deflate import (
    SharedMessage,
    SharedPerMessageDeflate,
    SharedPerMessageDeflateFactory,
    install_shared_deflate,
)
from app.services.classroom.vnc_session_manager import SessionMode, VncSessionManager
from tests.utils.waiting import eventually


@pytest.fixture
def compressed(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """記下每一次共用訊息的實際壓縮。"""
    calls: list[bytes] = []
    real = ws_shared_deflate._deflate

    def spy(data: bytes, **kwargs: object) -> bytes:
        calls.append(bytes(data))
        return real(data, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ws_shared_deflate, "_deflate", spy)
    return calls


def _connect_pair(
    client: ClientPerMessageDeflateFactory,
) -> tuple[SharedPerMessageDeflate, PerMessageDeflate]:
    """照實際握手協商出伺服器端與用戶端的壓縮元件。"""
    server_factory = SharedPerMessageDeflateFactory(
        server_max_window_bits=12,
        client_max_window_bits=12,
        compress_settings={"memLevel": 5},
    )
    offer = [
        (name, value if isinstance(value, str) else None)
        for name, value in client.get_request_params()
    ]
    response, server = server_factory.process_request_params(offer, [])
    assert isinstance(server, SharedPerMessageDeflate)
    return server, client.process_response_params(response, [])


@pytest.mark.parametrize(
    "client",
    [
        ClientPerMessageDeflateFactory(client_max_window_bits=True),
        ClientPerMessageDeflateFactory(server_max_window_bits=9),
        ClientPerMessageDeflateFactory(server_no_context_takeover=True),
    ],
    ids=["browser-default", "small-window", "no-context-takeover"],
)
@pytest.mark.parametrize("seed", range(5))
def test_mixed_shared_and_own_messages_decode_correctly(
    client: ClientPerMessageDeflateFactory, seed: int
) -> None:
    """共用與一般訊息交錯送，對方每一則都要解得出原文。"""
    rng = random.Random(seed)
    server, receiver = _connect_pair(client)
    chunks = [b"screen", b"hello world ", b"\x00\x00\xff\xff", bytes(range(60))]
    for _ in range(200):
        data = b"".join(
            rng.choice(chunks) for _ in range(rng.choice([0, 1, 5, 50, 2000]))
        )
        payload = SharedMessage(data) if rng.random() < 0.5 else data

        sent = server.encode(Frame(Opcode.BINARY, payload))

        assert sent.rsv1
        assert bytes(receiver.decode(sent).data) == data


def test_shared_message_is_compressed_once_per_window_size(
    compressed: list[bytes],
) -> None:
    message = SharedMessage(b"frame" * 1000)
    browsers = [
        _connect_pair(ClientPerMessageDeflateFactory(client_max_window_bits=True))
        for _ in range(3)
    ]
    small = _connect_pair(ClientPerMessageDeflateFactory(server_max_window_bits=9))

    for server, receiver in [*browsers, small]:
        frame = server.encode(Frame(Opcode.BINARY, message))
        assert bytes(receiver.decode(frame).data) == message

    assert len(compressed) == 2


@contextlib.asynccontextmanager
async def _serve(app: FastAPI) -> AsyncIterator[str]:
    """用正式環境同樣的預設設定開一個 uvicorn，回傳 ws:// 網址。"""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
    )
    task = asyncio.create_task(server.serve())
    try:
        await eventually(lambda: server.started, timeout=10)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def _gather_from_clients(
    url: str, count: int, receive: Callable[..., object]
) -> list[object]:
    async with contextlib.AsyncExitStack() as stack:
        clients = [
            await stack.enter_async_context(websockets.connect(url, max_size=None))
            for _ in range(count)
        ]
        return await asyncio.gather(*(receive(client) for client in clients))  # type: ignore[call-overload,no-any-return]


async def test_uvicorn_connections_share_the_compressed_message(
    compressed: list[bytes],
) -> None:
    install_shared_deflate()
    shared = SharedMessage(b"same for everyone " * 5000)
    app = FastAPI()

    @app.websocket("/ws")
    async def endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        for message in (b"own 1", shared, b"own 1 again", shared):
            await websocket.send_bytes(message)
        await websocket.close()

    async def receive(client: websockets.ClientConnection) -> list[bytes]:
        header = client.response.headers["Sec-WebSocket-Extensions"]  # type: ignore[union-attr]
        assert header.startswith("permessage-deflate")
        return [message async for message in client]  # type: ignore[misc]

    async with _serve(app) as url:
        received = await _gather_from_clients(f"{url}/ws", 4, receive)

    assert received == [[b"own 1", shared, b"own 1 again", shared]] * 4
    assert compressed == [shared]


class _Upstream:
    """已完成握手的上游；只負責吐出測試排好的畫面。"""

    def __init__(self) -> None:
        self._incoming: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, data: bytes) -> None:
        self._incoming.put_nowait(data)

    async def recv(self) -> bytes:
        return await self._incoming.get()

    async def send(self, data: bytes) -> None:
        pass

    async def close(self) -> None:
        pass


def _raw_update(size: int, fill: int) -> bytes:
    header = struct.pack(">BBHHHHHi", 0, 0, 1, 0, 0, size, size, 0)
    return header + bytes([fill]) * (size * size * 4)


async def test_classroom_frames_are_compressed_once_for_all_viewers(
    monkeypatch: pytest.MonkeyPatch, compressed: list[bytes]
) -> None:
    """全班看同一台：即時畫面與晚進來的人補的整張畫面，都只壓一次。"""
    install_shared_deflate()
    upstream = _Upstream()
    init = ServerInitInfo(
        width=64, height=64, pixel_format=PIXEL_FORMAT_32BPP, name=b"vm"
    )

    async def connect(_self: VncSessionManager, _vmid: int) -> object:
        return upstream, init

    monkeypatch.setattr(VncSessionManager, "_connect_upstream", connect)
    manager = VncSessionManager()
    session = await manager.start_session(
        vmid=100,
        mode=SessionMode.broadcast,
        class_id=uuid.uuid4(),
        started_by=uuid.uuid4(),
    )
    keyframe, delta, live = _raw_update(64, 1), _raw_update(8, 2), _raw_update(8, 3)
    # 沒有人在看時先進來的整張畫面與增量更新，之後進場的人靠快取補上
    upstream.feed(keyframe)
    upstream.feed(delta)
    state = manager._sessions[session.id]
    await eventually(lambda: len(state.keyframe_deltas) == 1)

    app = FastAPI()

    @app.websocket("/watch")
    async def endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        await manager.attach_subscriber(
            session.id, user_id=uuid.uuid4(), websocket=websocket
        )

    viewers_ready = 0

    async def watch(client: websockets.ClientConnection) -> list[bytes]:
        nonlocal viewers_ready
        for reply in (RFB_VERSION, b"\x01", b"\x01"):
            await client.send(reply)
        received: list[bytes] = []
        while live not in received:
            received.append(await client.recv())  # type: ignore[arg-type]
            if received[-1] == delta:
                viewers_ready += 1
                if viewers_ready == 3:
                    upstream.feed(live)
        return received[-3:]

    async with _serve(app) as url:
        received = await asyncio.wait_for(
            _gather_from_clients(f"{url}/watch", 3, watch), timeout=10
        )
        await manager.stop_session(session.id)

    assert received == [[keyframe, delta, live]] * 3
    assert compressed == [keyframe, delta, live]
