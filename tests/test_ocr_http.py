"""End-to-end OCR chat-workload CLI test with a local SSE server.

Runs the real argument parsing and request path against a live HTTP server
(the tokenizer import is faked in-process because transformers is not a
dashboard dependency; the request stream itself is a real socket).
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import contextlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import stream_metrics as metrics


def make_png(width=4, height=5):
    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\xff" * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


PNG = make_png()


class Handler(BaseHTTPRequestHandler):
    requests = []
    mode = "complete"

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Handler.requests.append((self.path, self.headers.get("Accept"), body))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if Handler.mode != "complete":
            # "reasoning" streams reasoning only: a thinking model whose cap
            # is consumed before any visible answer.
            for piece in ("thinking ", "more thinking"):
                self.wfile.write(
                    f'data: {json.dumps({"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"reasoning_content": piece}, "finish_reason": None}]})}\n\n'.encode()
                )
            self.wfile.write(
                b'data: {"object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"length"}]}\n\n'
            )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        self.wfile.write(
            b'data: {"object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"INVOICE"}}]}\n\n'
        )
        self.wfile.flush()
        self.wfile.write(
            b'data: {"object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":" 42"}}]}\n\n'
        )
        self.wfile.write(
            b'data: {"object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        )
        self.wfile.write(
            b'data: {"object":"chat.completion.chunk","choices":[],"usage":{"prompt_tokens":80,"completion_tokens":2,"total_tokens":82}}\n\n'
        )
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, *args):
        pass


def start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def fake_transformers():
    module = types.ModuleType("transformers")

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name, trust_remote_code=True):
            return types.SimpleNamespace(
                encode=lambda text, add_special_tokens=False: text.split()
            )

    module.AutoTokenizer = AutoTokenizer
    return module


class HttpTests(unittest.TestCase):
    def setUp(self):
        Handler.requests = []
        Handler.mode = "complete"

    def run_cli(self, temp, extra=()):
        image = Path(temp) / "scan.png"
        image.write_bytes(PNG)
        output = Path(temp) / "result.json"
        server, _ = start_server()
        try:
            argv = [
                "stream_metrics.py",
                "--url", f"http://127.0.0.1:{server.server_address[1]}",
                "--endpoint", "/v1/chat/completions",
                "--model", "google/gemma-4-E2B-it",
                "--tokenizer", "fake-tokenizer",
                "--workload", "ocr",
                "--image", str(image),
                "--no-backend-lookup",
                "--output-json", str(output),
                "--run", "2x1",
                *extra,
            ]
            with patch.dict(sys.modules, {"transformers": fake_transformers()}), patch.object(
                sys, "argv", argv
            ), contextlib.redirect_stdout(io.StringIO()):
                metrics.main()
        finally:
            server.shutdown()
            server.server_close()
        return json.loads(output.read_text())

    def test_wire_request_carries_inline_image_and_report_provenance(self):
        with tempfile.TemporaryDirectory() as temp:
            document = self.run_cli(temp)
        self.assertEqual(len(Handler.requests), 2)
        path, accept, body = Handler.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(accept, "text/event-stream")
        content = body["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "image_url")
        self.assertTrue(content[0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(content[1], {"type": "text", "text": "Extract all text from this image."})
        self.assertEqual(body["max_tokens"], metrics.OCR_MAX_TOKENS)
        self.assertTrue(body["stream"])
        run = document.get("runs", [document])[0]
        self.assertEqual(run["valid_responses"], 2)
        self.assertEqual(run["failed_responses"], 0)
        self.assertEqual(run["metrics"]["e2e_ms"]["n"], 2)
        self.assertEqual(document["workload"], "ocr")
        self.assertEqual(document["ocr_image"]["sha256"], __import__("hashlib").sha256(PNG).hexdigest())
        self.assertEqual(document["max_tokens"], metrics.OCR_MAX_TOKENS)

    def test_reasoning_only_responses_fail_over_http(self):
        Handler.mode = "reasoning"
        with tempfile.TemporaryDirectory() as temp:
            document = self.run_cli(temp)
        run = document.get("runs", [document])[0]
        self.assertEqual(run["failed_responses"], 2)
        self.assertEqual(run["valid_responses"], 0)
        self.assertEqual(run["metrics"]["e2e_ms"]["n"], 0)
        self.assertTrue(
            all("visible answer" in (result.get("error") or "") for result in run["results"])
        )


if __name__ == "__main__":
    unittest.main()
