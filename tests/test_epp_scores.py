"""Correlation and candidate score log formats used by the EPP collector."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from epp_scores import ScoreRecords

NAMESPACE = "omni-validation"
A = f"{NAMESPACE}/tts-a-rank-0"
B = f"{NAMESPACE}/tts-b-rank-0"
SCORERS = {"tokenload": {"type": "token-load-scorer", "weight": 2}}


def endpoint(pod):
    return {
        "ID": {"namespace": NAMESPACE, "name": f"{pod}-rank-0"},
        "Name": pod,
        "WaitingQueueSize": 3,
    }


class ScoreRecordsTests(unittest.TestCase):
    def setUp(self):
        self.records = ScoreRecords(NAMESPACE)

    def log(self, message, request_id="request-a", epp_pod="epp-a", **fields):
        self.records.feed(json.dumps({"body": message, "x-request-id": request_id, **fields}), epp_pod)

    def raw(self, score, backend="tts-a", **where):
        self.log("Calculated score", **where, endpoint=endpoint(backend)["ID"], score=score,
                 plugin={"Name": "tokenload", "Type": "token-load-scorer"})

    def totals(self, value, **where):
        self.log("Candidate pods for picking", **where, **{"endpoints-weighted-score": value})

    def picked(self, backend, **where):
        self.log("Completed running picker plugin successfully", **where,
                 result={"TargetEndpoints": [endpoint(backend)]})

    def matched(self, **ids):
        return self.records.matched(ids or {"request_id_sent": "request-a"}, SCORERS, True)

    def test_both_formats_join_rank_ids_and_keep_selected_pod(self):
        formats = [
            ({A: 1.5, B: 0}, False),
            ([{"Endpoint": endpoint("tts-a"), "Score": 1.5},
              {"Endpoint": endpoint("tts-b"), "Score": 0}], True),
        ]
        for totals, legacy in formats:
            with self.subTest(legacy=legacy):
                self.records = ScoreRecords(NAMESPACE)
                self.raw(0.75)
                self.raw(0, "tts-b")
                self.totals(totals)
                self.picked("tts-a")

                result = self.matched()
                self.assertEqual(result["status"], "matched")
                a, b = result["decisions"][0]["endpoints"]
                self.assertEqual((a["endpoint_id"], a["pod"], a["selected"]), (A, "tts-a", True))
                self.assertEqual((a["weighted_total"], a["computed_total"]), (1.5, 1.5))
                self.assertEqual(a["scores"]["tokenload"]["raw"], 0.75)
                self.assertEqual((b["endpoint_id"], b["weighted_total"], b["selected"]), (B, 0, False))
                if legacy:
                    self.assertEqual(b["pod"], "tts-b")
                    self.assertEqual(b["metrics"], {"WaitingQueueSize": 3})

    def test_interleaved_requests_keep_their_own_totals(self):
        self.raw(0.75)
        self.raw(0.25, request_id="request-b")
        self.totals({A: 0.5}, request_id="request-b")
        self.totals({A: 1.5})
        self.picked("tts-a")
        self.picked("tts-a", request_id="request-b")

        for ids, total in [
            ({"request_id_response": "request-a"}, 1.5),
            ({"request_id_sent": "original", "request_id_gateway": "request-b"}, 0.5),
        ]:
            result = self.matched(**ids)
            self.assertEqual(result["status"], "matched")
            self.assertEqual(result["decisions"][0]["endpoints"][0]["weighted_total"], total)
        self.assertEqual(self.matched(request_id_sent="unrelated")["status"], "missing")

    def test_same_request_id_on_two_epp_pods_is_ambiguous(self):
        for pod in ("epp-a", "epp-b"):
            self.raw(0.75, epp_pod=pod)
            self.totals({A: 1.5}, epp_pod=pod)
            self.picked("tts-a", epp_pod=pod)
        result = self.matched()
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual({decision["epp_pod"] for decision in result["decisions"]}, {"epp-a", "epp-b"})

    def test_absent_or_empty_totals_stay_partial(self):
        for totals in (None, [], {}):
            with self.subTest(totals=totals):
                self.records = ScoreRecords(NAMESPACE)
                self.raw(0.75)
                if totals is not None:
                    self.totals(totals)
                self.picked("tts-a")
                result = self.matched()
                self.assertEqual(result["status"], "partial")
                decision = result["decisions"][0]
                self.assertIn("missing candidate totals", decision["issues"])
                self.assertIsNone(decision["endpoints"][0]["weighted_total"])
                self.assertEqual(decision["endpoints"][0]["computed_total"], 1.5)

    def test_malformed_totals_stay_partial_even_with_a_valid_entry(self):
        bad_totals = ["unstructured", {A: True}, {A: "1.5"}, {A: None},
                      {A: float("inf")}, {A: 10**400}, {A: 1.5, "": 0},
                      [{"Endpoint": endpoint("tts-a"), "Score": 1.5}, {"Score": 0}]]
        for totals in bad_totals:
            with self.subTest(totals=totals):
                self.records = ScoreRecords(NAMESPACE)
                self.raw(0.75)
                self.totals(totals)
                self.picked("tts-a")
                result = self.matched()
                self.assertEqual(result["status"], "partial")
                self.assertIn("malformed candidate totals", result["decisions"][0]["issues"])

    def test_picker_only_profile_matches_zero_totals_with_known_config(self):
        self.totals({A: 0, B: 0})
        self.picked("tts-a")
        request = {"request_id_sent": "request-a"}
        result = self.records.matched(request, {}, True)
        self.assertEqual(result["status"], "matched")
        self.assertEqual([endpoint["computed_total"] for endpoint in result["decisions"][0]["endpoints"]], [0, 0])
        self.assertEqual(self.records.matched(request, {}, False)["status"], "partial")

    def test_picker_only_profile_still_requires_logged_zero_totals(self):
        for totals in ({}, {A: 0.5}):
            with self.subTest(totals=totals):
                self.records = ScoreRecords(NAMESPACE)
                self.totals(totals)
                self.picked("tts-a")
                result = self.records.matched({"request_id_sent": "request-a"}, {}, True)
                self.assertEqual(result["status"], "partial")

    def test_logged_totals_are_checked_against_computed_totals(self):
        self.raw(0.75)
        self.totals({A: 0.125})
        self.picked("tts-a")
        decision = self.matched()["decisions"][0]
        self.assertEqual(decision["status"], "partial")
        self.assertEqual(decision["endpoints"][0]["weighted_total"], 0.125)
        self.assertIn(f"logged total differs from ConfigMap weights for {A}", decision["issues"])


if __name__ == "__main__":
    unittest.main()
