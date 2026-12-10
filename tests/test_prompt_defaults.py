"""Per-endpoint default prompts: single source of truth and plumbing."""

import base64
import contextlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "dashboard" / "backend")]

import stream_metrics as metrics
import app as dashboard_app


class Response:
    def __init__(self, body, content_type="application/json"):
        self.body = body
        self.headers = {"Content-Type": content_type, "X-Request-Id": "response-id"}
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size=-1):
        return self.body[:size] if size >= 0 else self.body

    def __iter__(self):
        return iter(self.body.splitlines(keepends=True))


def make_png():
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b"")
    )


class PromptDefaultTests(unittest.TestCase):
    def test_map_covers_all_non_transcription_endpoints(self):
        self.assertEqual(
            set(metrics.PROMPT_DEFAULTS),
            set(metrics.ENDPOINTS) - set(metrics.TRANSCRIPTION_ENDPOINTS),
        )
        # Established default preserved for comparability with past runs.
        self.assertEqual(
            metrics.PROMPT_DEFAULTS["/v1/chat/completions"],
            "Say hello and introduce yourself in one sentence.",
        )
        # Completions reuse the same string for continuity; a raw completion
        # prompt is not wrapped in messages, so runs across the two endpoints
        # are not comparable by construction.
        self.assertEqual(
            metrics.PROMPT_DEFAULTS["/v1/completions"],
            "Say hello and introduce yourself in one sentence.",
        )
        # The rerank prompt is the query; its documents default lives in
        # RERANK_DOCUMENTS_DEFAULT and is served via /api/defaults.
        self.assertEqual(
            metrics.PROMPT_DEFAULTS["/v1/rerank"],
            "What is the capital of France?",
        )

    def test_cli_generations_default_prompt(self):
        png = make_png()
        captured = {}

        def capture(request, timeout=None):
            captured["request"] = request
            return Response(json.dumps({"data": [{"b64_json": base64.b64encode(png).decode()}]}).encode())

        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            argv = ["stream_metrics.py", "--endpoint", "/v1/images/generations", "--model", "m",
                    "--no-backend-lookup", "--output-json", str(output)]
            with patch.object(sys, "argv", argv), patch.object(
                metrics.urllib.request, "urlopen", side_effect=capture,
            ), contextlib.redirect_stdout(io.StringIO()):
                metrics.main()
            self.assertEqual(json.loads(captured["request"].data)["prompt"],
                             "A small red sailboat on calm water at dusk.")

    def test_cli_edits_default_prompt(self):
        png = make_png()
        captured = {}

        def capture(request, timeout=None):
            captured["request"] = request
            return Response(json.dumps({"data": [{"b64_json": base64.b64encode(png).decode()}]}).encode())

        with tempfile.TemporaryDirectory() as temp:
            image_path = Path(temp) / "input.png"
            image_path.write_bytes(png)
            output = Path(temp) / "result.json"
            argv = ["stream_metrics.py", "--endpoint", "/v1/images/edits", "--model", "m",
                    "--image", str(image_path),
                    "--no-backend-lookup", "--output-json", str(output)]
            with patch.object(sys, "argv", argv), patch.object(
                metrics.urllib.request, "urlopen", side_effect=capture,
            ), contextlib.redirect_stdout(io.StringIO()):
                metrics.main()
            boundary = captured["request"].get_header("Content-type").split("boundary=")[1]
            fields = {}
            for section in captured["request"].data.split(f"--{boundary}".encode())[1:-1]:
                section = section.strip(b"\r\n")
                if not section:
                    continue
                header_blob, _, value = section.partition(b"\r\n\r\n")
                if b"filename=" not in header_blob:
                    name = header_blob.decode().split('name="')[1].split('"')[0]
                    fields[name] = value.decode()
            self.assertEqual(fields["prompt"], "Make the lighting slightly warmer.")

    def test_api_serves_the_script_map(self):
        import app as dashboard_app
        self.assertEqual(dashboard_app.defaults(), {
            "prompt_defaults": metrics.PROMPT_DEFAULTS,
            "rerank_documents_default": list(metrics.RERANK_DOCUMENTS_DEFAULT),
            "audio_chat_prompt_default": metrics.AUDIO_CHAT_PROMPT_DEFAULT,
            "audio_chat_max_tokens_default": metrics.AUDIO_CHAT_MAX_TOKENS,
            "ocr_prompt_default": metrics.OCR_PROMPT_DEFAULT,
            "ocr_max_tokens_default": metrics.OCR_MAX_TOKENS,
        })


if __name__ == "__main__":
    unittest.main()
