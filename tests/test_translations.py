"""Unit tests for /v1/audio/translations: RunParams validation, argv
building, and the preview placeholder."""

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard" / "backend"))

from bench import RunParams
from runner import RunManager
from store import RunStore


def translation_params(**overrides):
    base = {
        "endpoint": "/v1/audio/translations",
        "model": "openai/whisper-large-v3",
        "profiles": ["default"],
        "url": "http://127.0.0.1:1",
        "runs": [{"iterations": 2, "concurrency": 1}],
    }
    base.update(overrides)
    return RunParams.model_validate(base)


class RunParamsTests(unittest.TestCase):
    def test_language_is_rejected_for_translations(self):
        with self.assertRaises(ValueError):
            translation_params(language="fr")

    def test_transcription_stream_applies_to_translations(self):
        self.assertTrue(translation_params(transcription_stream=True).transcription_stream)

    def test_transcription_stream_still_rejected_elsewhere(self):
        with self.assertRaises(ValueError):
            translation_params(endpoint="/v1/embeddings", transcription_stream=True)

    def test_argv_passes_audio_and_stream_flag(self):
        with tempfile.TemporaryDirectory() as temp:
            result_path = Path(temp) / "result.json"
            streaming = translation_params(transcription_stream=True, input_file="/tmp/a.wav")
            argv = streaming.common_argv(result_path, None, None)
            self.assertIn("--transcription-stream", argv)
            self.assertIn("--audio", argv)
            batch = translation_params(input_file="/tmp/a.wav")
            argv = batch.common_argv(result_path, None, None)
            self.assertNotIn("--transcription-stream", argv)


class PreviewTests(unittest.TestCase):
    def test_preview_shows_audio_placeholder(self):
        with tempfile.TemporaryDirectory() as temp:
            manager = RunManager(RunStore(Path(temp)))
            preview = manager.preview(translation_params())
            argvs = [profile["argv"] for profile in preview["profiles"]]
            self.assertTrue(any("YOUR_AUDIO_PATH" in " ".join(argv) for argv in argvs))


if __name__ == "__main__":
    unittest.main()
