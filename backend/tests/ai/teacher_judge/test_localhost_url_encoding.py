"""``_encode_localhost_url`` 的百分號編碼要讓 ``urlopen`` 送出合法的請求行。"""

from __future__ import annotations

import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.ai.teacher_judge.deterministic_compiler import _encode_localhost_url


def test_urlopen_receives_percent_encoded_path() -> None:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server handler name
            seen.append(self.path)
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        encoded = _encode_localhost_url(f"http://127.0.0.1:{port}/首頁")
        assert encoded == f"http://127.0.0.1:{port}/%E9%A6%96%E9%A0%81"
        with urllib.request.urlopen(urllib.request.Request(encoded), timeout=5) as resp:
            assert resp.status == 200
        assert seen == ["/%E9%A6%96%E9%A0%81"]
    finally:
        server.shutdown()
        server.server_close()
