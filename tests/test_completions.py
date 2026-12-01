"""Text-completion requests and dashboard integration without a live cluster."""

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


class Response:
    def __init__(self, body, content_type="text/event-stream", headers=None):
        self.body = body
        self.headers = {"Content-Type": content_type, "X-Request-Id": "response-id"}
        if headers:
            self.headers.update(headers)
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size=-1):
        return self.body[:size] if size >= 0 else self.body

    def __iter__(self):
        return iter(self.body.splitlines(keepends=True))


def completions_stream(text_parts=("Hello", " there"), finish="stop", usage=True, done=True):
    """Build a completions SSE body the way vLLM/OpenAI servers send it."""
    chunks = []
    for piece in text_parts:
        chunks.append({"id": "cmpl-1", "object": "text_completion",
                       "choices": [{"index": 0, "text": piece, "finish_reason": None}]})
    if finish is not None:
        chunks.append({"id": "cmpl-1", "object": "text_completion",
                       "choices": [{"index": 0, "text": "", "finish_reason": finish}]})
    if usage:
        chunks.append({"id": "cmpl-1", "object": "text_completion", "choices": [],
                       "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8}})
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    if done:
        body += "data: [DONE]\n\n"
    return body.encode()


def run_with(body, content_type="text/event-stream", headers=None, **overrides):
    defaults = dict(
        endpoint="/v1/completions", model="text-model", url="http://localhost:8000",
        api_key=None, profile=None, session_length=0, session_header="x-session-token",
        timeout=5, max_tokens=64, no_usage=False,
    )
    defaults.update(overrides)
    args = argparse.Namespace(**defaults)
    with patch.object(metrics.urllib.request, "urlopen", return_value=Response(body, content_type, headers)) as opened:
        result = metrics.run_request(1, args, "hello", ["text"], "test-run")
    request = opened.call_args.args[0]
    metrics.add_metrics(result, None, ["text"])
    return result, request


class CompletionsRequestTests(unittest.TestCase):
    def test_valid_stream_request_and_metrics(self):
        result, request = run_with(completions_stream())
        self.assertEqual(json.loads(request.data), {
            "model": "text-model", "prompt": "hello", "max_tokens": 64,
            "stream": True, "stream_options": {"include_usage": True},
        })
        self.assertEqual(request.full_url, "http://localhost:8000/v1/completions")
        self.assertEqual(request.get_header("Accept"), "text/event-stream")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["missing_modalities"], [])
        self.assertEqual(result["text"], "Hello there")
        self.assertIsNotNone(result["ttft_ms"])
        self.assertEqual(result["text_chunks"], 2)
        self.assertEqual(result["server_completion_tokens"], 2)
        self.assertEqual(result["tpot_basis"], "server completion tokens")
        self.assertIsNotNone(result["tpot_estimate_ms"])
        self.assertGreaterEqual(result["e2e_ms"], 0)

    def test_cap_and_usage_options_reach_the_request(self):
        _, request = run_with(completions_stream(), max_tokens=32, no_usage=True)
        body = json.loads(request.data)
        self.assertEqual(body["max_tokens"], 32)
        self.assertNotIn("stream_options", body)

    def test_invalid_or_incomplete_streams_fail(self):
        cases = {
            "no text": b"data: [DONE]\n\n",
            "no completion marker": b'data: {"choices":[{"text":"Hi","finish_reason":null}]}\n\n',
            "invalid json": b"data: not json\n\n",
            "non-dict choice": b'data: {"choices":["nope"]}\n\n',
            "non-string text": b'data: {"choices":[{"text":5}]}\n\n',
        }
        for name, body in cases.items():
            with self.subTest(case=name):
                result, _ = run_with(body)
                self.assertEqual(result["status"], "failed")
                self.assertTrue(result["error"])
        result, _ = run_with(b'{"error": "bad"}', "application/json")
        self.assertEqual(result["status"], "failed")
        self.assertIn("expected SSE", result["error"])

    def test_finish_reason_without_done_marker_is_accepted(self):
        result, _ = run_with(completions_stream(done=False))
        self.assertEqual(result["status"], "ok")

    def test_tokenizer_is_the_optional_tpot_fallback(self):
        # No server usage and no tokenizer: TPOT is unavailable, not wrong.
        result, _ = run_with(completions_stream(usage=False))
        self.assertIsNone(result["server_completion_tokens"])
        self.assertEqual(result["tpot_basis"], "client text tokens")
        self.assertIsNone(result["tpot_estimate_ms"])

    def test_url_joining_handles_chat_and_plain_completions(self):
        self.assertEqual(metrics.endpoint_url("http://h:1", "/v1/completions"), "http://h:1/v1/completions")
        self.assertEqual(metrics.endpoint_url("http://h:1/v1", "/v1/completions"), "http://h:1/v1/completions")
        self.assertEqual(metrics.endpoint_url("http://h:1/v1/completions", "/v1/completions"), "http://h:1/v1/completions")
        self.assertEqual(metrics.endpoint_url("http://h:1/v1/chat/completions", "/v1/completions"), "http://h:1/v1/completions")

    def test_session_replay_sends_the_received_token(self):
        headers = {"x-session-token": "tok-1"}
        args = argparse.Namespace(
            endpoint="/v1/completions", model="text-model", url="http://localhost:8000",
            api_key=None, profile=None, session_length=2, session_header="x-session-token",
            timeout=5, max_tokens=64, no_usage=False,
        )
        with patch.object(metrics.urllib.request, "urlopen",
                          side_effect=lambda *a, **k: Response(completions_stream(), headers=headers)):
            results = metrics.run_session(1, 3, args, ["hello"], ["text"], "test-run")
        self.assertEqual(len(results), 2)
        self.assertIsNone(results[0]["session_token_sent"])
        self.assertEqual(results[1]["session_token_sent"], "tok-1")
        self.assertTrue(all(r["status"] == "ok" for r in results))


class CompletionsCliTests(unittest.TestCase):
    def cli(self, body, extra_argv, temp):
        output = Path(temp) / "result.json"
        argv = ["stream_metrics.py", "--endpoint", "/v1/completions", "--model", "text",
                "--no-backend-lookup", "--output-json", str(output), *extra_argv]
        with patch.object(sys, "argv", argv), patch.object(
            metrics.urllib.request, "urlopen", side_effect=lambda *a, **k: Response(body),
        ), contextlib.redirect_stdout(io.StringIO()):
            metrics.main()
        return json.loads(output.read_text())

    def test_complete_streams_enter_latency_samples(self):
        with tempfile.TemporaryDirectory() as temp:
            for settings in (["--run", "3x1"], ["--run", "2x1", "--run", "2x2"]):
                with self.subTest(settings=settings):
                    document = self.cli(completions_stream(), settings, temp)
                    runs = document.get("runs", [document])
                    self.assertEqual(len(runs), len(settings) // 2)
                    for run in runs:
                        self.assertEqual(run["valid_responses"], run["iterations"])
                        self.assertEqual(run["failed_responses"], 0)
                        self.assertEqual(run["metrics"]["ttft_ms"]["n"], run["iterations"])
                        self.assertEqual(run["metrics"]["e2e_ms"]["n"], run["iterations"])
                        self.assertEqual(run["metrics"]["tpot_estimate_ms"]["n"], run["iterations"])
                        self.assertEqual(run["metrics"]["ttfa_ms"]["n"], 0)

    def test_error_empty_and_incomplete_streams_stay_out_of_latency(self):
        for name, body in {
            "incomplete stream": completions_stream(done=False, finish=None),
            "no text": b"data: [DONE]\n\n",
        }.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp:
                document = self.cli(body, ["--run", "2x1"], temp)
                run = document.get("runs", [document])[0]
                self.assertEqual(run["failed_responses"], 2)
                self.assertEqual(run["valid_responses"], 0)
                self.assertEqual(run["metrics"]["e2e_ms"]["n"], 0)
                self.assertEqual(run["metrics"]["ttft_ms"]["n"], 0)

    def test_output_records_prompts_and_cap(self):
        with tempfile.TemporaryDirectory() as temp:
            document = self.cli(completions_stream(), ["--run", "2x1", "--max-tokens", "16"], temp)
            self.assertEqual(document["max_tokens"], 16)
            self.assertEqual(document["prompts"],
                             ["Say hello and introduce yourself in one sentence."])
            self.assertEqual(document["modalities"], ["text"])
            normalized = normalize_output(document if "runs" in document else document)
            self.assertEqual(normalized["max_tokens"], 16)
            self.assertEqual(len(normalized["prompts"]), 1)
        with tempfile.TemporaryDirectory() as temp:
            document = self.cli(completions_stream(), ["--run", "2x1"], temp)
            self.assertEqual(document["max_tokens"], metrics.COMPLETIONS_MAX_TOKENS)

    def test_default_prompt_is_sent_when_prompt_omitted(self):
        captured = {}

        def capture(request, timeout=None):
            captured["request"] = request
            return Response(completions_stream())

        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result.json"
            argv = ["stream_metrics.py", "--endpoint", "/v1/completions", "--model", "text",
                    "--no-backend-lookup", "--output-json", str(output)]
            with patch.object(sys, "argv", argv), patch.object(
                metrics.urllib.request, "urlopen", side_effect=capture,
            ), contextlib.redirect_stdout(io.StringIO()):
                metrics.main()
        self.assertEqual(json.loads(captured["request"].data)["prompt"],
                         "Say hello and introduce yourself in one sentence.")


class CompletionsDashboardTests(unittest.TestCase):
    def test_run_params_scope_and_argv(self):
        params = RunParams(endpoint="/v1/completions", model="text", profiles=["default"],
                           no_backend_lookup=True, max_tokens=32, tokenizer="Qwen/Qwen3-8B",
                           no_usage=True, voice="stale", audio_format="pcm")
        argv = params.common_argv(Path("out.json"), None)
        self.assertIn("/v1/completions", argv)
        self.assertIn("--max-tokens", argv)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "32")
        self.assertEqual(argv[argv.index("--tokenizer") + 1], "Qwen/Qwen3-8B")
        self.assertIn("--no-usage", argv)
        self.assertNotIn("--modalities", argv)
        self.assertNotIn("--voice", argv)
        self.assertNotIn("--audio-format", argv)

    def test_tokenizer_is_optional_for_completions(self):
        params = RunParams(endpoint="/v1/completions", model="text", profiles=["default"])
        self.assertIsNone(params.tokenizer)
        argv = params.common_argv(Path("out.json"), None)
        self.assertNotIn("--tokenizer", argv)
        # The chat requirement is unchanged.
        with self.assertRaises(ValidationError):
            RunParams(endpoint="/v1/chat/completions", model="text", profiles=["default"])

    def test_max_tokens_is_completions_only(self):
        with self.assertRaises(ValidationError):
            RunParams(endpoint="/v1/embeddings", model="embed", profiles=["default"], max_tokens=32)
        with self.assertRaises(ValidationError):
            RunParams(endpoint="/v1/completions", model="text", profiles=["default"], max_tokens=0)

    def test_normalize_output_carries_provenance_for_reports(self):
        suite = {"model": "text", "endpoint": "http://h/v1/completions", "modalities": ["text"],
                 "prompts": ["a", "b"], "max_tokens": 16, "runs": []}
        normalized = normalize_output(suite)
        self.assertEqual(normalized["prompts"], ["a", "b"])
        self.assertEqual(normalized["max_tokens"], 16)
        single = {"profile": "p", "metrics": {}, "model": "text",
                  "endpoint": "http://h/v1/completions", "modalities": ["text"],
                  "prompts": ["a"], "max_tokens": 16}
        normalized = normalize_output(single)
        self.assertEqual(normalized["prompts"], ["a"])
        self.assertEqual(normalized["max_tokens"], 16)


if __name__ == "__main__":
    unittest.main()
