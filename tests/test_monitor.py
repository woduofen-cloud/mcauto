import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from mcauto.config import Settings
from mcauto import monitor as monitor_mod
from mcauto.update import equal_or_newer_than
from mcauto.monitor import Monitor, _atomic


class MonitorConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.monitor = Monitor(Settings(data_dir=Path(tmp.name)))
        self.cfg = {"pushplus": {"token": "private-token"}, "smtp": {"password": "private-password"}}

    def test_invalid_config_does_not_stop_monitor_or_change_config(self):
        self.monitor.directory.mkdir(mode=0o700)
        data = json.dumps(self.cfg).encode()
        _atomic(self.monitor.config_path, data)
        with patch.object(self.monitor, "_invoke", return_value={"ok": False, "detail": "bad config"}), \
             patch.object(self.monitor, "_stop", side_effect=AssertionError("should not stop")):
            with self.assertRaisesRegex(ValueError, "bad config"):
                self.monitor.save({"low_samples": -1})
        self.assertEqual(self.monitor.config_path.read_bytes(), data)

    def test_install_release_checks_real_bytes_before_replacement(self):
        name = monitor_mod.monitor_asset_name()
        tag = monitor_mod.MONITOR_TAG
        binary = b"verified monitor binary"
        url = f"https://github.com/{monitor_mod.MONITOR_REPO}/releases/download/{tag}/{name}"
        asset = {"name": name, "browser_download_url": url, "size": len(binary),
                 "digest": "sha256:" + hashlib.sha256(binary).hexdigest()}
        release = {"tag_name": tag, "assets": [asset]}
        with patch.object(monitor_mod, "_release_json", return_value=release), \
             patch.object(monitor_mod.urllib.request, "urlopen", return_value=io.BytesIO(binary)) as download:
            self.assertEqual(self.monitor.install_release()["version"], tag)
        self.assertEqual(download.call_args.args[0].full_url, url)
        self.assertEqual(self.monitor.binary.read_bytes(), binary)
        with patch.object(monitor_mod, "_release_json", return_value=release), \
             patch.object(monitor_mod.urllib.request, "urlopen", return_value=io.BytesIO(b"x" * len(binary))):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                self.monitor.install_release()
        self.assertEqual(self.monitor.binary.read_bytes(), binary)
        self.assertEqual(list(self.monitor.directory.glob(".monitor-download-*")), [])

    def test_config_save_stops_then_replaces_then_starts_and_redacts(self):
        self.monitor.directory.mkdir(mode=0o700)
        _atomic(self.monitor.config_path, json.dumps(self.cfg).encode())
        order = []
        control = {"pid": 12345}

        def stop(entry):
            self.assertEqual(entry, control)
            self.assertNotIn("interval_seconds", json.loads(self.monitor.config_path.read_bytes()))
            order.append("stop")

        def start():
            value = json.loads(self.monitor.config_path.read_bytes())
            self.assertEqual(value["interval_seconds"], 30)
            self.assertEqual(value["pushplus"]["token"], self.cfg["pushplus"]["token"])
            order.append("start")


        with patch.object(self.monitor, "_invoke", return_value={"ok": True}), \
             patch.object(self.monitor, "_running", side_effect=[(control, {}), (None, {})]), \
             patch.object(self.monitor, "_stop", side_effect=stop), \
             patch.object(self.monitor, "_start", side_effect=start):
            result = self.monitor.save({"interval_seconds": 30, "smtp": {"password": ""}})
        self.assertEqual(order, ["stop", "start"])
        self.assertTrue(result["config"]["pushplus"]["token_set"])
        self.assertFalse(result["config"]["smtp"]["password_set"])
        self.assertNotIn("private-token", json.dumps(result))

    def test_install_release_rejects_unmatched_or_unverifiable_asset(self):
        name = monitor_mod.monitor_asset_name()
        tag = monitor_mod.MONITOR_TAG
        asset = {"name": name, "browser_download_url":
                 f"https://github.com/{monitor_mod.MONITOR_REPO}/releases/download/{tag}/{name}",
                 "size": 3, "digest": "sha256:" + "a" * 64}
        for other_tag, overrides in (("v0.0.0", {}), (tag, {"size": None}),
                                     (tag, {"digest": None}), (tag, {"digest": "sha256:abc"}),
                                     (tag, {"browser_download_url": "https://example.invalid/monitor"})):
            with self.subTest(tag=other_tag, overrides=overrides), \
                 patch.object(monitor_mod, "_release_json", return_value={
                     "tag_name": other_tag, "assets": [{**asset, **overrides}]}), \
                 patch.object(monitor_mod, "_download_asset") as download:
                with self.assertRaises(RuntimeError):
                    self.monitor.install_release()
                download.assert_not_called()

    def test_final_version_is_newer_than_release_candidate(self):
        self.assertFalse(equal_or_newer_than("1.23.0rc1", "v1.23.0"))
        self.assertTrue(equal_or_newer_than("1.23.0", "v1.23.0rc1"))
        self.assertTrue(equal_or_newer_than("1.23.0-rc.10", "v1.23.0rc2"))

    def test_failed_new_start_restores_previous_configuration(self):
        self.monitor.directory.mkdir(mode=0o700)
        _atomic(self.monitor.config_path, json.dumps(self.cfg).encode())
        with patch.object(self.monitor, "_invoke", return_value={"ok": True}), \
             patch.object(self.monitor, "_start", side_effect=RuntimeError("failed to start")):
            with self.assertRaisesRegex(RuntimeError, "已恢复原配置"):
                self.monitor.save({"interval_seconds": 20})
        self.assertEqual(json.loads(self.monitor.config_path.read_bytes()), self.cfg)

    @unittest.skipUnless(os.environ.get("MCAUTO_MONITOR_TEST_BINARY"), "requires built monitor binary")
    def test_real_monitor_survives_manager_exit_and_restarts_on_save(self):
        monitor = self.monitor
        monitor.install(Path(os.environ["MCAUTO_MONITOR_TEST_BINARY"]))
        self.addCleanup(monitor.stop)
        self.assertFalse(monitor.status()["running"])
        with monitor._locked():
            _atomic(monitor.config_path, json.dumps({"pushplus": self.cfg["pushplus"]}).encode())
        env = dict(os.environ, MCAUTO_HOME=str(monitor.home))
        proc = subprocess.run([sys.executable, "-B", "-m", "mcauto.cli", "monitor", "start"],
                              env=env, capture_output=True, timeout=10, check=True)
        started = json.loads(proc.stdout)
        self.assertEqual(monitor.status()["pid"], started["pid"])
        updated = monitor.save({"interval_seconds": 20, "startup_timeout_seconds": 120,
                                "alert_settings": {"example": {
                                    "crash": False, "low_tps": True, "start_failed": True,
                                    "start_timeout": True, "oom": True, "save_failed": True,
                                    "world_corrupt": True, "auth": True, "plugin": False,
                                }}})
        self.assertTrue(updated["running"])
        self.assertNotEqual(updated["pid"], started["pid"])
        self.assertEqual(updated["config"]["interval_seconds"], 20)
        self.assertEqual(updated["config"]["startup_timeout_seconds"], 120)
        self.assertFalse(updated["config"]["alert_settings"]["example"]["crash"])
        self.assertTrue(updated["config"]["alert_settings"]["example"]["auth"])
        self.assertFalse(updated["config"]["alert_settings"]["example"]["plugin"])
        monitor.stop()
        self.assertFalse(monitor.status()["running"])

    def test_status_preserves_legacy_preferences_and_instance_overrides(self):
        monitor = self.monitor
        monitor.directory.mkdir(mode=0o700)
        for name in ("alpha", "beta"):
            instance = monitor.home / "servers" / name
            instance.mkdir(parents=True)
            (instance / "mcauto.json").write_text("{}", encoding="utf-8")
        _atomic(monitor.config_path, json.dumps({
            "auth_alerts": True, "repeated_plugin_alerts": ["alpha"],
            "alert_settings": {"alpha": {"crash": False, "auth": False}},
        }).encode())
        settings = monitor.status()["alert_settings"]
        self.assertFalse(settings["alpha"]["crash"])
        self.assertFalse(settings["alpha"]["auth"])
        self.assertTrue(settings["alpha"]["plugin"])
        self.assertTrue(settings["alpha"]["oom"])
        self.assertTrue(settings["beta"]["crash"])
        self.assertTrue(settings["beta"]["auth"])
        self.assertFalse(settings["beta"]["plugin"])


@unittest.skipUnless(find_spec("fastapi") and find_spec("httpx"), "requires panel test dependencies")
class MonitorWebTests(unittest.TestCase):
    def test_status_redacts_credentials_and_save_requires_intent_header(self):
        from fastapi.testclient import TestClient
        from mcauto.web import create_app

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"MCAUTO_TOKEN": "test-auth"}):
            settings = Settings(data_dir=Path(tmp), auto_update="off")
            monitor = Monitor(settings)
            monitor.directory.mkdir(mode=0o700)
            _atomic(monitor.config_path, b'{"pushplus":{"token":"test-secret"}}')
            example = settings.servers_dir / "example"
            example.mkdir(parents=True)
            (example / "mcauto.json").write_text("{}", encoding="utf-8")
            with TestClient(create_app(settings), headers={"x-mcauto-token": "test-auth"}) as client:
                self.assertEqual(client.post("/api/monitor/config", json={}).status_code, 403)
                result = client.get("/api/monitor")
                self.assertEqual(result.status_code, 200)
                self.assertTrue(result.json()["config"]["pushplus"]["token_set"])
                self.assertEqual(result.json()["instances"], ["example"])
                self.assertFalse(result.json()["config"]["auth_alerts"])
                self.assertEqual(result.json()["config"]["repeated_plugin_alerts"], [])
                self.assertNotIn("test-secret", result.text)

    def test_monitor_status_denies_nonlocal_access_without_token(self):
        from fastapi.testclient import TestClient
        from mcauto.web import create_app

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"MCAUTO_TOKEN": ""}):
            app = create_app(Settings(data_dir=Path(tmp), auto_update="off"))
            with TestClient(app, base_url="http://panel.example") as client:
                self.assertEqual(client.get("/api/monitor").status_code, 403)
