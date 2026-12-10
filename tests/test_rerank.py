"""Rerank requests and dashboard integration without a live cluster."""

import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "dashboard" / "backend")]

import stream_metrics as metrics
from bench import RunParams
from store import normalize_output
from pydantic import ValidationError

DOCUMENTS = [
    "The capital of Brazil is Brasilia.",
    "The capital of France is Paris.",
    "Horses and cows are both animals.",
]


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


def rerank_response(documents=DOCUMENTS, echo=True, scores=None):
    """A valid rerank response: one ranked result per document."""
    order = sorted(range(len(documents)), key=lambda i: -(scores or [0.9, 0.99, 0.1])[i])
    results = []
    for rank, index in enumerate(order):
        entry = {"index": index, "relevance_score": (scores or [0.9, 0.99, 0.1])[index]}
        if echo:
            entry["document"] = {"text": documents[index]}
        results.append(entry)
    return json.dumps({
        "id": "rerank-1", "model": "rerank-model",
        "usage": {"total_tokens": 56}, "results": results,
    }).encode()


def run_with(body, content_type="application/json", documents=None):
    args = argparse.Namespace(
        endpoint="/v1/rerank", model="rerank-model", url="http://localhost:8000",
        api_key=None, profile=None, session_length=0, timeout=5,
        rerank_documents=list(documents if documents is not None else DOCUMENTS),
    )
    with patch.object(metrics.urllib.request, "urlopen", return_value=Response(body, content_type)) as opened:
        result = metrics.run_request(1, args, "What is the capital of France?", ["rerank"], "test-run")
    request = opened.call_args.args[0]
    metrics.add_metrics(result, None, ["rerank"])
    return result, request


class RerankRequestTests(unittest.TestCase):
    def test_valid_response_and_minimal_request(self):
        result, request = run_with(rerank_response())
        self.assertEqual(json.loads(request.data), {
            "model": "rerank-model",
            "query": "What is the capital of France?",
            "documents": DOCUMENTS,
        })
        self.assertEqual(request.full_url, "http://localhost:8000/v1/rerank")
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["missing_modalities"], [])
        self.assertEqual(result["rerank_results"], 3)
        self.assertEqual(result["usage"]["total_tokens"], 56)
        self.assertIsNone(result["ttft_ms"])
        self.assertGreaterEqual(result["e2e_ms"], 0)

    def test_document_echo_is_optional(self):
        for echo in (True, False):
            with self.subTest(echo=echo):
                result, _ = run_with(rerank_response(echo=echo))
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["rerank_results"], 3)

    def test_every_document_must_get_exactly_one_result(self):
        cases = {
            "missing results": b"{}",
            "empty results": b'{"results": []}',
            "partial results": json.dumps({"results": [
                {"index": 0, "relevance_score": 0.5}, {"index": 1, "relevance_score": 0.4},
            ]}).encode(),
            "extra results": json.dumps({"results": [
                {"index": 0, "relevance_score": 1}, {"index": 1, "relevance_score": 1},
                {"index": 2, "relevance_score": 1}, {"index": 0, "relevance_score": 1},
            ]}).encode(),
            "duplicate index": json.dumps({"results": [
                {"index": 0, "relevance_score": 1}, {"index": 0, "relevance_score": 1},
                {"index": 2, "relevance_score": 1},
            ]}).encode(),
            "out of range": json.dumps({"results": [
                {"index": 0, "relevance_score": 1}, {"index": 1, "relevance_score": 1},
                {"index": 3, "relevance_score": 1},
            ]}).encode(),
            "boolean index": json.dumps({"results": [
                {"index": True, "relevance_score": 1}, {"index": 1, "relevance_score": 1},
                {"index": 2, "relevance_score": 1},
            ]}).encode(),
            "non finite score": b'{"results": [{"index": 0, "relevance_score": NaN}, {"index": 1, "relevance_score": 1}, {"index": 2, "relevance_score": 1}]}',
            "string score": json.dumps({"results": [
                {"index": 0, "relevance_score": "high"}, {"index": 1, "relevance_score": 1},
                {"index": 2, "relevance_score": 1},
            ]}).encode(),
            "non-dict result": json.dumps({"results": ["nope", 1, 2]}).encode(),
            "not json": b"not json",
            "error body": b'{"error": "model not found"}',
        }
        for name, body in cases.items():
            with self.subTest(case=name):
                result, _ = run_with(body)
                self.assertEqual(result["status"], "failed")
                self.assertTrue(result["error"])
        result, _ = run_with(b"oops", "text/html")
        self.assertEqual(result["status"], "failed")
        self.assertIn("expected JSON", result["error"])

    def test_documents_file_overrides_the_default(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "docs.txt"
            path.write_text("first document\n\n  second document  \nthird\n")
            captured = {}

            def capture(request, timeout=None):
                captured["request"] = request
                return Response(rerank_response(["first document", "second document", "third"]))

            output = Path(temp) / "result.json"
            argv = ["stream_metrics.py", "--endpoint", "/v1/rerank", "--model", "m",
                    "--documents-file", str(path), "--no-backend-lookup", "--output-json", str(output)]
            with patch.object(sys, "argv", argv), patch.object(
                metrics.urllib.request, "urlopen", side_effect=capture,
            ), contextlib.redirect_stdout(io.StringIO()):
                metrics.main()
            self.assertEqual(json.loads(captured["request"].data)["documents"],
                             ["first document", "second document", "third"])
            document = json.loads(output.read_text())
            self.assertEqual(document["rerank_documents"],
                             ["first document", "second document", "third"])


class RerankCliTests(unittest.TestCase):
    def cli(self, body, extra_argv, temp):
        output = Path(temp) / "result.json"
        argv = ["stream_metrics.py", "--endpoint", "/v1/rerank", "--model", "rerank",
                "--no-backend-lookup", "--output-json", str(output), *extra_argv]
        with patch.object(sys, "argv", argv), patch.object(
            metrics.urllib.request, "urlopen", side_effect=lambda *a, **k: Response(body),
        ), contextlib.redirect_stdout(io.StringIO()):
            metrics.main()
        return json.loads(output.read_text())

    def test_valid_responses_enter_latency_samples(self):
        with tempfile.TemporaryDirectory() as temp:
            for settings in (["--run", "3x1"], ["--run", "2x1", "--run", "2x2"]):
                with self.subTest(settings=settings):
                    document = self.cli(rerank_response(), settings, temp)
                    runs = document.get("runs", [document])
                    self.assertEqual(len(runs), len(settings) // 2)
                    for run in runs:
                        self.assertEqual(run["valid_responses"], run["iterations"])
                        self.assertEqual(run["failed_responses"], 0)
                        self.assertEqual(run["metrics"]["e2e_ms"]["n"], run["iterations"])
                        self.assertEqual(run["metrics"]["ttft_ms"]["n"], 0)

    def test_invalid_responses_stay_out_of_latency(self):
        for name, body in {
            "empty results": b'{"results": []}',
            "partial results": b'{"results": [{"index": 0, "relevance_score": 1}]}',
        }.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp:
                document = self.cli(body, ["--run", "2x1"], temp)
                run = document.get("runs", [document])[0]
                self.assertEqual(run["failed_responses"], 2)
                self.assertEqual(run["valid_responses"], 0)
                self.assertEqual(run["metrics"]["e2e_ms"]["n"], 0)

    def test_output_records_queries_and_documents(self):
        with tempfile.TemporaryDirectory() as temp:
            document = self.cli(rerank_response(), ["--run", "2x1"], temp)
            self.assertEqual(document["modalities"], ["rerank"])
            self.assertEqual(document["prompts"], ["What is the capital of France?"])
            self.assertEqual(document["rerank_documents"], list(metrics.RERANK_DOCUMENTS_DEFAULT))
            normalized = normalize_output(document if "runs" in document else document)
            self.assertEqual(normalized["rerank_documents"], list(metrics.RERANK_DOCUMENTS_DEFAULT))
            self.assertEqual(normalized["prompts"], ["What is the capital of France?"])

    def test_scoped_options_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            full = ["stream_metrics.py", "--model", "m", "--no-backend-lookup",
                    "--output-json", str(output), "--documents-file", "docs.txt",
                    "--endpoint", "/v1/embeddings"]
            with patch.object(sys, "argv", full), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()) as errors, \
                    self.assertRaises(SystemExit):
                metrics.main()
            self.assertIn("--documents-file applies only", errors.getvalue())


class RerankDashboardTests(unittest.TestCase):
    def test_run_params_scope_and_argv(self):
        params = RunParams(endpoint="/v1/rerank", model="rerank", profiles=["default"],
                           no_backend_lookup=True, documents_text="doc one\ndoc two")
        argv = params.common_argv(Path("out.json"), None, Path("documents.txt"))
        self.assertIn("/v1/rerank", argv)
        self.assertEqual(argv[argv.index("--documents-file") + 1], "documents.txt")
        self.assertNotIn("--tokenizer", argv)
        self.assertNotIn("--prompt", argv)  # default query applied by the script
        # No documents: no flag, the script default applies.
        argv = RunParams(endpoint="/v1/rerank", model="rerank", profiles=["default"],
                         no_backend_lookup=True).common_argv(Path("out.json"), None)
        self.assertNotIn("--documents-file", argv)

    def test_documents_text_is_rerank_only(self):
        with self.assertRaises(ValidationError):
            RunParams(endpoint="/v1/embeddings", model="embed", profiles=["default"],
                      documents_text="doc")

    def test_defaults_endpoint_serves_the_script_documents(self):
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
