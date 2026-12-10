"""OCR chat-workload requests and dashboard integration without a live cluster."""

import argparse
import asyncio
import base64
import contextlib
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "dashboard" / "backend")]

import stream_metrics as metrics
from bench import RunParams
import app as dashboard_app
import runner as runner_module
from store import RunStore, normalize_output
from fastapi import HTTPException
from pydantic import ValidationError


def make_png(width=2, height=3):
    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\xff" * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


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


def chat_stream(content_parts=("Hello", " there"), reasoning_parts=(), finish="stop", usage=True, done=True):
    """Build a chat-completions SSE body the way vLLM/OpenAI servers send it."""
    chunks = []
    for piece in reasoning_parts:
        chunks.append({"id": "chatcmpl-1", "object": "chat.completion.chunk",
                       "choices": [{"index": 0, "delta": {"reasoning_content": piece}, "finish_reason": None}]})
    for piece in content_parts:
        chunks.append({"id": "chatcmpl-1", "object": "chat.completion.chunk",
                       "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
    if finish is not None:
        chunks.append({"id": "chatcmpl-1", "object": "chat.completion.chunk",
                       "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    if usage:
        chunks.append({"id": "chatcmpl-1", "object": "chat.completion.chunk", "choices": [],
                       "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}})
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    if done:
        body += "data: [DONE]\n\n"
    return body.encode()


def ocr_args(**overrides):
    defaults = dict(
        endpoint="/v1/chat/completions", workload="ocr", model="vision-model",
        url="http://localhost:8000", api_key=None, profile=None, session_length=0,
        session_header="x-session-token", timeout=5, max_tokens=64, no_usage=False,
        voice=None, audio_format=None,
        ocr_image=metrics.inspect_edit_image(make_png(), "input.png"),
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def run_with(body, **overrides):
    args = ocr_args(**overrides)
    with patch.object(metrics.urllib.request, "urlopen", return_value=Response(body)) as opened:
        result = metrics.run_request(1, args, "extract the text", ["text"], "test-run")
    request = opened.call_args.args[0]
    metrics.add_metrics(result, None, ["text"])
    return result, request


class OcrRequestTests(unittest.TestCase):
    def test_request_embeds_the_image_inline_before_the_text(self):
        result, request = run_with(chat_stream())
        body = json.loads(request.data)
        self.assertEqual(request.full_url, "http://localhost:8000/v1/chat/completions")
        content = body["messages"][0]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(len(content), 2)
        # The image part precedes the text part (the model's documented
        # modality ordering) and is inline base64: the only form the router
        # can read dimensions from.
        image_part, text_part = content
        self.assertEqual(image_part["type"], "image_url")
        url = image_part["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertEqual(
            base64.b64decode(url.split(",", 1)[1]),
            make_png(),
        )
        self.assertEqual(text_part, {"type": "text", "text": "extract the text"})
        # The cap is explicit on every request, like completions.
        self.assertEqual(body["max_tokens"], 64)
        self.assertTrue(body["stream"])
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertNotIn("modalities", body)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["missing_modalities"], [])
        self.assertEqual(result["visible_text"], "Hello there")
        self.assertIsNotNone(result["ttft_ms"])
        self.assertIsNotNone(result["ttfo_ms"])

    def test_no_usage_preserves_the_completions_behavior(self):
        _, request = run_with(chat_stream(usage=False), no_usage=True)
        body = json.loads(request.data)
        self.assertNotIn("stream_options", body)
        self.assertEqual(body["max_tokens"], 64)

    def test_reasoning_without_visible_answer_fails(self):
        result, _ = run_with(chat_stream(content_parts=(), reasoning_parts=("thinking…",)))
        self.assertEqual(result["status"], "failed")
        self.assertIn("visible answer", result["error"])
        self.assertIn("max_tokens", result["error"])

    def test_reasoning_followed_by_visible_answer_passes(self):
        result, _ = run_with(chat_stream(reasoning_parts=("thinking…",)))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["text"], "thinking…Hello there")
        self.assertEqual(result["visible_text"], "Hello there")
        self.assertEqual(result["tpot_basis"], "server completion tokens")
        self.assertIsNotNone(result["tpot_estimate_ms"])

    def test_plain_chat_workload_payload_is_unchanged(self):
        args = ocr_args(workload="chat", ocr_image=None)
        with patch.object(metrics.urllib.request, "urlopen", return_value=Response(chat_stream())) as opened:
            metrics.run_request(1, args, "hello", ["text", "audio"], "test-run")
        body = json.loads(opened.call_args.args[0].data)
        # The plain chat workload keeps its historical shape: a string
        # content message, modalities field, and no token cap.
        self.assertEqual(body["messages"][0]["content"], "hello")
        self.assertEqual(body["modalities"], ["text", "audio"])
        self.assertNotIn("max_tokens", body)


def fake_transformers():
    module = types.ModuleType("transformers")

    class AutoTokenizer:
        @staticmethod
        def from_pretrained(name, trust_remote_code=True):
            return types.SimpleNamespace(
                encode=lambda text, add_special_tokens=False: text.split()
            )

    module.AutoTokenizer = AutoTokenizer
    return module


class OcrCliTests(unittest.TestCase):
    def cli(self, body, extra_argv, temp, endpoint="/v1/chat/completions", workload="ocr"):
        image = Path(temp) / "input.png"
        image.write_bytes(make_png())
        output = Path(temp) / "result.json"
        argv = [
            "stream_metrics.py", "--endpoint", endpoint, "--model", "vision",
            "--tokenizer", "fake-tokenizer", "--no-backend-lookup",
            "--output-json", str(output), *extra_argv,
        ]
        if workload:
            argv += ["--workload", workload]
        if workload == "ocr":
            argv += ["--image", str(image)]
        with patch.dict(sys.modules, {"transformers": fake_transformers()}), patch.object(
            sys, "argv", argv,
        ), patch.object(
            metrics.urllib.request, "urlopen", side_effect=lambda *a, **k: Response(body),
        ), contextlib.redirect_stdout(io.StringIO()):
            metrics.main()
        return json.loads(output.read_text())

    def expect_error(self, argv):
        with patch.dict(sys.modules, {"transformers": fake_transformers()}), patch.object(
            sys, "argv", ["stream_metrics.py", *argv],
        ), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                metrics.main()

    def test_output_records_workload_provenance(self):
        with tempfile.TemporaryDirectory() as temp:
            document = self.cli(chat_stream(), ["--run", "2x1", "--max-tokens", "16"], temp)
            runs = document.get("runs", [document])
            self.assertTrue(all(run["valid_responses"] == run["iterations"] for run in runs))
            self.assertEqual(document["workload"], "ocr")
            self.assertEqual(document["max_tokens"], 16)
            self.assertEqual(document["prompts"], ["Extract all text from this image."])
            self.assertEqual(document["modalities"], ["text"])
            ocr_image = document["ocr_image"]
            self.assertEqual(ocr_image["sha256"], hashlib.sha256(make_png()).hexdigest())
            self.assertEqual(ocr_image["format"], "png")
            self.assertEqual(ocr_image["dimensions"], [2, 3])
            self.assertNotIn("data", ocr_image)
            normalized = normalize_output(document)
            self.assertEqual(normalized["workload"], "ocr")
            self.assertEqual(normalized["ocr_image"]["sha256"], ocr_image["sha256"])
            self.assertEqual(normalized["max_tokens"], 16)

    def test_default_prompt_and_cap_apply_when_omitted(self):
        captured = {}

        def capture(request, timeout=None):
            captured["request"] = request
            return Response(chat_stream())

        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "input.png"
            image.write_bytes(make_png())
            output = Path(temp) / "result.json"
            argv = ["stream_metrics.py", "--endpoint", "/v1/chat/completions", "--model", "vision",
                    "--tokenizer", "fake-tokenizer", "--workload", "ocr", "--image", str(image),
                    "--no-backend-lookup", "--output-json", str(output), "--run", "1x1"]
            with patch.dict(sys.modules, {"transformers": fake_transformers()}), patch.object(
                sys, "argv", argv,
            ), patch.object(
                metrics.urllib.request, "urlopen", side_effect=capture,
            ), contextlib.redirect_stdout(io.StringIO()):
                metrics.main()
            document = json.loads(output.read_text())
        self.assertEqual(document["max_tokens"], metrics.OCR_MAX_TOKENS)
        content = json.loads(captured["request"].data)["messages"][0]["content"]
        self.assertEqual(content[1], {"type": "text", "text": metrics.OCR_PROMPT_DEFAULT})

    def test_reasoning_only_streams_fail_the_run(self):
        with tempfile.TemporaryDirectory() as temp:
            document = self.cli(
                chat_stream(content_parts=(), reasoning_parts=("thinking…",)),
                ["--run", "2x1"], temp,
            )
            run = document.get("runs", [document])[0]
            self.assertEqual(run["failed_responses"], 2)
            self.assertEqual(run["valid_responses"], 0)
            self.assertEqual(run["metrics"]["e2e_ms"]["n"], 0)

    def test_custom_prompt_is_recorded_and_sent(self):
        with tempfile.TemporaryDirectory() as temp:
            document = self.cli(chat_stream(), ["--run", "1x1", "--prompt", "Read the table."], temp)
            self.assertEqual(document["prompts"], ["Read the table."])

    def test_flag_scoping_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "input.png"
            image.write_bytes(make_png())
            common = ["--endpoint", "/v1/completions", "--model", "vision",
                      "--no-backend-lookup", "--output-json", str(Path(temp) / "out.json")]
            # --workload outside chat completions
            self.expect_error(common + ["--workload", "ocr"])
            # OCR chat without an image
            self.expect_error(["--endpoint", "/v1/chat/completions", "--model", "vision",
                               "--tokenizer", "t", "--workload", "ocr",
                               "--no-backend-lookup", "--output-json", str(Path(temp) / "out.json")])
            # --image on the plain chat workload
            self.expect_error(["--endpoint", "/v1/chat/completions", "--model", "vision",
                               "--tokenizer", "t", "--image", str(image),
                               "--no-backend-lookup", "--output-json", str(Path(temp) / "out.json")])
            # --max-tokens on the plain chat workload
            self.expect_error(["--endpoint", "/v1/chat/completions", "--model", "vision",
                               "--tokenizer", "t", "--max-tokens", "16",
                               "--no-backend-lookup", "--output-json", str(Path(temp) / "out.json")])
            # voice / audio-format / modalities on the OCR workload
            for flag, value in (("--voice", "vivian"), ("--audio-format", "pcm"), ("--modalities", "text")):
                self.expect_error(["--endpoint", "/v1/chat/completions", "--model", "vision",
                                   "--tokenizer", "t", "--workload", "ocr", "--image", str(image),
                                   flag, value, "--no-backend-lookup",
                                   "--output-json", str(Path(temp) / "out.json")])


class OcrParamsTests(unittest.TestCase):
    def base(self, **overrides):
        params = dict(
            endpoint="/v1/chat/completions", model="m", profiles=["default"], tokenizer="tok",
        )
        params.update(overrides)
        return RunParams(**params)

    def test_workload_scoping(self):
        with self.assertRaises(ValidationError):
            self.base(workload="ocr", endpoint="/v1/completions")

    def test_max_tokens_scoping(self):
        # Allowed for OCR chat (and completions); rejected for plain chat.
        self.base(workload="ocr", max_tokens=32)
        self.base(endpoint="/v1/completions", max_tokens=32)
        with self.assertRaises(ValidationError):
            self.base(max_tokens=32)

    def test_voice_and_audio_format_rejected_for_ocr(self):
        with self.assertRaises(ValidationError):
            self.base(workload="ocr", voice="vivian")
        with self.assertRaises(ValidationError):
            self.base(workload="ocr", audio_format="pcm")

    def test_argv_builds_the_ocr_invocation(self):
        params = self.base(workload="ocr", max_tokens=32, input_file="/tmp/scan.png", no_usage=True)
        argv = params.common_argv(Path("out.json"), None)
        self.assertIn("--workload", argv)
        self.assertEqual(argv[argv.index("--workload") + 1], "ocr")
        self.assertIn("--max-tokens", argv)
        self.assertEqual(argv[argv.index("--max-tokens") + 1], "32")
        self.assertIn("--image", argv)
        self.assertEqual(argv[argv.index("--image") + 1], "/tmp/scan.png")
        self.assertIn("--no-usage", argv)
        self.assertNotIn("--modalities", argv)

    def test_plain_chat_argv_is_unchanged(self):
        argv = self.base().common_argv(Path("out.json"), None)
        self.assertIn("--modalities", argv)
        self.assertNotIn("--workload", argv)
        self.assertNotIn("--max-tokens", argv)

    def test_preview_uses_an_image_placeholder_before_upload(self):
        with tempfile.TemporaryDirectory() as temp:
            manager = runner_module.RunManager(RunStore(Path(temp)))
            preview = manager.preview(self.base(workload="ocr", max_tokens=32))
            argv = preview["profiles"][0]["argv"]
            self.assertIn("YOUR_IMAGE_PATH", argv)
            self.assertNotIn("--modalities", argv)


class FakeUpload:
    def __init__(self, data, filename):
        self._data = data
        self.filename = filename

    async def read(self):
        return self._data


class FakeForm:
    def __init__(self, fields):
        self.fields = fields

    async def __aenter__(self):
        return self.fields

    async def __aexit__(self, *args):
        return False


class FakeRequest:
    def __init__(self, params, upload=None):
        self.headers = {"content-type": "multipart/form-data"}
        fields = {"params": json.dumps(params)}
        if upload is not None:
            fields["file"] = upload
        self._form = FakeForm(fields)

    def form(self):
        return self._form

    async def json(self):
        raise ValueError("not json")


def ocr_create_body(max_tokens=32):
    return {
        "name": None,
        "series": None,
        "params": {
            "endpoint": "/v1/chat/completions",
            "model": "google/gemma-4-E2B-it",
            "url": "http://localhost:8000",
            "profiles": ["default"],
            "runs": [{"iterations": 2, "concurrency": 1}],
            "tokenizer": "fake-tokenizer",
            "workload": "ocr",
            "max_tokens": max_tokens,
        },
    }


class OcrRoundTripTests(unittest.TestCase):
    """Multipart upload through generated CLI args to saved results."""

    def create_run(self, temp, upload, body=None):
        store = RunStore(Path(temp))
        manager = runner_module.RunManager(store)
        created = {}

        def fake_create(name, params, run_id=None, series=None):
            created["params"] = params
            created["run_id"] = run_id
            return types.SimpleNamespace(run_id=run_id, meta={"id": run_id})

        manager.create = fake_create
        request = FakeRequest(body or ocr_create_body(), upload)
        with patch.object(dashboard_app, "store", store), patch.object(
            dashboard_app, "manager", manager
        ):
            result = asyncio.run(dashboard_app.create_run(request))
        return store, manager, created, result

    def test_upload_args_and_saved_results_carry_the_workload(self):
        png = make_png()
        with tempfile.TemporaryDirectory() as temp:
            store, manager, created, result = self.create_run(
                temp, FakeUpload(png, "scan.png")
            )
            run_id = result["id"]
            self.assertEqual(created["run_id"], run_id)
            params = created["params"]

            # The upload is stored inside the run directory with its hash.
            self.assertIsNotNone(params.input_file)
            self.assertTrue(Path(params.input_file).is_file())
            self.assertEqual(Path(params.input_file).read_bytes(), png)
            self.assertEqual(params.input_info["sha256"], hashlib.sha256(png).hexdigest())

            # The generated command line carries the workload, image and cap.
            attempts = manager.plan(params, run_id)[1]
            argv = attempts[0]["argv"]
            self.assertEqual(argv[argv.index("--workload") + 1], "ocr")
            self.assertEqual(
                (ROOT / argv[argv.index("--image") + 1]).resolve(), Path(params.input_file).resolve()
            )
            self.assertEqual(argv[argv.index("--max-tokens") + 1], "32")
            self.assertNotIn("--modalities", argv)

            # A completed run's saved results expose the same provenance
            # through the API view (workload, image hash, prompt, cap).
            script_document = {
                "model": "google/gemma-4-E2B-it",
                "endpoint": "http://localhost:8000/v1/chat/completions",
                "modalities": ["text"],
                "workload": "ocr",
                "ocr_image": metrics.public_edit_image(
                    metrics.inspect_edit_image(png, "scan.png")
                ),
                "prompts": ["Extract all text from this image."],
                "max_tokens": 32,
                "profile": "default",
                "metrics": {"e2e_ms": {"n": 2, "mean": 1.0, "p50": 1.0, "p99": 1.0}},
            }
            result_path = store.profile_result_path(run_id, "default", 1)
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(json.dumps(script_document))
            meta = store.create(run_id, "ocr round trip", params.model_dump())
            meta["profiles"] = [{
                "name": "default", "status": "done",
                "result_file": str(result_path.relative_to(store.run_dir(run_id))),
            }]
            meta["status"] = "completed"
            store.save(meta)
            with patch.object(dashboard_app, "store", store), patch.object(
                dashboard_app, "manager", manager
            ):
                detail = dashboard_app.get_run(run_id)
            results = detail["results"]
            self.assertEqual(results["workload"], "ocr")
            self.assertEqual(results["ocr_image"]["sha256"], hashlib.sha256(png).hexdigest())
            self.assertEqual(results["ocr_image"]["dimensions"], [2, 3])
            self.assertEqual(results["max_tokens"], 32)
            self.assertEqual(results["prompts"], ["Extract all text from this image."])

    def test_missing_upload_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(dashboard_app, "store", RunStore(Path(temp))), patch.object(
                dashboard_app, "manager", runner_module.RunManager(RunStore(Path(temp)))
            ):
                with self.assertRaises(HTTPException) as caught:
                    asyncio.run(dashboard_app.create_run(FakeRequest(ocr_create_body())))
            self.assertEqual(caught.exception.status_code, 400)
            self.assertIn("uploaded image", str(caught.exception.detail))

    def test_non_image_upload_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(HTTPException) as caught:
                self.create_run(temp, FakeUpload(b"not an image", "scan.txt"))
            self.assertEqual(caught.exception.status_code, 400)

    def test_upload_on_a_plain_chat_run_is_rejected(self):
        body = ocr_create_body()
        body["params"]["workload"] = "chat"
        body["params"].pop("max_tokens")
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(HTTPException) as caught:
                self.create_run(temp, FakeUpload(make_png(), "scan.png"), body)
            self.assertEqual(caught.exception.status_code, 400)
            self.assertIn("only valid", str(caught.exception.detail))


if __name__ == "__main__":
    unittest.main()
