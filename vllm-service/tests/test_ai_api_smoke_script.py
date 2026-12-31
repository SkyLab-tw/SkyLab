from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "verify-ai-api-cutover.sh"
)


@pytest.mark.skipif(os.name == "nt", reason="Deployment smoke script runs on Linux")
def test_smoke_checks_each_unique_public_model() -> None:
    requested_models: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return None

        def _send_json(self, payload: dict[str, object]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            assert self.path == "/api/v1/ai-proxy/models"
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {"id": "node-a"},
                        {"id": "node-b"},
                        {"id": "node-a"},
                    ],
                }
            )

        def do_POST(self) -> None:
            assert self.path == "/api/v1/ai-proxy/chat/completions"
            assert self.headers["Authorization"] == "Bearer ccai_test"
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            assert payload["max_tokens"] == 8
            assert payload["stream"] is False
            requested_models.append(payload["model"])
            self._send_json(
                {
                    "object": "chat.completion",
                    "model": payload["model"],
                    "choices": [
                        {"message": {"role": "assistant", "content": "OK"}}
                    ],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    },
                }
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {
            **os.environ,
            "AI_API_PUBLIC_BASE_URL": (
                f"http://127.0.0.1:{server.server_port}/api/v1"
            ),
            "AI_API_SMOKE_KEY": "ccai_test",
            "AI_API_SMOKE_PYTHON": sys.executable,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 0, result.stderr
    assert requested_models == ["node-a", "node-b"]
    assert "passed for all 2 public models" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="Deployment smoke script runs on Linux")
def test_smoke_continues_after_one_public_model_fails() -> None:
    requested_models: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return None

        def _send_json(self, payload: dict[str, object], status: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            assert self.path == "/api/v1/ai-proxy/models"
            self._send_json(
                {
                    "object": "list",
                    "data": [{"id": "broken"}, {"id": "healthy"}],
                }
            )

        def do_POST(self) -> None:
            assert self.path == "/api/v1/ai-proxy/chat/completions"
            assert self.headers["Authorization"] == "Bearer ccai_test"
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            requested_models.append(payload["model"])
            if payload["model"] == "broken":
                self._send_json({"error": {"message": "model unavailable"}}, 503)
                return
            self._send_json(
                {
                    "object": "chat.completion",
                    "model": payload["model"],
                    "choices": [
                        {"message": {"role": "assistant", "content": "OK"}}
                    ],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    },
                }
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {
            **os.environ,
            "AI_API_PUBLIC_BASE_URL": (
                f"http://127.0.0.1:{server.server_port}/api/v1"
            ),
            "AI_API_SMOKE_KEY": "ccai_test",
            "AI_API_SMOKE_PYTHON": sys.executable,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode != 0
    assert requested_models == ["broken", "healthy"]
    assert "Passed: healthy" in result.stdout
    assert "failed for 1/2 public models: broken" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Deployment smoke script runs on Linux")
def test_smoke_uses_embeddings_for_model_list_marked_embedding() -> None:
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return None

        def _send_json(self, payload: dict[str, object]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            assert self.path == "/api/v1/ai-proxy/models"
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {"id": "chat-model"},
                        {
                            "id": "BIRC-Embedding",
                            "model_info": {
                                "mode": "embedding",
                                "supported_endpoints": ["/v1/embeddings"],
                            },
                        },
                    ],
                }
            )

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            requests.append((self.path, payload["model"]))
            if self.path == "/api/v1/ai-proxy/embeddings":
                assert payload["input"] == "OK"
                self._send_json(
                    {"data": [{"embedding": [0.1, 0.2, 0.3]}], "usage": {}}
                )
            else:
                assert self.path == "/api/v1/ai-proxy/chat/completions"
                self._send_json(
                    {
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {},
                    }
                )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {
            **os.environ,
            "AI_API_PUBLIC_BASE_URL": (
                f"http://127.0.0.1:{server.server_port}/api/v1"
            ),
            "AI_API_SMOKE_KEY": "ccai_test",
            "AI_API_SMOKE_PYTHON": sys.executable,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 0, result.stderr
    assert requests == [
        ("/api/v1/ai-proxy/chat/completions", "chat-model"),
        ("/api/v1/ai-proxy/embeddings", "BIRC-Embedding"),
    ]
    assert "Checking embeddings: BIRC-Embedding" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="Deployment smoke script runs on Linux")
def test_smoke_uses_embeddings_for_models_listed_in_env() -> None:
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return None

        def _send_json(self, payload: dict[str, object]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            # Id-only list: no mode field to classify from.
            self._send_json(
                {"data": [{"id": "chat-model"}, {"id": "embed-only"}]}
            )

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            requests.append((self.path, payload["model"]))
            if self.path == "/api/v1/ai-proxy/embeddings":
                self._send_json({"data": [{"embedding": [1.0]}]})
            else:
                self._send_json(
                    {
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                        "usage": {},
                    }
                )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {
            **os.environ,
            "AI_API_PUBLIC_BASE_URL": (
                f"http://127.0.0.1:{server.server_port}/api/v1"
            ),
            "AI_API_SMOKE_KEY": "ccai_test",
            "AI_API_SMOKE_PYTHON": sys.executable,
            "AI_API_SMOKE_EMBEDDING_MODELS": "embed-only, other-embed",
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 0, result.stderr
    assert requests == [
        ("/api/v1/ai-proxy/chat/completions", "chat-model"),
        ("/api/v1/ai-proxy/embeddings", "embed-only"),
    ]


@pytest.mark.skipif(os.name == "nt", reason="Deployment smoke script runs on Linux")
def test_smoke_reports_embedding_failure_without_stopping_chat_checks() -> None:
    requested_models: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return None

        def _send_json(self, payload: dict[str, object], status: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._send_json({"data": [{"id": "embed-broken"}, {"id": "healthy"}]})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            requested_models.append(payload["model"])
            if self.path == "/api/v1/ai-proxy/embeddings":
                self._send_json({"error": {"message": "embedding unavailable"}}, 503)
                return
            self._send_json(
                {
                    "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                    "usage": {},
                }
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {
            **os.environ,
            "AI_API_PUBLIC_BASE_URL": (
                f"http://127.0.0.1:{server.server_port}/api/v1"
            ),
            "AI_API_SMOKE_KEY": "ccai_test",
            "AI_API_SMOKE_PYTHON": sys.executable,
            "AI_API_SMOKE_EMBEDDING_MODELS": "embed-broken",
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode != 0
    assert requested_models == ["embed-broken", "healthy"]
    assert "Passed: healthy" in result.stdout
    assert "failed for 1/2 public models: embed-broken" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Deployment smoke script runs on Linux")
def test_smoke_uses_embeddings_when_only_supported_endpoints_mark_it() -> None:
    # No mode field anywhere: an embeddings-only supported_endpoints list
    # (and no chat endpoint) is enough to pick the embeddings endpoint.
    requests: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return None

        def _send_json(self, payload: dict[str, object]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._send_json(
                {
                    "data": [
                        {"id": "chat-model"},
                        {
                            "id": "embed-only",
                            "supported_endpoints": ["/v1/embeddings"],
                        },
                    ]
                }
            )

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            requests.append((self.path, payload["model"]))
            if self.path == "/api/v1/ai-proxy/embeddings":
                self._send_json({"data": [{"embedding": [0.5]}]})
            else:
                self._send_json(
                    {
                        "choices": [
                            {"message": {"role": "assistant", "content": "OK"}}
                        ],
                        "usage": {},
                    }
                )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {
            **os.environ,
            "AI_API_PUBLIC_BASE_URL": (
                f"http://127.0.0.1:{server.server_port}/api/v1"
            ),
            "AI_API_SMOKE_KEY": "ccai_test",
            "AI_API_SMOKE_PYTHON": sys.executable,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 0, result.stderr
    assert requests == [
        ("/api/v1/ai-proxy/chat/completions", "chat-model"),
        ("/api/v1/ai-proxy/embeddings", "embed-only"),
    ]
    assert "Checking embeddings: embed-only" in result.stdout
