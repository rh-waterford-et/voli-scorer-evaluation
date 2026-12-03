"""Unit tests for /v1/audio/speech/batch: RunParams validation and store
normalization of the batch provenance fields."""

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard" / "backend"))

from bench import RunParams
from store import RunStore, normalize_output


def batch_params(**overrides):
    base = {
        "endpoint": "/v1/audio/speech/batch",
        "model": "qwen3-tts",
        "profiles": ["default"],
        "url": "http://127.0.0.1:1",
        "runs": [{"iterations": 2, "concurrency": 1}],
    }
    base.update(overrides)
    return RunParams.model_validate(base)


class RunParamsTests(unittest.TestCase):
    def test_single_prompt_is_a_one_item_batch(self):
        # No prompts_text: the script default prompt applies (1 item).
        params = batch_params()
        with tempfile.TemporaryDirectory() as temp:
            argv = params.common_argv(Path(temp) / "result.json", None, None)
            self.assertNotIn("--transcription-stream", argv)
            self.assertNotIn("--no-speech-stream", argv)

    def test_prompts_text_item_cap(self):
        lines = "\n".join(f"item {i}" for i in range(33))
        with self.assertRaises(ValueError):
            batch_params(prompts_text=lines)
        batch_params(prompts_text="\n".join(f"item {i}" for i in range(32)))

    def test_mode_flags_do_not_apply_to_batch(self):
        with self.assertRaises(ValueError):
            batch_params(speech_stream=False)
        with self.assertRaises(ValueError):
            batch_params(transcription_stream=True)

    def test_voice_and_format_apply_to_batch(self):
        params = batch_params(voice="vivian", audio_format="pcm")
        with tempfile.TemporaryDirectory() as temp:
            argv = params.common_argv(Path(temp) / "result.json", None, None)
            self.assertIn("--voice", argv)
            self.assertIn("--audio-format", argv)


class StoreNormalizationTests(unittest.TestCase):
    def test_batch_provenance_flows_through(self):
        document = {
            "model": "m", "endpoint": "http://x/v1/audio/speech/batch",
            "modalities": ["audio"], "prompts": ["a", "b"],
            "voice": "vivian", "response_format": "pcm",
            "runs": [{"profile": "default", "metrics": {}}],
        }
        normalized = normalize_output(document)
        self.assertEqual(normalized["prompts"], ["a", "b"])
        self.assertEqual(normalized["voice"], "vivian")
        self.assertEqual(normalized["response_format"], "pcm")

    def test_load_results_merges_batch_provenance(self):
        with tempfile.TemporaryDirectory() as temp:
            store = RunStore(Path(temp))
            run = store.create("r1", "run", {"endpoint": "/v1/audio/speech/batch"})
            result_file = store.run_dir("r1") / "profiles" / "default.json"
            result_file.parent.mkdir(parents=True, exist_ok=True)
            result_file.write_text(
                '{"model": "m", "endpoint": "http://x/v1/audio/speech/batch", '
                '"modalities": ["audio"], "prompts": ["a", "b"], '
                '"voice": "vivian", "response_format": "pcm", '
                '"runs": [{"profile": "default", "metrics": {}}]}'
            )
            run["profiles"] = [{"result_file": "profiles/default.json", "profile": "default"}]
            results = store.load_results(run)
            self.assertEqual(results["voice"], "vivian")
            self.assertEqual(results["response_format"], "pcm")
            self.assertEqual(results["prompts"], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
