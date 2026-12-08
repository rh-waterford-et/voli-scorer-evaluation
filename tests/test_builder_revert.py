"""Builder apply and revert jobs against the fake cluster.

The original bug: start_revert ignored the backup's saved ConfigMap and
key (re-discovering them from the deployment) and hardcoded the container
name, so a revert after an apply that used overrides could patch a
different ConfigMap than the one the backup came from. The saved target is
authoritative; only the container name is missing from old backups (legacy
default "epp").

The revert job runs end-to-end against dashboard/dev/fake_oc.py through
VOLI_OC_CMD, exactly like the documented offline apply testing.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "dashboard" / "backend")]

import builder  # noqa: E402

NAMESPACE = "test-ns"
DEPLOYMENT = "epp-deploy"
# What discovery would resolve: the deployment's mounted ConfigMap.
DISCOVERED_TEXT = "discovered: true\n"
# What the apply left behind in the saved ConfigMap (a profile it added),
# and the original content the backup holds. They differ so the final
# content assertion proves the backup text actually replaced the modified
# text. Both parse as EPP config for the verify and sync steps.
MODIFIED_TEXT = (
    "apiVersion: llm-d.ai/v1\n"
    "schedulingProfiles:\n"
    "  - name: added-by-apply\n"
    "    plugins: []\n"
)
ORIGINAL_TEXT = "apiVersion: llm-d.ai/v1\nschedulingProfiles: []\n"


def make_deployment(container):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": DEPLOYMENT, "namespace": NAMESPACE},
        "spec": {
            "template": {
                "spec": {
                    "containers": [{
                        "name": container,
                        "image": "fake-epp:latest",
                        "args": ["--config-file=/config/discovered.yaml"],
                        "volumeMounts": [{"name": "epp-config", "mountPath": "/config"}],
                    }],
                    "volumes": [{"name": "epp-config", "configMap": {"name": "discovered-cm"}}],
                }
            }
        },
        "_status": "ready",
    }


def make_configmap(name, key, text):
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": NAMESPACE, "resourceVersion": "10"},
        "data": {key: text},
    }


class BuilderWeightTests(unittest.TestCase):
    def test_yaml_omits_only_a_lone_default_weight(self):
        cases = (
            ([{"name": "queue"}], [{"pluginRef": "queue"}]),
            ([{"name": "queue", "weight": 1}], [{"pluginRef": "queue"}]),
            ([{"name": "queue", "weight": 1.5}], [{"pluginRef": "queue", "weight": 1.5}]),
            (
                [{"name": "queue"}, {"name": "latency", "weight": 2}],
                [{"pluginRef": "queue", "weight": 1}, {"pluginRef": "latency", "weight": 2}],
            ),
        )
        for scorers, expected in cases:
            with self.subTest(scorers=scorers):
                operation = builder.BuilderOperation(action="create", profile="test", scorers=scorers)
                text = builder.compose_text(ORIGINAL_TEXT, operation, "picker", [])
                [profile] = builder.load_config(text)["schedulingProfiles"]
                self.assertEqual(profile["plugins"], [*expected, {"pluginRef": "picker"}])


class BuilderJobTests(unittest.TestCase):
    def setUp(self):
        self._cleanup = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup.cleanup)
        temp = Path(self._cleanup.name)
        self.state_path = temp / "fake-oc-state.json"
        self.backup_dir = temp / "backups"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.job_dir = temp / "jobs"
        self.script_map = temp / "profile_scorers_local.json"
        env = patch.dict(os.environ, {
            "VOLI_OC_CMD": str(ROOT / "dashboard" / "dev" / "fake_oc.py"),
            "FAKE_OC_STATE": str(self.state_path),
        })
        env.start()
        self.addCleanup(env.stop)
        for target, value in (
            ("BACKUP_DIR", self.backup_dir),
            ("JOB_DIR", self.job_dir),
            ("SCRIPT_MAP_LOCAL", self.script_map),
        ):
            patched = patch.object(builder, target, value)
            patched.start()
            self.addCleanup(patched.stop)
        self.manager = builder.BuilderManager()

    def seed_state(self, container):
        """A deployment whose discovered location differs from the saved target."""
        self.state_path.write_text(json.dumps({
            "configmaps": {
                f"{NAMESPACE}/discovered-cm": make_configmap(
                    "discovered-cm", "discovered.yaml", DISCOVERED_TEXT),
                f"{NAMESPACE}/saved-cm": make_configmap(
                    "saved-cm", "saved.yaml", MODIFIED_TEXT),
            },
            "deployments": {f"{NAMESPACE}/{DEPLOYMENT}": make_deployment(container)},
        }))

    def make_backup(self, **extra):
        return builder.save_backup(
            {"configmap_name": "saved-cm", "config_key": "saved.yaml",
             "resource_version": "10", "text": ORIGINAL_TEXT},
            NAMESPACE, DEPLOYMENT, "test operation", **extra,
        )

    def run_revert(self, backup_id):
        return self.wait_for_job(self.manager.start_revert(backup_id))

    def wait_for_job(self, job_id, timeout=20.0):
        deadline = time.monotonic() + timeout
        while True:
            view = self.manager.get_job(job_id)
            if view is None:
                self.fail("builder job disappeared")
            if view["status"] != "running":
                return view
            if time.monotonic() >= deadline:
                self.fail("builder job did not finish in time")
            time.sleep(0.05)

    def steps_of(self, view):
        return {step["key"]: step for step in view["steps"]}

    def state(self):
        return json.loads(self.state_path.read_text())

    def test_picker_only_profiles_can_be_created_and_edited(self):
        self.seed_state(container="epp")
        state = self.state()
        configmap = state["configmaps"][f"{NAMESPACE}/discovered-cm"]
        configmap["data"]["discovered.yaml"] = """apiVersion: llm-d.ai/v1
plugins:
  - type: header-profile-handler
  - name: score
    type: queue-scorer
  - name: picker
    type: max-score-picker
schedulingProfiles:
  - name: scored
    plugins:
      - pluginRef: score
        weight: 1
      - pluginRef: picker
"""
        self.state_path.write_text(json.dumps(state))
        for action, profile in (("create", "round-robin"), ("edit", "scored")):
            with self.subTest(action=action):
                request = builder.BuilderRequest(
                    namespace=NAMESPACE, epp_deployment=DEPLOYMENT,
                    operation=builder.BuilderOperation(action=action, profile=profile, picker="picker"),
                )
                preview = builder.preview_operation(request)
                self.assertTrue(preview["ok"], preview["errors"])
                self.assertIn("no scorers", preview["summary"])
                view = self.wait_for_job(self.manager.start_apply(request))
                self.assertEqual(view["status"], "done", view.get("error"))
                text = self.state()["configmaps"][f"{NAMESPACE}/discovered-cm"]["data"]["discovered.yaml"]
                config = builder.load_config(text)
                saved = next(p for p in config["schedulingProfiles"] if p["name"] == profile)
                self.assertEqual(saved["plugins"], [{"pluginRef": "picker"}])
                self.assertEqual(json.loads(self.script_map.read_text())["profiles"][profile], "no scorers")

        request.operation.picker = "unknown-picker"
        preview = builder.preview_operation(request)
        self.assertFalse(preview["ok"])
        self.assertTrue(any("not a picker instance" in error for error in preview["errors"]))

    def test_revert_patches_the_saved_configmap_and_key(self):
        # Discovery resolves discovered-cm / discovered.yaml; the backup
        # points at saved-cm / saved.yaml (left modified by the apply). The
        # revert must patch the saved target and leave the discovered one
        # untouched.
        self.seed_state(container="picker")
        backup = self.make_backup(epp_container="picker")
        self.assertEqual(backup["epp_container"], "picker")
        view = self.run_revert(backup["id"])
        self.assertEqual(view["status"], "done", view.get("error"))
        steps = self.steps_of(view)
        self.assertEqual(steps["patch"]["detail"], "saved-cm / saved.yaml")
        self.assertEqual(steps["restart"]["detail"], f"deployment/{DEPLOYMENT}")
        state = self.state()
        # The backup text replaced the modified content (the fixtures
        # differ, so this proves the patch landed)...
        self.assertEqual(
            state["configmaps"][f"{NAMESPACE}/saved-cm"]["data"]["saved.yaml"],
            ORIGINAL_TEXT,
        )
        self.assertNotEqual(
            state["configmaps"][f"{NAMESPACE}/saved-cm"]["data"]["saved.yaml"],
            MODIFIED_TEXT,
        )
        self.assertEqual(
            state["configmaps"][f"{NAMESPACE}/discovered-cm"]["data"]["discovered.yaml"],
            DISCOVERED_TEXT,
        )

    def test_missing_target_stops_before_patch_or_restart(self):
        # A backup whose ConfigMap no longer exists must fail the check
        # step and never patch or restart anything.
        self.seed_state(container="epp")
        backup = self.make_backup()
        backup["configmap"] = "missing-cm"
        (self.backup_dir / f"{backup['id']}.json").write_text(json.dumps(backup))
        view = self.run_revert(backup["id"])
        self.assertEqual(view["status"], "failed")
        steps = self.steps_of(view)
        self.assertEqual(steps["check"]["status"], "failed")
        self.assertIn("missing-cm", steps["check"]["detail"])
        self.assertEqual(steps["backup"]["status"], "pending")
        self.assertEqual(steps["patch"]["status"], "pending")
        self.assertEqual(steps["restart"]["status"], "pending")
        state = self.state()
        self.assertEqual(
            state["configmaps"][f"{NAMESPACE}/saved-cm"]["data"]["saved.yaml"],
            MODIFIED_TEXT,
        )

    def test_backup_without_container_falls_back_to_epp(self):
        # Old backups predate the epp_container field; the legacy default
        # "epp" must keep resolving the container (the deployment's only
        # container is named "epp" here).
        self.seed_state(container="epp")
        backup = {
            "id": "legacy-backup",
            "created_at": "2026-12-03T00:00:00Z",
            "namespace": NAMESPACE,
            "epp_deployment": DEPLOYMENT,
            "configmap": "saved-cm",
            "config_key": "saved.yaml",
            "resource_version": "9",
            "operation": "legacy operation",
            "text": ORIGINAL_TEXT,
        }
        (self.backup_dir / "legacy-backup.json").write_text(json.dumps(backup))
        view = self.run_revert("legacy-backup")
        self.assertEqual(view["status"], "done", view.get("error"))
        state = self.state()
        self.assertEqual(
            state["configmaps"][f"{NAMESPACE}/saved-cm"]["data"]["saved.yaml"],
            ORIGINAL_TEXT,
        )


if __name__ == "__main__":
    unittest.main()
