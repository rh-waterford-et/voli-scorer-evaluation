"""End-to-end rerank CLI and dashboard tests with a local HTTP server."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT / "dashboard" / "backend"))
from runner import RunManager
from store import RunStore
import app as dashboard_app

DOCUMENTS = [
    "The capital of Brazil is Brasilia.",
    "The capital of France is Paris.",
    "Horses and cows are both animals.",
]


def rerank_response(documents):
    order = sorted(range(len(documents)), key=lambda i: -[0.9, 0.99, 0.1][i])
    results = [{"index": index, "relevance_score": [0.9, 0.99, 0.1][index],
                "document": {"text": documents[index]}} for index in order]
    return json.dumps({"id": "rerank-1", "model": "rerank", "usage": {"total_tokens": 56},
                       "results": results}).encode()


class Handler(BaseHTTPRequestHandler):
    requests = []
    # "complete" answers every document; "empty" returns no results.
    mode = "complete"

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append((self.path, self.headers.get("Accept"), self.headers.get("EPP-Profile"), request))
        if self.mode == "empty":
            body = json.dumps({"id": "rerank-1", "model": "rerank", "results": []}).encode()
        else:
            body = rerank_response(request["documents"])
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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
                    "--url", f"http://127.0.0.1:{server.server_port}", "--model", "rerank",
                    "--endpoint", "/v1/rerank", "--profile", "default",
                    "--run", "3x2", "--run", "2x1", "--no-backend-lookup", "--output-json", str(output),
                ], capture_output=True, text=True, timeout=15, check=True)
                results = json.loads(output.read_text())
                self.assertEqual(results["modalities"], ["rerank"])
                self.assertEqual(results["prompts"], ["What is the capital of France?"])
                self.assertEqual(results["rerank_documents"],
                                 ["The capital of Brazil is Brasilia.",
                                  "The capital of France is Paris.",
                                  "Horses and cows are both animals."])
                self.assertEqual([r["valid_responses"] for r in results["runs"]], [3, 2])
                for run in results["runs"]:
                    self.assertEqual(run["metrics"]["e2e_ms"]["n"], run["iterations"])
                    self.assertEqual(run["metrics"]["ttft_ms"]["n"], 0)
                self.assertEqual(len(Handler.requests), 5)
                for path, accept, profile, body in Handler.requests:
                    self.assertEqual(path, "/v1/rerank")
                    self.assertEqual(accept, "application/json")
                    self.assertIsNone(profile)
                    self.assertEqual(body["query"], "What is the capital of France?")
                    self.assertEqual(len(body["documents"]), 3)
                    self.assertNotIn("return_documents", body)
                    self.assertNotIn("top_n", body)
                self.assertIn("Profile suite results", completed.stdout)
                self.assertIn("one result per document", completed.stdout)
                self.assertIn("is not judged", completed.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_empty_result_responses_stay_out_of_latency(self):
        Handler.requests = []
        Handler.mode = "empty"
        server, thread = start_server()
        try:
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "results.json"
                subprocess.run([
                    sys.executable, str(ROOT / "scripts" / "stream_metrics.py"),
                    "--url", f"http://127.0.0.1:{server.server_port}", "--model", "rerank",
                    "--endpoint", "/v1/rerank", "--profile", "default",
                    "--run", "2x1", "--no-backend-lookup", "--output-json", str(output),
                ], capture_output=True, text=True, timeout=15, check=True)
                run = json.loads(output.read_text())
                self.assertEqual(run["failed_responses"], 2)
                self.assertEqual(run["valid_responses"], 0)
                self.assertEqual(run["metrics"]["e2e_ms"]["n"], 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


class DashboardRerankTests(unittest.IsolatedAsyncioTestCase):
    async def test_documents_textarea_reaches_the_cli_and_stored_results(self):
        Handler.requests = []
        Handler.mode = "complete"
        server, thread = start_server()
        try:
            with tempfile.TemporaryDirectory() as temp:
                store = RunStore(Path(temp))
                manager = RunManager(store)
                with patch.object(dashboard_app, "manager", manager), patch.object(dashboard_app, "store", store):
                    # Preview must stay read-only: no documents file is written.
                    preview_params = {"endpoint": "/v1/rerank", "model": "rerank",
                        "profiles": ["default"], "url": f"http://127.0.0.1:{server.server_port}",
                        "no_backend_lookup": True, "documents_text": "alpha doc\nbeta doc\ngamma doc",
                        "runs": [{"iterations": 2, "concurrency": 1}]}
                    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                        "method": "POST", "scheme": "http", "path": "/api/runs/preview",
                        "raw_path": b"/api/runs/preview", "query_string": b"",
                        "headers": [(b"content-type", b"application/json")], "client": ("127.0.0.1", 1234),
                        "server": ("localhost", 80), "root_path": ""}
                    messages = []

                    async def receive():
                        return {"type": "http.request", "body": json.dumps({"params": preview_params}).encode(), "more_body": False}

                    async def send(message):
                        messages.append(message)

                    await dashboard_app.app(scope, receive, send)
                    self.assertEqual(next(m["status"] for m in messages if m["type"] == "http.response.start"), 200)
                    preview = json.loads(next(m["body"] for m in messages if m["type"] == "http.response.body"))
                    self.assertTrue(any("--documents-file" in a for a in [p["argv"] for p in preview["profiles"]]))

                    body = json.dumps({"params": preview_params}).encode()
                    scope["path"] = "/api/runs"
                    scope["raw_path"] = b"/api/runs"
                    scope["headers"] = [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]
                    messages.clear()

                    async def receive_body():
                        return {"type": "http.request", "body": body, "more_body": False}

                    await dashboard_app.app(scope, receive_body, send)
                    run_id = json.loads(next(m["body"] for m in messages if m["type"] == "http.response.body"))["id"]
                    run = manager.get(run_id)
                    for _ in range(150):
                        if run.status not in ("queued", "running"):
                            break
                        await asyncio.sleep(0.1)
                    self.assertEqual(run.status, "completed")
                    # The textarea content reached the CLI and survived into results.
                    self.assertTrue((store.run_dir(run_id) / "documents.txt").is_file())
                    self.assertEqual((store.run_dir(run_id) / "documents.txt").read_text(), "alpha doc\nbeta doc\ngamma doc")
                    results = store.load_results(run.meta)
                    self.assertEqual(results["rerank_documents"], ["alpha doc", "beta doc", "gamma doc"])
                    self.assertEqual(results["runs"][0]["valid_responses"], 2)
                    self.assertEqual(results["runs"][0]["metrics"]["e2e_ms"]["n"], 2)
                    for _, _, _, request in Handler.requests:
                        self.assertEqual(request["documents"], ["alpha doc", "beta doc", "gamma doc"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
