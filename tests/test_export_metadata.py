"""Workload metadata written once for every CLI export.

Single-run exports for plain chat and embeddings used to carry no model,
endpoint, modalities or effective prompt sequence (only endpoints with a
dedicated update block got them), which could hide workload differences
and send an imported embeddings report to the chat caveat fallback. The
metadata is now written unconditionally for single and suite exports, in
the fields the store and Compare already read. An explicitly empty prompt
is preserved for JSON endpoints (--prompt "" is sent as-is); a multipart
hint is sent only when nonempty, so an empty hint exports as no hint.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


class EmbeddingsHandler(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        EmbeddingsHandler.requests.append((self.path, body, self.headers))
        payload = json.dumps({
            "data": [{"object": "embedding", "index": 0, "embedding": [0.5, -0.25]}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class ChatHandler(BaseHTTPRequestHandler):
    """Plain chat workload: streaming SSE with visible text and usage."""

    requests = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ChatHandler.requests.append((self.path, body))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for piece in ("INVOICE", " 42"):
            self.wfile.write(
                f'data: {json.dumps({"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})}\n\n'.encode()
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


def fake_transformers():
    # The tokenizer import is faked in-process because transformers is not
    # a dashboard dependency (same pattern as the OCR chat tests).
    module = types.ModuleType("transformers")

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name, trust_remote_code=True):
            return types.SimpleNamespace(encode=lambda text, add_special_tokens=False: text.split())

    module.AutoTokenizer = AutoTokenizer
    return module


def start_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class ExportMetadataTests(unittest.TestCase):
    def run_embeddings_cli(self, output, extra=(), *, profile="default"):
        completed = subprocess.run([
            sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
            "--url", f"http://127.0.0.1:{self.server.server_address[1]}",
            "--model", "embed", "--endpoint", "/v1/embeddings",
            "--profile", profile, "--no-backend-lookup",
            "--output-json", str(output), *extra,
        ], capture_output=True, text=True, timeout=60, check=True)
        return completed

    def setUp(self):
        EmbeddingsHandler.requests = []
        self.server = start_server(EmbeddingsHandler)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def test_sends_selected_header_and_keeps_the_cluster_default_header_free(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            cases = (
                ("queue", (), "EPP-Profile"),
                ("queue", ("--profile-header", "x-llm-d-epp-profile"), "x-llm-d-epp-profile"),
                ("default", ("--profile-header", "x-llm-d-epp-profile"), None),
            )
            for profile, extra, expected in cases:
                with self.subTest(profile=profile, header=expected):
                    EmbeddingsHandler.requests.clear()
                    loads = ("--run", "1x1", "--run", "1x1") if extra else ("--run", "1x1")
                    self.run_embeddings_cli(output, (*loads, *extra), profile=profile)
                    result = json.loads(output.read_text())
                    self.assertEqual(result["profile_header"], expected)
                    self.assertEqual(len(EmbeddingsHandler.requests), len(loads) // 2)
                    for _, _, headers in EmbeddingsHandler.requests:
                        for header in ("EPP-Profile", "x-llm-d-epp-profile"):
                            values = headers.get_all(header)
                            self.assertEqual(values, [profile] if header == expected else None)

    def test_single_run_embeddings_export_carries_workload_metadata(self):
        # The original gap: a single-run embeddings export carried no
        # model, endpoint, modalities or prompts, so an imported report
        # fell through to the chat caveat fallback in Compare.
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            self.run_embeddings_cli(output, ["--prompt", "hello", "--run", "2x1"])
            result = json.loads(output.read_text())
            self.assertEqual(result["model"], "embed")
            self.assertIn("/v1/embeddings", result["endpoint"])
            self.assertEqual(result["modalities"], ["embedding"])
            self.assertEqual(result["prompts"], ["hello"])
            # A bare run dict in single mode: the run's own fields present.
            self.assertIn("valid_responses", result)

    def test_explicit_empty_prompt_is_preserved_for_json_endpoints(self):
        # --prompt "" is sent as-is by JSON endpoints, so the export must
        # record it rather than dropping it.
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            self.run_embeddings_cli(output, ["--prompt", "", "--run", "1x1"])
            result = json.loads(output.read_text())
            self.assertEqual(result["prompts"], [""])
            self.assertEqual(EmbeddingsHandler.requests[-1][1]["input"], "")

    def test_suite_export_carries_the_effective_prompt_sequence(self):
        with tempfile.TemporaryDirectory() as temp:
            prompts_file = Path(temp) / "prompts.txt"
            prompts_file.write_text("first line\n\nsecond line\n")
            output = Path(temp) / "result.json"
            self.run_embeddings_cli(
                output, ["--prompts-file", str(prompts_file), "--run", "2x1", "--run", "1x1"]
            )
            result = json.loads(output.read_text())
            # Empty lines are not requests: the effective sequence is the
            # nonempty lines, in order.
            self.assertEqual(result["prompts"], ["first line", "second line"])
            self.assertEqual(len(result["runs"]), 2)

    def test_single_run_chat_export_carries_workload_metadata(self):
        ChatHandler.requests = []
        server = start_server(ChatHandler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            argv = [
                "stream_metrics.py",
                "--url", f"http://127.0.0.1:{server.server_address[1]}",
                "--endpoint", "/v1/chat/completions",
                "--model", "chat-model", "--tokenizer", "fake-tokenizer",
                "--modalities", "text",
                "--prompt", "extract the total",
                "--no-backend-lookup",
                "--output-json", str(output),
                "--run", "2x1",
            ]
            with patch.dict(sys.modules, {"transformers": fake_transformers()}), patch.object(
                sys, "argv", argv
            ), contextlib.redirect_stdout(io.StringIO()):
                import stream_metrics as metrics
                metrics.main()
            result = json.loads(output.read_text())
        self.assertEqual(result["model"], "chat-model")
        self.assertIn("/v1/chat/completions", result["endpoint"])
        self.assertEqual(result["modalities"], ["text"])
        self.assertEqual(result["prompts"], ["extract the total"])


if __name__ == "__main__":
    unittest.main()
