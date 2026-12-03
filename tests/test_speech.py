"""Unit tests for speech non-streaming mode: RunParams validation, argv
building, and RunStore normalization/merge preserving an explicit False."""

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard" / "backend"))

from bench import RunParams
from store import RunStore, normalize_output


def speech_params(**overrides):
    base = {
        "endpoint": "/v1/audio/speech",
        "model": "qwen3-tts",
        "profiles": ["default"],
        "url": "http://127.0.0.1:1",
        "runs": [{"iterations": 2, "concurrency": 1}],
    }
    base.update(overrides)
    return RunParams.model_validate(base)


class RunParamsTests(unittest.TestCase):
    def test_default_is_streaming(self):
        self.assertIs(speech_params().speech_stream, True)

    def test_non_streaming_only_for_speech(self):
        with self.assertRaises(ValueError):
            speech_params(endpoint="/v1/embeddings", speech_stream=False)
        # The explicit streaming default is accepted everywhere (it is the
        # script default and never sends a flag).
        speech_params(endpoint="/v1/embeddings", speech_stream=True)

    def test_argv_carries_flag_only_for_non_streaming(self):
        with tempfile.TemporaryDirectory() as temp:
            result_path = Path(temp) / "result.json"
            streaming = speech_params()
            argv = streaming.common_argv(result_path, None, None)
            self.assertNotIn("--no-speech-stream", argv)
            non_streaming = speech_params(speech_stream=False)
            argv = non_streaming.common_argv(result_path, None, None)
            self.assertIn("--no-speech-stream", argv)


class StoreNormalizationTests(unittest.TestCase):
    def test_suite_shape_preserves_explicit_false(self):
        document = {
            "model": "m", "endpoint": "http://x/v1/audio/speech",
            "modalities": ["audio"], "speech_stream": False,
            "runs": [{"profile": "default", "metrics": {}}],
        }
        self.assertIs(normalize_output(document)["speech_stream"], False)

    def test_single_run_shape_preserves_explicit_false(self):
        document = {
            "model": "m", "endpoint": "http://x/v1/audio/speech",
            "modalities": ["audio"], "speech_stream": False,
            "profile": "default", "metrics": {},
        }
        self.assertIs(normalize_output(document)["speech_stream"], False)

    def test_missing_field_stays_none(self):
        document = {
            "model": "m", "endpoint": "http://x/v1/audio/speech",
            "modalities": ["audio"],
            "runs": [{"profile": "default", "metrics": {}}],
        }
        self.assertIsNone(normalize_output(document)["speech_stream"])

    def test_load_results_result_first_then_params(self):
        with tempfile.TemporaryDirectory() as temp:
            store = RunStore(Path(temp))
            run = store.create("r1", "run", {
                "endpoint": "/v1/audio/speech", "speech_stream": True,
            })
            result_file = store.run_dir("r1") / "profiles" / "default.json"
            result_file.parent.mkdir(parents=True, exist_ok=True)
            result_file.write_text(
                '{"model": "m", "endpoint": "http://x/v1/audio/speech", '
                '"modalities": ["audio"], "speech_stream": false, '
                '"runs": [{"profile": "default", "metrics": {}}]}'
            )
            run["profiles"] = [{"result_file": "profiles/default.json", "profile": "default"}]
            # The recorded result (False) wins over the params (True).
            self.assertIs(store.load_results(run)["speech_stream"], False)

    def test_load_results_falls_back_to_params(self):
        with tempfile.TemporaryDirectory() as temp:
            store = RunStore(Path(temp))
            run = store.create("r1", "run", {
                "endpoint": "/v1/audio/speech", "speech_stream": False,
            })
            result_file = store.run_dir("r1") / "profiles" / "default.json"
            result_file.parent.mkdir(parents=True, exist_ok=True)
            result_file.write_text(
                '{"model": "m", "endpoint": "http://x/v1/audio/speech", '
                '"modalities": ["audio"], '
                '"runs": [{"profile": "default", "metrics": {}}]}'
            )
            run["profiles"] = [{"result_file": "profiles/default.json", "profile": "default"}]
            self.assertIs(store.load_results(run)["speech_stream"], False)

    def test_load_results_none_when_absent_everywhere(self):
        with tempfile.TemporaryDirectory() as temp:
            store = RunStore(Path(temp))
            run = store.create("r1", "run", {"endpoint": "/v1/audio/speech"})
            result_file = store.run_dir("r1") / "profiles" / "default.json"
            result_file.parent.mkdir(parents=True, exist_ok=True)
            result_file.write_text(
                '{"model": "m", "endpoint": "http://x/v1/audio/speech", '
                '"modalities": ["audio"], '
                '"runs": [{"profile": "default", "metrics": {}}]}'
            )
            run["profiles"] = [{"result_file": "profiles/default.json", "profile": "default"}]
            self.assertIsNone(store.load_results(run)["speech_stream"])


if __name__ == "__main__":
    unittest.main()
