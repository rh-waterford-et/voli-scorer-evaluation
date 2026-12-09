"""Offline HTML export: rendering rules and endpoint guards.

The export must tell the same story as RunView (stored summaries, chart
geometry, latency eligibility) while never copying secrets (API keys,
raw session tokens) into the file. These tests pin both sides: what must
be present and what must stay out.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "dashboard" / "backend"))

import report_html
import store as store_module
import app as dashboard_app
from fastapi import HTTPException
from store import RunStore


def make_run(profile="baseline", scorer="token-load-scorer (1)", requests=None, metrics=None):
    return {
        "profile": profile,
        "scorer": scorer,
        "iterations": len(requests or []),
        "concurrency": 2,
        "validated_responses": sum(1 for r in (requests or []) if r.get("status") == "ok"),
        "failed_responses": sum(1 for r in (requests or []) if r.get("status") != "ok"),
        "duration_seconds": 12.5,
        "metrics": metrics if metrics is not None else {
            "ttft_ms": {"n": 2, "mean": 120.0, "p50": 110.0, "p99": 190.0},
            "e2e_ms": {"n": 2, "mean": 900.0, "p50": 850.0, "p99": 1400.0},
        },
        "routing": {"ns/pod-a-1234567890-abcde": 2, "ns/pod-b-1234567890-fghij": 1},
        "results": requests or [],
    }


def make_detail(run=None, status="completed", source="dashboard", params=None, results_extra=None):
    run = run if run is not None else make_run(requests=[
        {"iteration": 1, "status": "ok", "pod": "ns/pod-a-1234567890-abcde",
         "ttft_ms": 105.2, "e2e_ms": 830.1},
        {"iteration": 2, "status": "error", "error": "boom", "pod": None},
    ])
    results = {
        "model": "test-model",
        "endpoint": "http://gateway:31670/v1/chat/completions",
        "modalities": ["text"],
        "runs": [run],
    }
    results.update(results_extra or {})
    detail = {
        "id": "20261202-100000-unit01",
        "name": "unit run",
        "created_at": "2026-12-02T10:00:00Z",
        "finished_at": "2026-12-02T10:01:00Z",
        "status": status,
        "source": source,
        "params": params if params is not None else {
            "url": "http://gateway:31670",
            "namespace": "vllm-omni-validation",
            "endpoint": "/v1/chat/completions",
        },
        "results": results,
    }
    return detail


class RenderTests(unittest.TestCase):
    def test_profile_selection_header_and_cluster_default_in_export(self):
        detail = make_detail()
        named = make_run()
        named["profile"] = "named"
        fallback = make_run()
        fallback["profile"] = "default"
        detail["results"].update(profile_header="X-Custom-Profile", runs=[named, fallback])
        document = report_html.render_run_html(detail)
        self.assertIn("profile selection header <code>X-Custom-Profile</code>", document)
        self.assertIn("cluster default (no selection header sent)", document)
        detail["results"].update(profile_header=None, runs=[fallback])
        document = report_html.render_run_html(detail)
        self.assertNotIn("profile selection header", document)
        self.assertIn("cluster default (no selection header sent)", document)

    def test_export_contains_the_run_story(self):
        document = report_html.render_run_html(make_detail())
        for needle in (
            "unit run", "test-model", "/v1/chat/completions", "gateway:31670",
            "Results by profile and load", "<svg", "Latency distribution",
            "Profile details", "Scorer caveats", "About this file",
            "pod-a-1234567890-abcde", "toggleAll",
        ):
            self.assertIn(needle, document, needle)

    def test_ocr_workload_selects_ocr_caveats(self):
        ocr = report_html.render_run_html(make_detail(
            params={"endpoint": "/v1/chat/completions", "workload": "ocr"},
            results_extra={"workload": "ocr"},
        ))
        plain = report_html.render_run_html(make_detail())
        self.assertIn("token producer", ocr)
        self.assertIn("workload <code>OCR</code>", ocr)
        self.assertNotIn("token producer", plain)

    def test_partial_run_is_labeled(self):
        document = report_html.render_run_html(make_detail(status="cancelled"))
        self.assertIn("Partial results", document)
        self.assertIn("cancelled", document)
        self.assertNotIn("Partial results", report_html.render_run_html(make_detail()))

    def test_speech_mode_line(self):
        def speech_detail(results_extra):
            return make_detail(
                params={"endpoint": "/v1/audio/speech", "url": "http://gateway:31670"},
                results_extra=results_extra,
            )

        non_streaming = report_html.render_run_html(speech_detail({
            "endpoint": "http://gateway:31670/v1/audio/speech",
            "modalities": ["audio"], "speech_stream": False,
        }))
        self.assertIn("speech <code>non-streaming</code>", non_streaming)
        # Voice and format render for single speech too (pinned and
        # recorded like batch speech), not only in the batch block.
        with_values = report_html.render_run_html(speech_detail({
            "endpoint": "http://gateway:31670/v1/audio/speech",
            "modalities": ["audio"], "speech_stream": False,
            "voice": "alloy", "response_format": "wav",
        }))
        self.assertIn("voice <code>alloy</code>", with_values)
        self.assertIn("format <code>wav</code>", with_values)
        # Missing field means streaming (every pre-mode-field speech run was).
        streaming = report_html.render_run_html(speech_detail({
            "endpoint": "http://gateway:31670/v1/audio/speech",
            "modalities": ["audio"],
        }))
        self.assertIn("speech <code>streaming</code>", streaming)
        # The batch endpoint is a different route and never inherits the
        # single-request mode line.
        batch = report_html.render_run_html(make_detail(
            params={"endpoint": "/v1/audio/speech/batch", "url": "http://gateway:31670"},
            results_extra={"endpoint": "http://gateway:31670/v1/audio/speech/batch"},
        ))
        self.assertNotIn("speech <code>", batch)

    def test_translation_route_renders_mode_and_caveats(self):
        # Translations share the transcription machinery: the mode line uses
        # its own noun and the mirrored caveats resolve for the route.
        document = report_html.render_run_html(make_detail(
            params={"endpoint": "/v1/audio/translations", "url": "http://gateway:31670"},
            results_extra={
                "endpoint": "http://gateway:31670/v1/audio/translations",
                "modalities": ["transcription"], "transcription_stream": True,
            },
        ))
        self.assertIn("translation <code>streaming</code>", document)
        self.assertIn("#3964", document)
        batch = report_html.render_run_html(make_detail(
            params={"endpoint": "/v1/audio/translations", "url": "http://gateway:31670"},
            results_extra={
                "endpoint": "http://gateway:31670/v1/audio/translations",
                "modalities": ["transcription"], "transcription_stream": False,
            },
        ))
        self.assertIn("translation <code>batch</code>", batch)

    def test_speech_batch_route_renders_items_and_caveats(self):
        document = report_html.render_run_html(make_detail(
            params={"endpoint": "/v1/audio/speech/batch", "url": "http://gateway:31670"},
            results_extra={
                "endpoint": "http://gateway:31670/v1/audio/speech/batch",
                "modalities": ["audio"],
                "prompts": ["first item", "second item"],
                "voice": "vivian", "response_format": "pcm",
            },
        ))
        self.assertIn("batch items <code>2</code>", document)
        self.assertIn("voice <code>vivian</code>", document)
        self.assertIn("format <code>pcm</code>", document)
        # The passthrough caveat story resolves for the batch route.
        self.assertIn("passthrough", document)
        # A partial-batch count shows beside valid and failed, so readers
        # can tell how many requests were excluded from latency.
        partial_run = make_run(requests=[
            {"iteration": 1, "status": "ok", "pod": "ns/pod-a-1234567890-abcde",
             "e2e_ms": 830.1, "batch_items": 2, "batch_succeeded": 1,
             "batch_failed": 1, "batch_audio_bytes": 44},
        ])
        partial_run["partial_batches"] = 1
        partial = report_html.render_run_html(make_detail(
            params={"endpoint": "/v1/audio/speech/batch", "url": "http://gateway:31670"},
            results_extra={
                "endpoint": "http://gateway:31670/v1/audio/speech/batch",
                "modalities": ["audio"], "prompts": ["first item", "second item"],
                "voice": "vivian", "response_format": "pcm",
            },
            run=partial_run,
        ))
        self.assertIn("Partial", partial)

    def test_unknown_scorer_description_is_labeled(self):
        run = make_run(scorer=None)
        document = report_html.render_run_html(make_detail(run=run))
        self.assertIn("Scorer configuration unavailable.", document)

    def test_unknown_and_default_descriptions_are_unavailable(self):
        # "unknown" and "default (not verified)" are unresolved configurations
        # and must not read as a passing caveat check; "no scorers" is known.
        detail = make_detail()
        detail["results"]["runs"] = [
            make_run(profile="mystery", scorer="unknown"),
            make_run(profile="plain-default", scorer="default (not verified)"),
            make_run(profile="empty-profile", scorer="no scorers"),
        ]
        document = report_html.render_run_html(detail)
        self.assertEqual(document.count("Scorer configuration unavailable."), 2)
        self.assertIn("no caveats apply", document)

    def test_caveats_note_the_catalog_date_and_snapshot_behavior(self):
        document = report_html.render_run_html(make_detail())
        self.assertIn("verified as of", document)
        self.assertIn("re-exporting the run later picks up", document)

    def test_input_and_image_metadata_is_formatted_as_numbers(self):
        # Imported reports supply dimensions and durations as raw JSON; a
        # markup string there must never reach the document as HTML.
        detail = make_detail(
            results_extra={
                "ocr_image": {"name": "scan.png", "bytes": 10, "sha256": "a" * 64,
                              "dimensions": ["<script>alert(1)</script>", 480]},
                "transcribe_audio": {"name": "clip.wav", "bytes": 20, "sha256": "b" * 64,
                                     "duration_seconds": "<script>alert(2)</script>"},
            },
        )
        run = make_run(requests=[
            {"iteration": 1, "status": "ok", "e2e_ms": 100.0, "image_content": "b64-validated",
             "image_format": "png", "image_bytes": 100,
             "image_dimensions": ["<img src=x onerror=alert(3)>", 240]},
        ])
        detail["results"]["runs"] = [run]
        document = report_html.render_run_html(detail)
        for markup in ("<script>alert(1)", "<script>alert(2)", "<img src=x"):
            self.assertNotIn(markup, document, markup)
        self.assertIn("—x480 px", document)   # hostile width degrades to a dash
        self.assertIn("—x240", document)      # generated-image dimensions too
        # A valid audio duration still renders.
        detail["results"]["transcribe_audio"]["duration_seconds"] = 3.5
        self.assertIn("3.5 s", report_html.render_run_html(detail))

    def test_upstream_error_bodies_stay_out_of_the_export(self):
        # The benchmark stores raw exception messages and up to 1,000 bytes
        # of upstream error body in this field; the export shows only the
        # numeric HTTP status or fixed labels, and RunView keeps the rest.
        run = make_run(requests=[
            {"iteration": 1, "status": "error", "http_status": 503,
             "error": "HTTP 503: upstream body echoing SECRET-CREDENTIAL"},
            {"iteration": 2, "status": "error",
             "error": "connection error: details with SECRET-OTHER"},
            # A raw exception message without a colon must not leak either.
            {"iteration": 3, "status": "error",
             "error": "SECRET-MARKER without any colon"},
            # Older reports may lack http_status; the code is recovered
            # only when it is digits.
            {"iteration": 4, "status": "error",
             "error": "HTTP 504: body echoing SECRET-THIRD"},
        ])
        document = report_html.render_run_html(make_detail(run=run))
        self.assertIn("HTTP 503", document)
        self.assertIn("HTTP 504", document)
        self.assertIn("Connection error", document)
        self.assertIn("Request failed", document)
        for secret in ("SECRET-CREDENTIAL", "SECRET-OTHER", "SECRET-MARKER", "SECRET-THIRD"):
            self.assertNotIn(secret, document, secret)
        self.assertIn("full error detail remains in the dashboard", document)
        # The label derivation itself is pinned: fixed vocabulary only.
        self.assertEqual(
            report_html.error_summary({"http_status": 503, "error": "anything"}),
            "HTTP 503",
        )
        self.assertEqual(
            report_html.error_summary({"error": "connection error: refused"}),
            "Connection error",
        )
        self.assertEqual(report_html.error_summary({"error": "raw text"}), "Request failed")
        self.assertEqual(report_html.error_summary({}), "Request failed")
        self.assertEqual(
            report_html.error_summary({"error": "HTTP not-a-code: body"}),
            "Request failed",
        )

    def test_secrets_and_raw_session_tokens_stay_out(self):
        run = make_run(requests=[
            {"iteration": 1, "status": "ok", "pod": "ns/pod-a-1234567890-abcde", "e2e_ms": 100.0,
             "session_id": "session-1", "session_turn": 2,
             "session_token_sent": "RAW-SENT-TOKEN", "session_token_received": "RAW-RECEIVED-TOKEN"},
        ])
        detail = make_detail(run=run, params={
            "endpoint": "/v1/chat/completions",
            "api_key": "SECRET-API-KEY",
            "url": "http://gateway:31670",
            "prompts_text": "SECRET-PROMPT",
        })
        document = report_html.render_run_html(detail)
        for secret in ("SECRET-API-KEY", "SECRET-PROMPT", "RAW-SENT-TOKEN", "RAW-RECEIVED-TOKEN"):
            self.assertNotIn(secret, document, secret)
        # The derived booleans still describe the replay without the values.
        self.assertIn("replayed token", document)

    def test_dynamic_content_is_escaped(self):
        run = make_run(profile="<script>alert(1)</script>", requests=[
            {"iteration": 1, "status": "error", "error": "<img src=x onerror=alert(2)>"},
        ])
        document = report_html.render_run_html(make_detail(run=run))
        self.assertNotIn("<script>alert(1)", document)
        self.assertNotIn("<img src=x", document)
        self.assertIn("&lt;script&gt;", document)

    def test_histogram_applies_latency_eligibility(self):
        requests = [
            # Eligible.
            {"iteration": 1, "status": "ok", "e2e_ms": 100.0},
            {"iteration": 2, "status": "ok", "e2e_ms": 300.0},
            # Excluded: failed, unverified image, empty transcript, missing modality.
            {"iteration": 3, "status": "error", "error": "boom", "e2e_ms": 999.0},
            {"iteration": 4, "status": "ok", "e2e_ms": 999.0, "image_content": "url-only"},
            {"iteration": 5, "status": "ok", "e2e_ms": 999.0, "transcript_empty": True},
            {"iteration": 6, "status": "ok", "e2e_ms": 999.0, "missing_modalities": ["audio"]},
        ]
        run = make_run(requests=requests, metrics={"e2e_ms": {"n": 2, "mean": 200.0, "p50": 200.0, "p99": 300.0}})
        document = report_html.render_run_html(make_detail(run=run))
        self.assertIn("2 of 6 recorded", document)
        self.assertIn(">999<", document)  # excluded rows stay visible in the requests table
        self.assertEqual(
            [report_html.is_latency_eligible(request) for request in requests],
            [True, True, False, False, False, False],
        )

    def test_missing_metrics_render_as_unavailable(self):
        run = make_run(metrics={"ttft_ms": {"n": 2, "mean": 120.0, "p50": 110.0, "p99": 190.0}})
        document = report_html.render_run_html(make_detail(run=run))
        self.assertIn("<td class=\"num\">—</td>", document)
        # A metric with no samples anywhere gets no chart section.
        self.assertNotIn("Comparison — TTFA", document)

    def test_provenance_fields_for_ocr_input(self):
        detail = make_detail(
            params={"endpoint": "/v1/chat/completions", "workload": "ocr", "max_tokens": 64},
            results_extra={
                "workload": "ocr", "max_tokens": 64,
                "ocr_image": {"name": "scan.png", "bytes": 1234, "sha256": "abcdef1234567890", "dimensions": [640, 480]},
            },
        )
        document = report_html.render_run_html(detail)
        for needle in ("scan.png", "1234 B", "640x480 px", "max tokens <code>64</code>", "abcdef123456"):
            self.assertIn(needle, document, needle)


class RouteTests(unittest.TestCase):
    def test_params_endpoint_wins(self):
        route = report_html.resolve_route(
            {"endpoint": "/v1/rerank"}, {"endpoint": "http://gw:1/v1/chat/completions"},
        )
        self.assertEqual(route, "/v1/rerank")

    def test_full_url_falls_back_to_path(self):
        route = report_html.resolve_route({}, {"endpoint": "http://gw:31670/v1/audio/speech"})
        self.assertEqual(route, "/v1/audio/speech")

    def test_bare_route_passes_through(self):
        self.assertEqual(report_html.resolve_route({}, {"endpoint": "/v1/embeddings"}), "/v1/embeddings")

    def test_unknown_route_is_none(self):
        self.assertIsNone(report_html.resolve_route({}, {"endpoint": "http://gw/other"}))
        # No params endpoint either, so nothing rescues the unknown URL.
        document = report_html.render_run_html(make_detail(
            params={}, results_extra={"endpoint": "http://gw/other"},
        ))
        self.assertIn("could not be resolved", document)

    def test_workload_only_applies_to_chat(self):
        self.assertEqual(
            report_html.resolve_workload({"workload": "ocr"}, {"workload": "ocr"}, "/v1/rerank"), None,
        )
        self.assertEqual(
            report_html.resolve_workload({}, {"workload": "ocr"}, "/v1/chat/completions"), "ocr",
        )


class ChartTests(unittest.TestCase):
    def test_bar_chart_without_samples(self):
        self.assertIn("No samples.", report_html.bar_chart_svg([("a", None, None)]))

    def test_bar_chart_renders_values(self):
        chart = report_html.bar_chart_svg([("a 10×2", 100.0, 900.0)])
        self.assertIn("<svg", chart)
        self.assertIn("#3d7dc8", chart)
        self.assertIn("#c25b4e", chart)
        self.assertIn("900", chart)

    def test_histogram_buckets_like_the_frontend(self):
        values = [float(v) for v in (0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120, 130)]
        chart = report_html.histogram_svg(values)
        self.assertIn("<svg", chart)
        # Empty input renders a placeholder, not a broken chart.
        self.assertIn("No samples.", report_html.histogram_svg([]))
        # A single distinct value still buckets (width falls back to 1).
        self.assertIn("<svg", report_html.histogram_svg([42.0]))


class FilenameTests(unittest.TestCase):
    def test_dashboard_and_report_filenames(self):
        self.assertEqual(
            report_html.export_filename({
                "name": "TTS / Praxis Test", "id": "20261202-100000-unit01", "source": "dashboard",
            }),
            "tts_praxis_test.html",
        )
        self.assertEqual(
            report_html.export_filename({"id": "20261202-100000-unit01", "source": "dashboard"}),
            "20261202-100000-unit01.html",
        )
        self.assertEqual(
            report_html.export_filename({"name": "Legacy Demo", "source": "report"}),
            "report-legacy_demo.html",
        )


class ExportEndpointTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = RunStore(Path(self.directory.name))

    def _persist_run(self, run_id="20261202-100000-unit01", status="completed", with_results=True):
        params = {
            "url": "http://gateway:31670", "namespace": "vllm-omni-validation",
            "endpoint": "/v1/chat/completions", "api_key": "SECRET-API-KEY",
        }
        meta = self.store.create(run_id, "Unit Run", params)
        if with_results:
            document = {
                "model": "test-model",
                "endpoint": "http://gateway:31670/v1/chat/completions",
                "modalities": ["text"],
                "runs": [make_run()],
            }
            path = self.store.profile_result_path(run_id, "baseline", 1)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(document))
            meta["profiles"] = [{
                "name": "baseline", "status": "completed",
                "result_file": str(path.relative_to(self.store.run_dir(run_id))),
            }]
        meta["status"] = status
        meta["finished_at"] = "2026-12-02T10:01:00Z"
        self.store.save(meta)
        return run_id

    def test_read_and_export_derive_routing_from_saved_data(self):
        run_id = self._persist_run()
        meta = self.store.load_meta(run_id)
        meta["params"].update(no_backend_lookup=False, epp_scores=True)
        self.store.save(meta)
        path = self.store.run_dir(run_id) / meta["profiles"][0]["result_file"]
        saved = json.loads(path.read_text())
        run = saved["runs"][0]
        requests = [
            {"iteration": i, "status": "ok", "epp_scores": {"status": "matched", "decisions": [
                {"endpoints": [{"pod": pod, "endpoint_id": f"ns/{pod}-rank-0", "selected": True}]}
            ]}}
            for i, pod in enumerate(("tts-a", "tts-b"), 1)
        ]
        run.update(iterations=2, routing={"unknown": 2}, results=requests)
        path.write_text(json.dumps(saved))
        with patch.object(dashboard_app, "store", self.store):
            detail = dashboard_app.get_run(run_id)
            export = dashboard_app.export_run_html(run_id).body.decode()
        summary = detail["results"]["runs"][0]["routing_summary"]
        self.assertEqual(summary["selections"], {"tts-a": 1, "tts-b": 1})
        self.assertEqual(summary["serving"], {})
        self.assertIn(summary["selection_note"], export)
        self.assertIn(summary["serving_note"], export)
        self.assertIn('<h3>Serving-pod attribution</h3>', export)
        self.assertIn('<h3>EPP selections</h3>', export)
        self.assertEqual(json.loads(path.read_text()), saved)

    def test_completed_run_exports_html(self):
        run_id = self._persist_run()
        with patch.object(dashboard_app, "store", self.store):
            response = dashboard_app.export_run_html(run_id)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertEqual(
            response.headers["content-disposition"],
            'attachment; filename="unit_run.html"',
        )
        body = response.body.decode()
        self.assertIn("Results by profile and load", body)
        self.assertNotIn("SECRET-API-KEY", body)

    def test_partial_status_exports_with_label(self):
        run_id = self._persist_run(status="failed")
        with patch.object(dashboard_app, "store", self.store):
            response = dashboard_app.export_run_html(run_id)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Partial results", response.body.decode())

    def test_active_runs_are_rejected(self):
        for status in ("queued", "running"):
            with self.subTest(status=status):
                run_id = self._persist_run(status=status)
                with patch.object(dashboard_app, "store", self.store):
                    with self.assertRaises(HTTPException) as caught:
                        dashboard_app.export_run_html(run_id)
                self.assertEqual(caught.exception.status_code, 409)

    def test_run_without_results_is_rejected(self):
        run_id = self._persist_run(with_results=False)
        with patch.object(dashboard_app, "store", self.store):
            with self.assertRaises(HTTPException) as caught:
                dashboard_app.export_run_html(run_id)
        self.assertEqual(caught.exception.status_code, 400)

    def test_unknown_run_is_rejected(self):
        with patch.object(dashboard_app, "store", self.store):
            with self.assertRaises(HTTPException) as caught:
                dashboard_app.export_run_html("missing-run")
        self.assertEqual(caught.exception.status_code, 404)

    def test_imported_report_exports(self):
        reports = Path(self.directory.name) / "reports"
        reports.mkdir()
        (reports / "legacy-demo.json").write_text(json.dumps({
            "model": "test-model",
            "endpoint": "http://gateway:31670/v1/audio/speech",
            "modalities": ["audio"],
            "runs": [make_run(profile="legacy-profile", scorer="queue-scorer (2)")],
        }))
        with patch.object(store_module, "REPORTS_DIR", reports):
            response = dashboard_app.export_run_html("report:legacy-demo")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["content-disposition"],
            'attachment; filename="report-legacy-demo.html"',
        )
        body = response.body.decode()
        self.assertIn("legacy-profile", body)
        self.assertIn("/v1/audio/speech", body)


if __name__ == "__main__":
    unittest.main()
