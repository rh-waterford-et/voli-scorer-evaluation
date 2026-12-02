"""Scorer warnings remain informative without claiming deployment health."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dashboard' / 'backend'))
import caveats


def deployment(*images):
    return {'spec': {'template': {'spec': {'containers': [
        {'name': f'container-{i}', 'image': image} for i, image in enumerate(images)
    ]}}}}


class CaveatTests(unittest.TestCase):
    def setUp(self):
        self.data = caveats.load_caveats()
        self.latency = self.data['scorers']['latency-scorer']

    def test_missing_or_unavailable_predictor_containers_warn(self):
        for cluster in (None, deployment('epp')):
            with self.subTest(cluster=cluster):
                result = caveats.evaluate_scorer(self.latency, '/v1/audio/speech', cluster)
                self.assertEqual(result['severity'], 'warning')
                self.assertTrue(any('predictor' in reason.lower() for reason in result['reasons']))

    def test_predictor_containers_do_not_prove_health_or_training(self):
        result = caveats.evaluate_scorer(self.latency, '/v1/chat/completions', deployment(
            'llm-d-latency-predictor-training-server',
            'llm-d-latency-predictor-prediction-server',
        ))
        self.assertEqual(result['severity'], 'warning')
        self.assertTrue(any('trained' in reason for reason in result['reasons']))

    def test_mixed_profile_names_only_scorers_that_need_attention(self):
        result = caveats.evaluate_types(
            ['queue-scorer', 'mm-embeddings-cache-scorer'],
            '/v1/images/generations', self.data, deployment('epp'),
        )
        self.assertEqual(result['severity'], 'warning')
        self.assertEqual(len(result['reasons']), 1)
        self.assertIn('mm-embeddings-cache-scorer', result['reasons'][0])
        self.assertIn('no input media', result['reasons'][0])
        self.assertTrue(result['details'])

    def test_token_load_has_short_message_and_version_details(self):
        result = caveats.evaluate_types(['token-load-scorer'], '/v1/audio/speech', self.data, None)
        self.assertEqual(result['severity'], 'warning')
        self.assertTrue(any('first response' in reason for reason in result['reasons']))
        self.assertTrue(any('v1.0.0' in detail for detail in result['details']))

    def test_no_warning_does_not_add_unrelated_reasons(self):
        result = caveats.evaluate_types(['queue-scorer'], '/v1/audio/speech', self.data, None)
        self.assertEqual(result['severity'], 'ok')
        self.assertEqual(result['reasons'], [])
        self.assertEqual(result['details'], [])

    def test_builder_deduplicates_summaries_but_keeps_endpoint_details(self):
        result = caveats.evaluate_scorer_across_endpoints(
            self.data['scorers']['mm-embeddings-cache-scorer'],
            ['/v1/chat/completions', '/v1/audio/speech'], None,
        )
        self.assertEqual(result['severity'], 'warning')
        self.assertEqual(len(result['reasons']), 1)
        self.assertEqual(len(result['details']), 2)


class WorkloadCaveatTests(unittest.TestCase):
    """Chat-completions caveats can be conditional on the chat workload."""

    def setUp(self):
        self.data = caveats.load_caveats()

    def test_ocr_advisories_appear_only_for_the_ocr_workload(self):
        for workload, expected in (('ocr', True), ('chat', False), (None, False)):
            with self.subTest(workload=workload):
                result = caveats.evaluate_types(
                    ['token-load-scorer'], '/v1/chat/completions', self.data, None, workload,
                )
                self.assertEqual(
                    any('token producer' in reason for reason in result['reasons']),
                    expected,
                )
                # An unspecified workload on chat means the default plain
                # chat workload, so it behaves exactly like 'chat'.
                if workload is None:
                    chat = caveats.evaluate_types(
                        ['token-load-scorer'], '/v1/chat/completions', self.data, None, 'chat',
                    )
                    self.assertEqual(result['reasons'], chat['reasons'])

    def test_mm_embeddings_no_media_caveat_splits_by_workload(self):
        plain = caveats.evaluate_types(
            ['mm-embeddings-cache-scorer'], '/v1/chat/completions', self.data, None, 'chat',
        )
        ocr = caveats.evaluate_types(
            ['mm-embeddings-cache-scorer'], '/v1/chat/completions', self.data, None, 'ocr',
        )
        self.assertTrue(any('no input media' in reason for reason in plain['reasons']))
        self.assertFalse(any('no input media' in reason for reason in ocr['reasons']))
        self.assertTrue(any('Input media is present' in reason for reason in ocr['reasons']))
        # Endpoints without a workload concept keep the original caveat.
        completions = caveats.evaluate_types(
            ['mm-embeddings-cache-scorer'], '/v1/completions', self.data, None,
        )
        self.assertTrue(any('no input media' in reason for reason in completions['reasons']))

    def test_prefix_cache_ocr_advisory_is_ocr_only(self):
        chat = caveats.evaluate_types(
            ['prefix-cache-scorer'], '/v1/chat/completions', self.data, None, 'chat',
        )
        ocr = caveats.evaluate_types(
            ['prefix-cache-scorer'], '/v1/chat/completions', self.data, None, 'ocr',
        )
        self.assertEqual(chat['severity'], 'ok')
        self.assertEqual(ocr['severity'], 'warning')
        self.assertTrue(any('cache producer' in reason for reason in ocr['reasons']))
        self.assertTrue(any('placeholder token spans' in detail for detail in ocr['details']))

    def test_data_covers_only_warning_and_diagnostic_status_with_concise_messages(self):
        for scorer in self.data['scorers'].values():
            for item in scorer['caveats']:
                self.assertIn(item['status'], ('warning', 'diagnostic'))
                self.assertLess(len(item['reason']), 160)
                self.assertTrue(item['details'])

    def test_rerank_token_load_is_diagnostic(self):
        result = caveats.evaluate_types(['token-load-scorer'], '/v1/rerank', self.data, None)
        self.assertEqual(result['severity'], 'diagnostic')
        self.assertTrue(result['reasons'])

    def test_rerank_other_request_scorers_warn(self):
        # Their specific claims are unsupported on the passthrough path, but
        # they fall back, degrade to spreading, or have no effect — the
        # diagnostic label stays scoped to the unsupported token-load claim.
        for scorer in ('latency-scorer', 'prefix-cache-scorer',
                       'context-length-aware', 'no-hit-lru-scorer',
                       'mm-embeddings-cache-scorer'):
            with self.subTest(scorer=scorer):
                result = caveats.evaluate_types([scorer], '/v1/rerank', self.data, None)
                self.assertEqual(result['severity'], 'warning')

    def test_rerank_mixed_profile_labels_the_diagnostic_component(self):
        for mixed in (['token-load-scorer', 'active-request-scorer'],
                      ['token-load-scorer', 'queue-scorer'],
                      ['token-load-scorer', 'no-hit-lru-scorer']):
            with self.subTest(scorers=mixed):
                result = caveats.evaluate_types(mixed, '/v1/rerank', self.data, None)
                self.assertEqual(result['severity'], 'diagnostic')
                self.assertTrue(any('token-load-scorer' in reason for reason in result['reasons']))

    def test_round_robin_control_is_ok(self):
        result = caveats.evaluate_types([], '/v1/rerank', self.data, None)
        self.assertEqual(result['severity'], 'ok')

    def test_diagnostic_does_not_leak_to_parsed_endpoints(self):
        for endpoint in ('/v1/chat/completions', '/v1/completions', '/v1/audio/speech'):
            with self.subTest(endpoint=endpoint):
                result = caveats.evaluate_types(['token-load-scorer'], endpoint, self.data, None)
                self.assertNotEqual(result['severity'], 'diagnostic')

    def test_metric_based_scorers_stay_warnings_on_rerank(self):
        result = caveats.evaluate_types(['kv-cache-utilization-scorer'], '/v1/rerank', self.data, None)
        self.assertEqual(result['severity'], 'warning')


if __name__ == '__main__':
    unittest.main()
