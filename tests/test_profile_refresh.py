"""Profile refresh uses one cluster snapshot and reports local write failures."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dashboard' / 'backend'))
import app
import builder


CONFIG = '''
apiVersion: llm-d.ai/v1
plugins:
  - name: queue
    type: queue-scorer
  - name: active
    type: active-request-scorer
  - name: picker
    type: max-score-picker
schedulingProfiles:
  - name: mixed
    plugins:
      - pluginRef: queue
        weight: 2
      - pluginRef: active
        weight: 1
      - pluginRef: picker
'''


def snapshot(text=CONFIG):
    return {'text': text, 'configmap': {'metadata': {'resourceVersion': '42'}}, 'configmap_name': 'epp-config',
            'config_key': 'epp.yaml', 'resource_version': '42'}


class ProfileRefreshTests(unittest.TestCase):
    def setUp(self):
        self.request = builder.SyncMapRequest(namespace='test', epp_deployment='epp', epp_container='epp')

    def test_one_snapshot_produces_both_views_and_the_saved_map(self):
        request = builder.SyncMapRequest(
            namespace=" test ", epp_deployment=" endpoint-picker-epp ", epp_container=" epp ",
            configmap=" epp-config ", config_key=" epp.yaml ",
        )
        with tempfile.TemporaryDirectory() as directory:
            map_file = Path(directory) / 'profiles.json'
            with patch.object(app.cluster, 'fetch_config', return_value=snapshot()) as fetch, \
                 patch.object(builder, 'SCRIPT_MAP_LOCAL', map_file):
                result = app.refresh_profiles(request)
            fetch.assert_called_once_with("test", "endpoint-picker-epp", "epp", "epp-config", "epp.yaml")
            saved = json.loads(map_file.read_text())
        self.assertEqual(result['profiles']['resource_version'], '42')
        self.assertEqual(result['builder']['resource_version'], '42')
        self.assertEqual(result['profiles']['profiles'][0]['scorers'][0]['weight'], 2)
        self.assertEqual(saved['profiles'], {'mixed': 'queue-scorer (2) + active-request-scorer (1)'})
        self.assertIn('resourceVersion 42', saved['source'])
        self.assertTrue(result['sync']['ok'])

    def test_detects_profile_header_and_uses_the_same_snapshot_as_profiles(self):
        configured = CONFIG.replace("plugins:\n", """plugins:
  - type: header-profile-handler
    parameters:
      headerName: X-Cluster-Profile
      defaultProfile: mixed
""", 1) + "  - name: alternate\n    plugins: []\n"
        with patch.object(app.cluster, 'fetch_config', return_value=snapshot(configured)) as fetch, \
             patch.object(builder, 'sync_profile_map', side_effect=OSError('read only')):
            result = app.refresh_profiles(self.request)["profiles"]
        fetch.assert_called_once()
        self.assertEqual(result["profile_header"], "X-Cluster-Profile")
        self.assertEqual(result["default_profile"], "mixed")
        self.assertTrue(result["named_profiles_supported"])

    def test_detects_router_defaults_and_single_profile(self):
        from epp_scores import profile_scorers

        configured = CONFIG.replace("plugins:\n", "plugins:\n  - type: header-profile-handler\n", 1)
        one = app.cluster.profiles_from_fetched(snapshot(configured), "test", "epp")
        self.assertEqual(one["profile_header"], "x-llm-d-epp-profile")
        self.assertEqual(one["default_profile"], "mixed")
        self.assertFalse(one["named_profiles_supported"])
        multiple = configured + "  - name: decode\n    plugins: []\n"
        result = app.cluster.profiles_from_fetched(snapshot(multiple), "test", "epp")
        self.assertEqual(result["default_profile"], "decode")
        self.assertTrue(result["named_profiles_supported"])
        self.assertEqual(profile_scorers(multiple, "default"), ("decode", {}))

        explicit_single = CONFIG.replace("plugins:\n", "plugins:\n  - type: single-profile-handler\n", 1)
        result = app.cluster.profiles_from_fetched(snapshot(explicit_single), "test", "epp")
        self.assertIsNone(result["profile_header"])
        self.assertEqual(result["default_profile"], "mixed")
        self.assertFalse(result["named_profiles_supported"])

    def test_run_preview_trims_settings_and_preserves_prompt(self):
        params = app.bench.RunParams(
            profiles=["default"], url=" https://gateway.example ", namespace=" test ",
            epp_deployment=" endpoint-picker-epp ", epp_container=" epp ",
            session_header=" x-session-token ", session_length=2, prompt="  preserve this  ",
        )
        argv = app.manager.preview(params)["profiles"][0]["argv"]
        for flag, value in (
            ("--url", "https://gateway.example"), ("--namespace", "test"),
            ("--epp-deployment", "endpoint-picker-epp"), ("--epp-container", "epp"),
            ("--session-header", "x-session-token"), ("--prompt", "  preserve this  "),
        ):
            self.assertEqual(argv[argv.index(flag) + 1], value)

    def test_preview_uses_the_resolved_header_and_rejects_collisions(self):
        from bench import RunParams
        from pydantic import ValidationError
        from request_headers import validate_headers

        params = RunParams(profiles=["mixed"], profile_header="x-llm-d-epp-profile")
        argv = app.manager.preview(params)["profiles"][0]["argv"]
        self.assertEqual(argv[argv.index("--profile-header") + 1], "x-llm-d-epp-profile")
        for invalid in ("invalid header", "CONTENT-TYPE", "Content-Length"):
            with self.subTest(header=invalid), self.assertRaises(ValidationError):
                RunParams(profiles=["mixed"], profile_header=invalid)
        with self.assertRaisesRegex(ValidationError, "session header conflicts"):
            RunParams(profiles=["mixed"], profile_header="x-affinity", session_header="X-Affinity", session_length=2)
        validate_headers("x-affinity", "X-Affinity", False)

    def test_save_failure_keeps_loaded_profiles_and_reports_warning(self):
        with patch.object(app.cluster, 'fetch_config', return_value=snapshot()), \
             patch.object(builder, 'sync_profile_map', side_effect=OSError('disk full')):
            result = app.refresh_profiles(self.request)
        self.assertEqual(result['profiles']['profiles'][0]['name'], 'mixed')
        self.assertEqual(result['builder']['profiles'][0]['name'], 'mixed')
        self.assertFalse(result['sync']['ok'])
        self.assertIn('disk full', result['sync']['error'])

    def test_implicit_default_profile_is_in_both_list_and_map(self):
        implicit = CONFIG.split('schedulingProfiles:')[0]
        with tempfile.TemporaryDirectory() as directory:
            map_file = Path(directory) / 'profiles.json'
            with patch.object(app.cluster, 'fetch_config', return_value=snapshot(implicit)), \
                 patch.object(builder, 'SCRIPT_MAP_LOCAL', map_file):
                result = app.refresh_profiles(self.request)
            saved = json.loads(map_file.read_text())
        self.assertEqual(result['profiles']['profiles'][0]['name'], 'default')
        self.assertEqual(saved['profiles'], {'default': 'queue-scorer (1) + active-request-scorer (1)'})


if __name__ == '__main__':
    unittest.main()
