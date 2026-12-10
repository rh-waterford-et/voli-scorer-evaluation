"""Attempt-indexed profile result paths.

Distinct profile names can sanitize to the same file name: leading and
trailing separators are stripped and names truncate to 80 characters, so
"queue" and "queue-" both sanitize to "queue". Without the attempt index
in the file name, the second attempt's results would overwrite the first's
and a run would load one attempt's data twice.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard" / "backend"))

from bench import RunParams  # noqa: E402
from runner import RunManager  # noqa: E402
from store import RunStore, safe_profile_name  # noqa: E402


class ProfileResultPathTests(unittest.TestCase):
    def plan(self, profiles):
        with tempfile.TemporaryDirectory() as temp:
            manager = RunManager(RunStore(Path(temp)))
            run_id, attempts = manager.plan(
                RunParams(endpoint="/v1/audio/speech", profiles=profiles)
            )
            yield run_id, attempts

    def test_separator_colliding_names_get_distinct_result_files(self):
        # "queue" and "queue-" sanitize identically; the attempt index must
        # keep their result files apart.
        self.assertEqual(safe_profile_name("queue"), safe_profile_name("queue-"))
        for run_id, attempts in self.plan(["queue", "queue-"]):
            files = [attempt["result_file"] for attempt in attempts]
            self.assertEqual(len(set(files)), 2)
            self.assertEqual(files, ["profiles/01-queue.json", "profiles/02-queue.json"])

    def test_truncation_colliding_names_get_distinct_result_files(self):
        # Two long names agreeing on the first 80 characters truncate to the
        # same sanitized name; the attempt index must keep them apart.
        base = "p" * 90
        for run_id, attempts in self.plan([base + "a", base + "b"]):
            files = [attempt["result_file"] for attempt in attempts]
            self.assertEqual(len(set(files)), 2)

    def test_run_uses_relative_paths_and_keeps_results_loadable(self):
        with tempfile.TemporaryDirectory() as temp:
            store = RunStore(Path(temp))
            input_path, input_info = store.save_run_input("run-x", b"image bytes", "source.png")
            params = RunParams(
                endpoint="/v1/images/edits", profiles=["default"],
                input_file=str(input_path), input_info=input_info,
                prompts_text="first prompt\nsecond prompt",
                runs=[{"iterations": 1, "concurrency": 1}],
            )
            stub = ROOT / "dashboard" / "dev" / "stub_benchmark.py"
            with patch.dict(os.environ, {"VOLI_BENCH_CMD": str(stub)}):
                manager = RunManager(store)
                run = manager.create("test", params, run_id="run-x")
                run._thread.join(10)
            self.assertEqual(run.status, "completed")
            self.assertEqual(store.load_results(run.meta)["edit_image"]["name"], "source.png")

            saved = store.load_meta("run-x")
            argv = saved["profiles"][0]["argv"]
            for flag in ("--output-json", "--prompts-file", "--image"):
                value = argv[argv.index(flag) + 1]
                self.assertFalse(Path(value).is_absolute(), value)
                self.assertTrue((ROOT / value).is_file(), value)
            self.assertFalse(Path(argv[0]).is_absolute())
            self.assertFalse(Path(argv[1]).is_absolute())
            self.assertFalse(Path(saved["params"]["input_file"]).is_absolute())
            self.assertNotIn(str(ROOT), store.meta_path("run-x").read_text())
            self.assertNotIn(str(ROOT), store.log_path("run-x").read_text())
            self.assertNotIn(f'"{temp}/', store.meta_path("run-x").read_text())
            self.assertNotIn(f": {temp}/", store.log_path("run-x").read_text())
            self.assertIn("Saved detailed JSON:", store.log_path("run-x").read_text())

            run._append_log("stderr", f'  File "{ROOT}/scripts/stream_metrics.py", line 1')
            self.assertNotIn(str(ROOT), run._log_tail[-1])
            run._append_log("stderr", '  File "/usr/lib/python3/example.py", line 1')
            self.assertNotIn('File "/', run._log_tail[-1])

    def test_colliding_attempts_load_both_results(self):
        # The original bug: both attempts resolved to one file, so the second
        # overwrote the first and the store loaded one attempt's results
        # twice. With indexed paths, each attempt's file survives and both
        # profiles' measurements load.
        with tempfile.TemporaryDirectory() as temp:
            store = RunStore(Path(temp))
            manager = RunManager(store)
            params = RunParams(endpoint="/v1/audio/speech", profiles=["queue", "queue-"])
            run_id, attempts = manager.plan(params)
            meta = store.create(run_id, "run", params.model_dump())
            meta["profiles"] = attempts
            for attempt, profile in zip(attempts, ("first", "second")):
                path = store.run_dir(run_id) / attempt["result_file"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({
                    "model": "m",
                    "endpoint": "http://x/v1/audio/speech",
                    "modalities": ["text"],
                    "runs": [{
                        "profile": profile,
                        "metrics": {"e2e_ms": {"p50": 10.0 if profile == "first" else 20.0}},
                    }],
                }))
            results = store.load_results(meta)
            self.assertEqual(
                [run["profile"] for run in results["runs"]], ["first", "second"]
            )
            self.assertEqual(
                [run["metrics"]["e2e_ms"]["p50"] for run in results["runs"]], [10.0, 20.0]
            )


if __name__ == "__main__":
    unittest.main()
