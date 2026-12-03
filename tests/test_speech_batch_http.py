"""End-to-end batch speech CLI tests with a local server.

/v1/audio/speech/batch: one JSON request carries the whole item list (the
prompt sequence), every request sends the same ordered batch, and the
response is one JSON document with per-item results. Partial batches stay
in routing counts but are excluded from latency samples.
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


OUTPUT_WAV = make_wav_frames(800)
ZERO_FRAME_WAV = make_wav_frames(0)
PROMPTS = ["First batch item.", "Second batch item."]


class Handler(BaseHTTPRequestHandler):
    requests = []
    mode = "ok"  # ok | partial | all-error | dup-index | missing-index | bad-item | zero-frame | bad-media-type

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(length))
        self.requests.append((self.path, self.headers.get("Accept"), payload))
        items = payload.get("items", [])
        results = []
        for i in range(len(items)):
            if Handler.mode == "all-error" or (Handler.mode == "partial" and i == 1):
                results.append({"index": i, "status": "error", "error": "boom"})
                continue
            if Handler.mode == "bad-item" and i == 0:
                results.append({
                    "index": i, "status": "success",
                    "audio_data": "not-valid-base64!!", "media_type": "audio/wav",
                })
                continue
            if Handler.mode == "bad-media-type" and i == 0:
                # A numeric media_type is a malformed item, not a malformed
                # request: the valid sibling must survive.
                results.append({
                    "index": i, "status": "success",
                    "audio_data": base64.b64encode(OUTPUT_WAV).decode(),
                    "media_type": 123,
                })
                continue
            audio = ZERO_FRAME_WAV if (Handler.mode == "zero-frame" and i == 1) else OUTPUT_WAV
            results.append({
                "index": i, "status": "success",
                "audio_data": base64.b64encode(audio).decode(),
                "media_type": "audio/wav",
                "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
            })
        if Handler.mode == "dup-index" and len(results) > 1:
            results[1]["index"] = 0
        if Handler.mode == "missing-index" and results:
            results = results[:-1]
        document = json.dumps({
            "id": "speech-batch-1",
            "results": results,
            "total": len(items),
            "succeeded": sum(1 for r in results if r["status"] == "success"),
            "failed": sum(1 for r in results if r["status"] == "error"),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(document)))
        self.end_headers()
        self.wfile.write(document)

    def log_message(self, *args):
        pass


def reset_handler(mode="ok"):
    Handler.requests = []
    Handler.mode = mode


def run_cli(server_port, output, prompts_path, *extra, check=True):
    return subprocess.run(
        [
            sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
            "--url", f"http://127.0.0.1:{server_port}", "--model", "qwen3-tts",
            "--endpoint", "/v1/audio/speech/batch", "--profile", "default",
            "--prompts-file", str(prompts_path),
            "--run", "2x1", "--no-backend-lookup", "--output-json", str(output),
            *extra,
        ],
        capture_output=True, text=True, timeout=60, check=check,
    )


class BatchSpeechHttpTests(unittest.TestCase):
    def with_server(self, mode="ok"):
        reset_handler(mode)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server

    def prompts_file(self, temp, prompts=PROMPTS):
        path = Path(temp) / "items.txt"
        path.write_text("\n".join(prompts) + "\n")
        return path

    def test_every_request_sends_the_same_ordered_batch(self):
        server = self.with_server()
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            completed = run_cli(server.server_port, output, self.prompts_file(temp))
            result = json.loads(output.read_text())
            self.assertEqual(result["prompts"], PROMPTS)
            self.assertEqual(result["voice"], "vivian")
            self.assertEqual(result["response_format"], "pcm")
            self.assertEqual(result["modalities"], ["audio"])
            self.assertEqual(result["valid_responses"], 2)
            self.assertEqual(result["failed_responses"], 0)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["batch_items"], 2)
                self.assertEqual(entry["batch_succeeded"], 2)
                self.assertEqual(entry["batch_failed"], 0)
                self.assertEqual(entry["batch_audio_bytes"], 2 * len(OUTPUT_WAV))
                self.assertEqual(entry["usage"]["total_tokens"], 60)
            # Both requests carry both items, in order — the batch is fixed,
            # not cycled per request.
            self.assertEqual(len(Handler.requests), 2)
            for path, accept, payload in Handler.requests:
                self.assertEqual(path, "/v1/audio/speech/batch")
                self.assertEqual(accept, "application/json")
                self.assertEqual([item["input"] for item in payload["items"]], PROMPTS)
                self.assertEqual(payload["voice"], "vivian")
                self.assertEqual(payload["response_format"], "pcm")
                self.assertNotIn("stream", payload)
            self.assertIn("Batch speech results", completed.stdout)

    def test_partial_batches_stay_in_routing_but_not_latency(self):
        server = self.with_server(mode="partial")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["failed_responses"], 0)
            self.assertEqual(result["valid_responses"], 0)
            self.assertEqual(result["partial_batches"], 2)
            self.assertEqual(result["metrics"]["e2e_ms"]["n"], 0)
            for entry in result["results"]:
                self.assertEqual(entry["status"], "ok")
                self.assertEqual(entry["batch_succeeded"], 1)
                self.assertEqual(entry["batch_failed"], 1)

    def test_zero_validated_items_fails_the_request(self):
        server = self.with_server(mode="all-error")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["valid_responses"], 0)
            self.assertEqual(result["failed_responses"], 2)
            for entry in result["results"]:
                self.assertIn("no validated audio items", entry["error"])

    def test_duplicate_index_fails(self):
        server = self.with_server(mode="dup-index")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["failed_responses"], 2)
            for entry in result["results"]:
                self.assertIn("unique item indices", entry["error"])

    def test_missing_index_fails(self):
        server = self.with_server(mode="missing-index")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["failed_responses"], 2)
            for entry in result["results"]:
                self.assertIn("one result per item", entry["error"])

    def test_invalid_audio_items_count_as_failed_items(self):
        # One item has invalid base64, one a zero-frame WAV: both count as
        # failed items, so the batch is partial rather than failed.
        server = self.with_server(mode="bad-item")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["failed_responses"], 0)
            self.assertEqual(result["partial_batches"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["batch_succeeded"], 1)
                self.assertEqual(entry["batch_failed"], 1)
        server2 = self.with_server(mode="zero-frame")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server2.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["partial_batches"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["batch_failed"], 1)

    def test_item_cap_guard(self):
        with tempfile.TemporaryDirectory() as temp:
            prompts = self.prompts_file(temp, [f"item {i}" for i in range(33)])
            completed = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                    "--url", "http://127.0.0.1:1", "--model", "qwen3-tts",
                    "--endpoint", "/v1/audio/speech/batch", "--profile", "default",
                    "--prompts-file", str(prompts),
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("1-32 items", completed.stderr)


    def test_malformed_media_type_is_an_item_failure(self):
        # A numeric media_type must not raise past the item loop and fail
        # the whole request; the valid sibling item keeps the batch partial.
        server = self.with_server(mode="bad-media-type")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["failed_responses"], 0)
            self.assertEqual(result["partial_batches"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["status"], "ok")
                self.assertEqual(entry["batch_succeeded"], 1)
                self.assertEqual(entry["batch_failed"], 1)

    def test_zero_success_batch_records_counts_before_failing(self):
        server = self.with_server(mode="all-error")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            run_cli(server.server_port, output, self.prompts_file(temp), check=False)
            result = json.loads(output.read_text())
            self.assertEqual(result["failed_responses"], 2)
            for entry in result["results"]:
                self.assertEqual(entry["status"], "failed")
                self.assertIn("no validated audio items", entry["error"])
                # The derived counts survive the failure: 0/N validated.
                self.assertEqual(entry["batch_items"], 2)
                self.assertEqual(entry["batch_succeeded"], 0)
                self.assertEqual(entry["batch_failed"], 2)

    def test_suite_summary_shows_partial_count(self):
        server = self.with_server(mode="partial")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            completed = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                    "--url", f"http://127.0.0.1:{server.server_port}", "--model", "qwen3-tts",
                    "--endpoint", "/v1/audio/speech/batch", "--profile", "default",
                    "--prompts-file", str(self.prompts_file(temp)),
                    "--run", "2x1", "--run", "1x1",
                    "--no-backend-lookup", "--output-json", str(output),
                ],
                capture_output=True, text=True, timeout=60, check=True,
            )
            self.assertIn("(2 partial)", completed.stdout)
            self.assertIn("(1 partial)", completed.stdout)


class DashboardBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_run_records_batch_provenance(self):
        reset_handler()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                store = RunStore(Path(temp))
                manager = RunManager(store)
                payload = {
                    "name": "batch speech",
                    "params": {
                        "endpoint": "/v1/audio/speech/batch", "model": "qwen3-tts",
                        "profiles": ["default"],
                        "url": f"http://127.0.0.1:{server.server_port}",
                        "prompts_text": "\n".join(PROMPTS),
                        "no_backend_lookup": True,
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
                    self.assertTrue((results["endpoint"] or "").endswith("/v1/audio/speech/batch"))
                    self.assertEqual(results["prompts"], PROMPTS)
                    self.assertEqual(results["voice"], "vivian")
                    self.assertEqual(results["response_format"], "pcm")
                    self.assertEqual(results["runs"][0]["metrics"]["e2e_ms"]["n"], 2)
                    for _, _, request_payload in Handler.requests:
                        self.assertEqual([item["input"] for item in request_payload["items"]], PROMPTS)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
