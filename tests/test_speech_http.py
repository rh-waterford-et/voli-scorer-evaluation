"""End-to-end speech CLI tests with a local server.

Covers the streaming SSE mode (backfill: speech HTTP handling had no test
file) and the non-streaming complete-audio-body mode: request shape,
response validation tiers, metrics, provenance recording, and the argparse
guard.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import asyncio
import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT / "dashboard" / "backend"))
from runner import RunManager
from store import RunStore
import app as dashboard_app


def make_wav_frames(frames, sample_rate=8000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(b"\x00\x00" * frames)
    return buffer.getvalue()


def make_wav(seconds=1.0, sample_rate=8000):
    return make_wav_frames(int(sample_rate * seconds), sample_rate)


OUTPUT_WAV = make_wav()
ZERO_FRAME_WAV = make_wav_frames(0)  # 44-byte header, no audio frames
ONE_FRAME_WAV = make_wav_frames(1)  # valid; duration rounds to 0.0 ms
PCM_BODY = b"\x00\x01" * 800
MP3_LIKE_PCM = b"\xff\xff" + b"\x00" * 100  # valid PCM, mp3-like sync prefix
USAGE_HEADERS = {
    "x-vllm-omni-input-tokens": "18",
    "x-vllm-omni-output-tokens": "77",
    "x-vllm-omni-total-tokens": "95",
}


class Handler(BaseHTTPRequestHandler):
    requests = []
    respond_sse = False
    response_status = 200
    response_content_type = "audio/wav"
    response_body = OUTPUT_WAV
    usage_headers = {}

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = self.rfile.read(length)
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        self.requests.append((self.path, self.headers.get("Accept"), payload))
        if self.respond_sse:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk = base64.b64encode(b"\x01\x02\x03").decode()
            self.wfile.write(
                f'data: {json.dumps({"type": "speech.audio.delta", "audio": chunk})}\n\n'.encode()
            )
            self.wfile.write(
                f'data: {json.dumps({"type": "speech.audio.done", "usage": {"input_tokens": 18, "output_tokens": 77, "total_tokens": 95}})}\n\n'.encode()
            )
            self.wfile.flush()
            return
        self.send_response(self.response_status)
        self.send_header("Content-Type", self.response_content_type)
        for key, value in self.usage_headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(self.response_body)))
        self.end_headers()
        self.wfile.write(self.response_body)

    def log_message(self, *args):
        pass


def reset_handler(**config):
    Handler.requests = []
    Handler.respond_sse = False
    Handler.response_status = 200
    Handler.response_content_type = "audio/wav"
    Handler.response_body = OUTPUT_WAV
    Handler.usage_headers = {}
    for key, value in config.items():
        setattr(Handler, key, value)


def run_cli(server_port, output, *extra, check=True):
    return subprocess.run(
        [
            sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
            "--url", f"http://127.0.0.1:{server_port}", "--model", "qwen3-tts",
            "--endpoint", "/v1/audio/speech", "--profile", "default",
            "--run", "2x1", "--no-backend-lookup", "--output-json", str(output),
            *extra,
        ],
        capture_output=True, text=True, timeout=60, check=check,
    )


class SpeechHttpTests(unittest.TestCase):
    def with_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server

    def test_export_records_default_voice_and_format(self):
        # Voice and format are pinned and recorded like batch speech: the
        # export must carry the effective values, and they must match what
        # was actually sent.
        Handler.requests = []
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream")
            result = json.loads(output.read_text())
            self.assertEqual(result["voice"], "vivian")
            self.assertEqual(result["response_format"], "pcm")
            for path, accept, payload in Handler.requests:
                self.assertEqual(payload["voice"], "vivian")
                self.assertEqual(payload["response_format"], "pcm")

    def test_export_records_explicit_voice_and_format(self):
        Handler.requests = []
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output,
                    "--no-speech-stream", "--voice", "alloy", "--audio-format", "wav")
            result = json.loads(output.read_text())
            self.assertEqual(result["voice"], "alloy")
            self.assertEqual(result["response_format"], "wav")
            for path, accept, payload in Handler.requests:
                self.assertEqual(payload["voice"], "alloy")
                self.assertEqual(payload["response_format"], "wav")

    def test_non_streaming_complete_audio_body(self):
        reset_handler(usage_headers=dict(USAGE_HEADERS))
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            completed = run_cli(server.server_port, output, "--no-speech-stream")
            result = json.loads(output.read_text())
            self.assertIs(result["speech_stream"], False)
            self.assertEqual(result["modalities"], ["audio"])
            self.assertEqual(result["valid_responses"], 2)
            self.assertEqual(result["failed_responses"], 0)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 2)
            self.assertEqual(result["metrics"]["ttfa_ms"]["n"], 0)
            for entry in result["results"]:
                self.assertEqual(entry["speech_audio_bytes"], len(OUTPUT_WAV))
                self.assertEqual(entry["speech_audio_format"], "wav")
                self.assertEqual(entry["speech_audio_content_type"], "audio/wav")
                self.assertEqual(entry["usage"]["total_tokens"], 95)
                self.assertIsNone(entry["ttfa_ms"])
                self.assertEqual(entry["audio_chunks"], 0)
                self.assertEqual(entry["missing_modalities"], [])
            for path, accept, payload in Handler.requests:
                self.assertEqual(path, "/v1/audio/speech")
                self.assertEqual(accept, "audio/*")
                self.assertNotIn("stream", payload)
                self.assertNotIn("stream_format", payload)
                self.assertEqual(payload["voice"], "vivian")
                self.assertEqual(payload["response_format"], "pcm")
            self.assertIn("Speech output is non-streaming", completed.stdout)

    def test_non_streaming_pcm_relies_on_content_type(self):
        # Raw PCM has no signature; the audio/* Content-Type carries it.
        reset_handler(response_content_type="audio/pcm", response_body=PCM_BODY)
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream")
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["speech_audio_bytes"], len(PCM_BODY))
                self.assertEqual(entry["speech_audio_format"], "pcm")

    def test_generic_content_type_needs_signature(self):
        reset_handler(response_content_type="application/octet-stream", response_body=OUTPUT_WAV)
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream")
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["speech_audio_format"], "wav")

    def test_html_gateway_page_contributes_no_latency_samples(self):
        # A 200 HTML page must not make a broken profile look fast.
        reset_handler(
            response_content_type="text/html",
            response_body=b"<html><body><h1>503 Service Unavailable</h1></body></html>",
        )
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            completed = run_cli(server.server_port, output, "--no-speech-stream", check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 0)
            self.assertEqual(result["failed_responses"], 2)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 0)
            for entry in result["results"]:
                self.assertIn("expected audio data", entry["error"])
                self.assertEqual(entry["missing_modalities"], [])

    def test_sse_response_rejected_in_non_streaming_mode(self):
        # A server that streams despite the non-streaming request fails
        # loudly instead of passing as a latency sample.
        reset_handler(respond_sse=True)
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream", check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 0)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 0)
            for entry in result["results"]:
                self.assertIn("expected audio data", entry["error"])

    def test_empty_audio_body_fails(self):
        reset_handler(response_body=b"")
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream", check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 0)
            for entry in result["results"]:
                self.assertIn("no audio data", entry["error"])

    def test_zero_frame_wav_contributes_no_latency_samples(self):
        # A WAV header with zero audio frames is no audio: a pod that
        # produced nothing must not look fast.
        reset_handler(response_body=ZERO_FRAME_WAV)
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream", check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 0)
            self.assertEqual(result["failed_responses"], 2)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 0)
            for entry in result["results"]:
                self.assertIn("no audio frames", entry["error"])

    def test_one_frame_wav_is_a_valid_sample(self):
        # Regression: wav_duration rounds to milliseconds, so a valid
        # one-frame WAV (0.125 ms at 8 kHz) reads as zero-length. The
        # frame count is checked directly instead.
        reset_handler(response_body=ONE_FRAME_WAV)
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream")
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 2)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["speech_audio_format"], "wav")
                self.assertEqual(entry["speech_audio_bytes"], len(ONE_FRAME_WAV))

    def test_declared_pcm_is_never_mislabeled_as_mp3(self):
        # Valid PCM can start with mp3-like sync bytes; the declared
        # Content-Type names the format, sniffing only backs a missing or
        # generic type.
        reset_handler(response_content_type="audio/pcm", response_body=MP3_LIKE_PCM)
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream")
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["speech_audio_format"], "pcm")
                self.assertEqual(entry["speech_audio_bytes"], len(MP3_LIKE_PCM))

    def test_json_error_body_fails(self):
        reset_handler(
            response_content_type="application/json",
            response_body=json.dumps({"error": {"message": "TTS model did not produce audio"}}).encode(),
        )
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, "--no-speech-stream", check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 0)
            for entry in result["results"]:
                self.assertIn("TTS model did not produce audio", entry["error"])

    def test_streaming_mode_still_works(self):
        reset_handler(respond_sse=True)
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            completed = run_cli(server.server_port, output)
            result = json.loads(output.read_text())
            self.assertIs(result["speech_stream"], True)
            self.assertEqual(result["valid_responses"], 2)
            self.assertEqual(result["metrics"]["ttfa_ms"]["n"], 2)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 2)
            for entry in result["results"]:
                self.assertIsNone(entry["speech_audio_bytes"])
                self.assertEqual(entry["usage"]["total_tokens"], 95)
            for path, accept, payload in Handler.requests:
                self.assertEqual(accept, "text/event-stream")
                self.assertIs(payload["stream"], True)
                self.assertEqual(payload["stream_format"], "sse")
            self.assertIn("Speech output is streaming", completed.stdout)

    def test_no_speech_stream_flag_guard(self):
        completed = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                "--url", "http://127.0.0.1:1", "--model", "m",
                "--endpoint", "/v1/embeddings", "--profile", "default",
                "--no-speech-stream",
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("--no-speech-stream applies only to /v1/audio/speech", completed.stderr)


class DashboardNonStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_run_preserves_explicit_false(self):
        reset_handler()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                store = RunStore(Path(temp))
                manager = RunManager(store)
                payload = {
                    "name": "speech non-streaming",
                    "params": {
                        "endpoint": "/v1/audio/speech", "model": "qwen3-tts",
                        "profiles": ["default"],
                        "url": f"http://127.0.0.1:{server.server_port}",
                        "no_backend_lookup": True, "speech_stream": False,
                        "runs": [{"iterations": 2, "concurrency": 1}],
                    },
                }
                body = json.dumps(payload).encode()
                scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "POST", "scheme": "http", "path": "/api/runs", "raw_path": b"/api/runs",
                    "query_string": b"", "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode())], "client": ("127.0.0.1", 1234),
                    "server": ("localhost", 80), "root_path": ""}
                messages = []

                async def receive():
                    return {"type": "http.request", "body": body, "more_body": False}

                async def send(message):
                    messages.append(message)

                with patch.object(dashboard_app, "manager", manager), patch.object(dashboard_app, "store", store):
                    await dashboard_app.app(scope, receive, send)
                    self.assertEqual(next(m["status"] for m in messages if m["type"] == "http.response.start"), 200)
                    run_id = json.loads(next(m["body"] for m in messages if m["type"] == "http.response.body"))["id"]
                    run = manager.get(run_id)
                    for _ in range(150):
                        if run.status not in ("queued", "running"):
                            break
                        await asyncio.sleep(0.1)
                    self.assertEqual(run.status, "completed")
                    results = store.load_results(run.meta)
                    # An explicit False must survive the merge, not fall back
                    # to the params or the streaming default.
                    self.assertIs(results["speech_stream"], False)
                    self.assertEqual(results["runs"][0]["metrics"]["e2e_ms"]["n"], 2)
                    self.assertEqual(results["runs"][0]["metrics"]["ttfa_ms"]["n"], 0)
                    for _, _, request_payload in Handler.requests:
                        self.assertNotIn("stream", request_payload)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
