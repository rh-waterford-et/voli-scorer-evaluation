"""End-to-end translation CLI tests with a local multipart-parsing server.

Mirrors test_transcriptions_http.py for /v1/audio/translations: the same
machinery, a different route. Streaming uses the translation.chunk events
with choices[].delta.content that vLLM's shared speech-to-text stream
generator emits, ending in [DONE].
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import asyncio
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

INPUT_WAV = None


def make_wav(seconds=1.5, sample_rate=8000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(b"\x00\x00" * int(sample_rate * seconds))
    return buffer.getvalue()


INPUT_WAV = make_wav(1.5)

sys.path.insert(0, str(ROOT / "dashboard" / "backend"))
from runner import RunManager
from store import RunStore
import app as dashboard_app


class Handler(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = self.rfile.read(length)
        boundary = self.headers["Content-Type"].split("boundary=")[1].strip()
        fields, files = {}, {}
        for section in body.split(f"--{boundary}".encode())[1:-1]:
            section = section.strip(b"\r\n")
            if not section:
                continue
            header_blob, _, value = section.partition(b"\r\n\r\n")
            disposition = header_blob.decode()
            name = disposition.split('name="')[1].split('"')[0]
            if "filename=" in disposition:
                files[name] = (disposition.split('filename="')[1].split('"')[0], value)
            else:
                fields[name] = value.decode()
        self.requests.append((self.path, self.headers.get("Accept"), fields, files))
        if fields.get("stream") == "true":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'event: translation.chunk\n')
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n')
            self.wfile.flush()
            self.wfile.write(b'event: translation.chunk\n')
            self.wfile.write(b'data: {"choices":[{"delta":{"content":" world"}}]}\n\n')
            self.wfile.flush()
            self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
            return
        response = json.dumps({"text": "Hello world"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        pass


def run_cli(server_port, output, *extra, check=True):
    return subprocess.run(
        [
            sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
            "--url", f"http://127.0.0.1:{server_port}", "--model", "whisper",
            "--endpoint", "/v1/audio/translations", "--profile", "default",
            "--run", "2x1", "--no-backend-lookup", "--output-json", str(output),
            *extra,
        ],
        capture_output=True, text=True, timeout=60, check=check,
    )


class TranslationHttpTests(unittest.TestCase):
    def with_server(self):
        Handler.requests = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server

    def test_batch_cli_run(self):
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            audio_path = Path(temp) / "clip.wav"
            audio_path.write_bytes(INPUT_WAV)
            output = Path(temp) / "result.json"
            completed = run_cli(server.server_port, output, "--audio", str(audio_path))
            result = json.loads(output.read_text())
            self.assertIs(result["transcription_stream"], False)
            self.assertIsNone(result["language"])
            self.assertEqual(result["modalities"], ["transcription"])
            self.assertEqual(result["transcribe_audio"]["name"], "clip.wav")
            self.assertEqual(result["valid_responses"], 2)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 2)
            self.assertEqual(result["metrics"]["ttft_ms"]["n"], 0)
            self.assertTrue(all(r["text"] == "Hello world" for r in result["results"]))
            self.assertTrue(all(r["transcript_chars"] == len("Hello world") for r in result["results"]))
            for path, accept, fields, files in Handler.requests:
                self.assertEqual(path, "/v1/audio/translations")
                self.assertEqual(accept, "application/json")
                self.assertEqual(fields["model"], "whisper")
                self.assertEqual(fields["response_format"], "json")
                self.assertNotIn("language", fields)
                self.assertNotIn("prompt", fields)
                self.assertNotIn("stream", fields)
                self.assertEqual(files["file"], ("clip.wav", INPUT_WAV))
            self.assertIn("Translation results", completed.stdout)
            self.assertIn("Translation output is non-streaming", completed.stdout)

    def test_streaming_cli_run(self):
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            audio_path = Path(temp) / "clip.wav"
            audio_path.write_bytes(INPUT_WAV)
            output = Path(temp) / "result.json"
            completed = run_cli(server.server_port, output, "--audio", str(audio_path),
                                "--transcription-stream")
            result = json.loads(output.read_text())
            self.assertIs(result["transcription_stream"], True)
            self.assertEqual(result["valid_responses"], 2)
            self.assertEqual(result["metrics"]["ttft_ms"]["n"], 2)
            self.assertTrue(all(r["text"] == "Hello world" for r in result["results"]))
            for _, accept, fields, _ in Handler.requests:
                self.assertEqual(accept, "text/event-stream")
                self.assertEqual(fields["stream"], "true")
            self.assertIn("Translation output is streaming", completed.stdout)

    def test_language_is_rejected_for_translations(self):
        with tempfile.TemporaryDirectory() as temp:
            audio_path = Path(temp) / "clip.wav"
            audio_path.write_bytes(INPUT_WAV)
            completed = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                    "--url", "http://127.0.0.1:1", "--model", "whisper",
                    "--endpoint", "/v1/audio/translations", "--profile", "default",
                    "--audio", str(audio_path), "--language", "fr",
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("--language is supported by this tool only for /v1/audio/transcriptions", completed.stderr)

    def test_audio_is_required_for_translations(self):
        completed = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                "--url", "http://127.0.0.1:1", "--model", "whisper",
                "--endpoint", "/v1/audio/translations", "--profile", "default",
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("--audio is required for /v1/audio/translations runs", completed.stderr)


class DashboardTranslationTests(unittest.IsolatedAsyncioTestCase):
    async def test_uploaded_file_runs_through_dashboard(self):
        Handler.requests = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                store = RunStore(Path(temp))
                manager = RunManager(store)
                params = {"params": {"endpoint": "/v1/audio/translations", "model": "whisper",
                    "profiles": ["default"], "url": f"http://127.0.0.1:{server.server_port}",
                    "no_backend_lookup": True,
                    "runs": [{"iterations": 2, "concurrency": 1}]}}
                boundary = "dashboard-audio-test"
                body = (f'--{boundary}\r\nContent-Disposition: form-data; name="params"\r\n\r\n'
                    f'{json.dumps(params)}\r\n--{boundary}\r\n'
                    'Content-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
                    'Content-Type: audio/wav\r\n\r\n').encode() + INPUT_WAV + f"\r\n--{boundary}--\r\n".encode()
                scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "POST", "scheme": "http", "path": "/api/runs", "raw_path": b"/api/runs",
                    "query_string": b"", "headers": [(b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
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
                    self.assertTrue((results["endpoint"] or "").endswith("/v1/audio/translations"))
                    self.assertIsNone(results["language"])
                    self.assertEqual(results["runs"][0]["metrics"]["e2e_ms"]["n"], 2)
                    for _, _, fields, files in Handler.requests:
                        self.assertNotIn("language", fields)
                        self.assertEqual(files["file"], ("clip.wav", INPUT_WAV))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
