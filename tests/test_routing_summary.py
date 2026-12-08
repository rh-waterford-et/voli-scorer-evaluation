"""Serving attribution and picker selection summaries use distinct evidence."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard" / "backend"))

from routing_summary import summarize_routing


def selected(pod=None, endpoint_id=None):
    return {"selected": True, "pod": pod, "endpoint_id": endpoint_id}


def request(status, *decisions):
    return {"epp_scores": {
        "status": status, "decisions": [{"endpoints": endpoints} for endpoints in decisions],
    }}


class RoutingSummaryTests(unittest.TestCase):
    def test_counts_unambiguous_matched_and_partial_decisions_only(self):
        primary = selected("tts-a", "ns/tts-a-rank-0")
        secondary = selected(endpoint_id="ns/tts-b-rank-0")
        results = [
            request("matched", [primary, {"selected": False, "pod": "other"}]),
            {"status": "failed", **request("partial", [secondary])},
            request("ambiguous", [primary], [primary]),
            request("partial", [primary, secondary]),
            request("partial", [selected()]),
            request("partial", [{"selected": False, "pod": "other"}]),
            request("missing"),
            {},
        ]
        summary = summarize_routing(
            {"iterations": 8, "routing": {"unknown": 8}, "results": results},
            {"no_backend_lookup": False},
        )
        self.assertEqual(summary["total"], 8)
        self.assertEqual(summary["serving"], {})
        self.assertIn("0/8 requests", summary["serving_note"])
        self.assertEqual(summary["selections"], {"tts-a": 1, "ns/tts-b-rank-0": 1})
        self.assertIn("2/8 EPP selections resolved", summary["selection_note"])

    def test_gateway_lookup_disabled_still_allows_serving_counts_and_epp_selections(self):
        summary = summarize_routing(
            {"iterations": 2, "routing": {"serving-from-header": 1, "unknown": 1},
             "results": [request("matched", [selected("picked-by-epp")]), {}]},
            {"no_backend_lookup": True},
        )
        self.assertEqual(summary["serving"], {"serving-from-header": 1})
        self.assertIn("1/2 requests", summary["serving_note"])
        self.assertIn("Gateway log lookup disabled", summary["serving_note"])
        self.assertEqual(summary["selections"], {"picked-by-epp": 1})

    def test_old_reports_preserve_routing_without_implying_selections(self):
        summary = summarize_routing({"routing": {"pod-a": 2, "pod-b": 1}}, {})
        self.assertEqual(summary["serving"], {"pod-a": 2, "pod-b": 1})
        self.assertIn("3/3 requests", summary["serving_note"])
        self.assertEqual(summary["selection_note"], "EPP selections unavailable.")
        self.assertEqual(
            summarize_routing({"iterations": 4}, {})["serving_note"],
            "Serving-pod attribution unavailable.",
        )

    def test_attempted_score_collection_with_no_selection_reports_zero_coverage(self):
        summary = summarize_routing({"iterations": 2, "epp_scores": {"coverage": {"missing": 2}}}, {})
        self.assertEqual(summary["selections"], {})
        self.assertIn("0/2 EPP selections resolved", summary["selection_note"])
