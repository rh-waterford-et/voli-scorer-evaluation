"""Wire-level checks for audio-in chat and streamed tool calls."""
import base64
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "dashboard" / "backend")]

import stream_metrics as metrics
from bench import RunParams
from report_html import render_run_html
from store import normalize_output


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.payloads.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        mode = len(self.server.payloads)
        deltas = [{"reasoning": "Thinking"}]
        if mode in (1, 2, 5):
            deltas += [
                {"tool_calls": [{"index": 0, "function": {"name": "get_weather", "arguments": '{"location":'}}]},
                {"tool_calls": [{"index": 0, "function": {"arguments": '"Cork"}' if mode in (1, 5) else 'oops'}}]},
            ]
        if mode in (2, 4):
            deltas.append({"content": "Weather"})
        if mode == 5:
            deltas.append({"content": "Let me check"})
        events = [{"choices": [{"index": 0, "delta": delta}]} for delta in deltas]
        events += [
            {"choices": [{"delta": {}, "finish_reason": "tool_calls" if mode not in (3, 4) else "stop"}]},
            {"choices": [], "usage": {"completion_tokens": 12}},
        ]
        for event in events:
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *_):
        pass


class AudioChatTests(unittest.TestCase):
    def test_streaming_tool_outcomes_and_export(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.payloads = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as temp:
            wav = Path(temp) / "sample.wav"
            with wave.open(str(wav), "wb") as output:
                output.setparams((1, 2, 8000, 0, "NONE", ""))
                output.writeframes(b"\0\0" * 800)
            tools = Path(temp) / "tools.json"
            tools.write_text(json.dumps(metrics.AUDIO_CHAT_TOOLS[:1]))
            result = Path(temp) / "result.json"
            argv = [
                "stream_metrics.py", "--endpoint", "/v1/chat/completions", "--workload", "audio",
                "--audio", str(wav), "--tools-file", str(tools), "--run", "5x1", "--output-json", str(result),
                "--url", f"http://127.0.0.1:{server.server_port}", "--no-backend-lookup",
            ]
            with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
                metrics.main()
            document = json.loads(result.read_text())
            payload = server.payloads[0]
            self.assertEqual(base64.b64decode(payload["messages"][0]["content"][1]["input_audio"]["data"]),
                             wav.read_bytes())
        self.assertEqual(payload["tools"], metrics.AUDIO_CHAT_TOOLS[:1])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertEqual(document["chat_tools"], payload["tools"])
        self.assertEqual(document["chat_audio"]["duration_seconds"], 0.1)
        self.assertEqual(len(document["chat_audio"]["sha256"]), 64)
        normalized = normalize_output(document)
        self.assertEqual(normalized["workload"], "audio")
        run = normalized["runs"][0]
        outcomes = run["results"]
        self.assertEqual([item["status"] for item in outcomes], ["ok", "failed", "failed", "ok", "ok"])
        self.assertEqual(outcomes[0]["tool_calls"], [
            {"name": "get_weather", "arguments_valid": True, "known_tool": True},
        ])
        self.assertEqual(outcomes[0]["finish_reason"], "tool_calls")
        self.assertEqual(run["metrics"]["ttft_ms"]["n"], 3)
        self.assertEqual(outcomes[0]["tpot_basis"], "server completion tokens")
        self.assertFalse(outcomes[1]["tool_calls"][0]["arguments_valid"])
        self.assertEqual(outcomes[2]["tool_call_count"], 0)
        html = render_run_html({"name": "Audio test", "status": "completed", "results": normalized})
        self.assertIn("Audio-in chat", html)
        self.assertIn("sample.wav", html)
        self.assertIn("get_weather", html)
        self.assertIn("Tool calls:", html)
        self.assertNotIn("Cork", html)

    def test_dashboard_argv_excludes_plain_chat_modalities(self):
        params = RunParams(endpoint="/v1/chat/completions", workload="audio", input_file="input.wav", profiles=["default"])
        argv = params.common_argv(Path("results.json"), None)
        self.assertEqual(argv[argv.index("--workload") + 1], "audio")
        self.assertEqual(argv[argv.index("--audio") + 1], "input.wav")
        self.assertNotIn("--modalities", argv)
