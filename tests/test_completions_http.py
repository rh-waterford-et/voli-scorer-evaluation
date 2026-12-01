"""End-to-end completions CLI test with a local SSE server."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Handler(BaseHTTPRequestHandler):
    requests = []
    # "complete" streams a well-formed SSE completion; "incomplete" closes
    # without a completion marker; "empty" sends only [DONE].
    mode = "complete"
    release = None

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append((self.path, self.headers.get("Accept"), self.headers.get("EPP-Profile"), request))
        if self.mode != "complete":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if self.mode == "empty":
                self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        # First chunk is flushed before the rest, so time-to-first-text is a
        # real client-observed streaming measurement, not a buffered body.
        self.wfile.write(b'data: {"object":"text_completion","choices":[{"index":0,"text":"Hello"}]}\n\n')
        self.wfile.flush()
        if self.release is not None:
            self.release.wait(timeout=5)
        self.wfile.write(b'data: {"object":"text_completion","choices":[{"index":0,"text":" there."}]}\n\n')
        self.wfile.write(b'data: {"object":"text_completion","choices":[{"index":0,"text":"","finish_reason":"stop"}]}\n\n')
        self.wfile.write(b'data: {"object":"text_completion","choices":[],"usage":{"prompt_tokens":6,"completion_tokens":3,"total_tokens":9}}\n\n')
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, *args):
        pass


def start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class HttpTests(unittest.TestCase):
    def test_real_http_suite(self):
        Handler.requests = []
        Handler.mode = "complete"
        server, thread = start_server()
        try:
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "results.json"
                completed = subprocess.run([
                    sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                    "--url", f"http://127.0.0.1:{server.server_port}", "--model", "text",
                    "--endpoint", "/v1/completions", "--profile", "default",
                    "--run", "3x2", "--run", "2x1", "--no-backend-lookup", "--output-json", str(output),
                ], capture_output=True, text=True, timeout=15, check=True)
                results = json.loads(output.read_text())
                self.assertEqual(results["modalities"], ["text"])
                self.assertEqual(results["max_tokens"], 64)
                self.assertEqual(results["prompts"],
                                 ["Say hello and introduce yourself in one sentence."])
                self.assertEqual([r["valid_responses"] for r in results["runs"]], [3, 2])
                for run in results["runs"]:
                    # Complete streams with text must enter the latency samples…
                    self.assertEqual(run["metrics"]["ttft_ms"]["n"], run["iterations"])
                    self.assertEqual(run["metrics"]["e2e_ms"]["n"], run["iterations"])
                    self.assertEqual(run["metrics"]["tpot_estimate_ms"]["n"], run["iterations"])
                self.assertEqual(len(Handler.requests), 5)
                for path, accept, profile, body in Handler.requests:
                    self.assertEqual(path, "/v1/completions")
                    self.assertEqual(accept, "text/event-stream")
                    self.assertIsNone(profile)
                    self.assertEqual(body["prompt"], "Say hello and introduce yourself in one sentence.")
                    self.assertEqual(body["max_tokens"], 64)
                    self.assertTrue(body["stream"])
                    self.assertEqual(body["stream_options"], {"include_usage": True})
                self.assertIn("Profile suite results", completed.stdout)
                self.assertIn("Text completions are streaming", completed.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_first_chunk_arrives_before_the_stream_completes(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import stream_metrics

        Handler.requests = []
        Handler.mode = "complete"
        Handler.release = threading.Event()
        server, thread = start_server()
        first_received = threading.Event()
        captured = []

        def consume():
            import urllib.request
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/v1/completions",
                data=json.dumps({"model": "text", "prompt": "hi", "stream": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                for data, _ in stream_metrics.iter_sse_events(response):
                    captured.append(data)
                    first_received.set()

        client = threading.Thread(target=consume, daemon=True)
        try:
            client.start()
            self.assertTrue(first_received.wait(timeout=3), "first event was buffered until completion")
            self.assertEqual(len(captured), 1)
            Handler.release.set()
            client.join(timeout=5)
            self.assertFalse(client.is_alive())
            self.assertEqual(captured[-1], "[DONE]")
            self.assertEqual(len(captured), 5)
        finally:
            Handler.release.set()
            client.join(timeout=5)
            server.shutdown()
            server.server_close()
            Handler.release = None
            thread.join()

    def test_broken_streams_stay_out_of_latency(self):
        for mode in ("incomplete", "empty"):
            with self.subTest(mode=mode):
                Handler.requests = []
                Handler.mode = mode
                server, thread = start_server()
                try:
                    with tempfile.TemporaryDirectory() as temp:
                        output = Path(temp) / "results.json"
                        subprocess.run([
                            sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                            "--url", f"http://127.0.0.1:{server.server_port}", "--model", "text",
                            "--endpoint", "/v1/completions", "--profile", "default",
                            "--run", "2x1", "--no-backend-lookup", "--output-json", str(output),
                        ], capture_output=True, text=True, timeout=15, check=True)
                        run = json.loads(output.read_text())
                        self.assertEqual(run["failed_responses"], 2)
                        self.assertEqual(run["valid_responses"], 0)
                        self.assertEqual(run["metrics"]["ttft_ms"]["n"], 0)
                        self.assertEqual(run["metrics"]["e2e_ms"]["n"], 0)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()


if __name__ == "__main__":
    unittest.main()
