"""Backend attribution keeps healthy Gateways' records on a failed lookup.

The original bug: one Gateway whose logs could not be read made
resolve_backends return early, discarding the records already collected
from healthy replicas — every request in the run lost its pod attribution.
A failed lookup must keep the collected records, retry until the wait
deadline, and report each persistently failing Gateway pod exactly once.
"""

import argparse
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts")]

import stream_metrics as metrics


class FakeTime:
    """Deterministic clock: sleep jumps forward, so the wait never blocks."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, seconds)


def make_args(gateway_wait=10):
    return argparse.Namespace(
        namespace="test-ns",
        gateway_pod=None,
        gateway_container="gateway",
        gateway_wait=gateway_wait,
        endpoint="/v1/chat/completions",
    )


def gateway_log(run_id, index, request_id, upstream):
    # Istio-style access log line: the user agent carries the run marker,
    # followed by the request ID, host placeholder and upstream cluster.
    return (
        f'[2026-12-03T10:00:00.000Z] "POST /v1/chat/completions HTTP/1.1" 200 - '
        f'voli-stream-metrics/{run_id}/{index} {request_id} - {upstream}'
    )


class ResolveBackendsTests(unittest.TestCase):
    def resolve(self, args, results, run_id, reads, ip_to_pod=None):
        """Run resolve_backends with faked oc_output and clock; return stderr.

        ``reads`` maps gateway pod name -> list of outcomes, one per poll:
        a string is log text, an exception instance is raised for that read.
        """
        calls = []

        def fake_oc_output(command):
            pod = command[command.index("logs") + 3]
            calls.append(pod)
            # Each poll consumes one outcome; the last one is sticky, so a
            # pod keeps failing (or answering) for the rest of the wait.
            outcomes = reads.get(pod) or [""]
            outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        stderr = io.StringIO()
        fake_time = FakeTime()
        with patch.object(metrics, "oc_output", fake_oc_output), \
                patch.object(metrics, "time", fake_time), \
                contextlib.redirect_stderr(stderr):
            metrics.resolve_backends(
                args, results, run_id, "2026-12-03T09:59:55Z",
                ip_to_pod or {}, ["gateway-a", "gateway-b"],
            )
        return stderr.getvalue(), calls

    def test_failed_gateway_keeps_healthy_records(self):
        # gateway-a holds the records for both requests; gateway-b's logs
        # cannot be read. The records from gateway-a must survive and both
        # requests keep their pod attribution.
        results = [{"iteration": 1}, {"iteration": 2}]
        run_id = "run123"
        log = "\n".join([
            gateway_log(run_id, 1, "req-1", "10.1.2.3:8080"),
            gateway_log(run_id, 2, "req-2", "10.1.2.3:8080"),
        ])
        reads = {"gateway-a": [log], "gateway-b": [RuntimeError("oc exited 1")]}
        stderr, calls = self.resolve(make_args(), results, run_id, reads,
                                     ip_to_pod={"10.1.2.3": "ns/pod-a-1234567890-abcde"})
        self.assertEqual(results[0]["pod"], "ns/pod-a-1234567890-abcde")
        self.assertEqual(results[1]["pod"], "ns/pod-a-1234567890-abcde")
        self.assertEqual(results[0]["backend_source"], "Gateway access log")
        # The failure is reported once for the failing pod, naming it, and
        # stops after the oc error: an unreadable log does not mean the
        # request lost attribution (the response header can still identify
        # the backend).
        lines = [line for line in stderr.splitlines() if "gateway-b" in line]
        self.assertEqual(
            lines,
            ["Backend lookup: could not read logs of Gateway pod gateway-b: oc exited 1"],
        )

    def test_all_gateways_fail_reports_each_once(self):
        results = [{"iteration": 1}]
        reads = {
            "gateway-a": [RuntimeError("oc exited 1")],
            "gateway-b": [RuntimeError("connection refused")],
        }
        stderr, calls = self.resolve(make_args(), results, "run123", reads)
        self.assertNotIn("backend_source", results[0])
        self.assertNotIn("pod", results[0])
        # Every poll retried both pods until the deadline (10s wait, 1s
        # sleeps -> 11 polls each), and each failure is reported once.
        self.assertEqual(calls.count("gateway-a"), 11)
        self.assertEqual(calls.count("gateway-b"), 11)
        self.assertEqual(len([l for l in stderr.splitlines() if "gateway-a" in l]), 1)
        self.assertEqual(len([l for l in stderr.splitlines() if "gateway-b" in l]), 1)

    def test_recovered_gateway_is_not_reported(self):
        # gateway-b fails the first poll and answers the second: the
        # failure was not persistent, so nothing is reported for it.
        results = [{"iteration": 1}]
        run_id = "run123"
        log = gateway_log(run_id, 1, "req-1", "10.1.2.3:8080")
        reads = {
            "gateway-a": [RuntimeError("oc exited 1")],
            "gateway-b": [RuntimeError("oc exited 1"), log],
        }
        stderr, calls = self.resolve(make_args(), results, run_id, reads,
                                     ip_to_pod={"10.1.2.3": "ns/pod-a-1234567890-abcde"})
        # Record coverage completed on the second poll (gateway-b answered).
        self.assertEqual(results[0]["backend_source"], "Gateway access log")
        self.assertNotIn("gateway-b", stderr)
        # gateway-a stayed failed and is reported exactly once, even though
        # it was polled twice.
        self.assertEqual(len([l for l in stderr.splitlines() if "gateway-a" in l]), 1)

    def test_record_coverage_exits_before_deadline(self):
        # Full record coverage on the first poll ends the lookup without
        # polling either Gateway again, regardless of the wait window.
        results = [{"iteration": 1}]
        run_id = "run123"
        log = gateway_log(run_id, 1, "req-1", "10.1.2.3:8080")
        reads = {"gateway-a": [log], "gateway-b": [log]}
        stderr, calls = self.resolve(make_args(), results, run_id, reads)
        self.assertEqual(calls, ["gateway-a", "gateway-b"])
        self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
