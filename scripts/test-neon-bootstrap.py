"""Offline family setup using synthetic states and a simulated console stream."""
import base64
import hashlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import neon_bootstrap as setup
import neon_family as family


class Installation(unittest.TestCase):
    def test_allowed_users_accepts_macos_hex_output_but_does_not_transform_tokens(self):
        labels = "мама=101, папа=102, брат=103"
        for value in (labels, labels.encode().hex().upper()):
            with patch("neon_family.subprocess.check_output", return_value=(value + "\n").encode()):
                self.assertEqual(family.keychain("YaJarvis-Telegram-Parents", "allowed_users"), labels)
                self.assertEqual(family.keychain("YaJarvis-Telegram-Parents", "bot"), value)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.plugin = Path(folder.name) / "telegram.zip"
        self.supervisor = self.plugin.with_name("jarvis-supervisor-0.11.7-neon.26-arm64")
        self.plugin.write_bytes(b"fixture")
        self.supervisor.write_bytes(b"supervisor")
        self.data = {
            "/api/state": {"speaker": {"model_id": "midi", "busy": False}},
            "/api/speaker/group": {"mode": "off"},
            "/api/speaker/house": {"linked": False, "peers": []},
            "/api/music": {"playing": False},
            "/api/bluetooth": {"connected": []},
            "/api/plugins": {"installed": [{"id": "telegram"}]},
            "/api/update": {},
            "/healthz": {"ready": True, "boot_id": "before", "version": "0.11.7-neon.26"},
        }
        self.writes = []
        self.failure = False

    def fake(self, path, body=None, stream=False):
        if stream:
            return BytesIO(b"data: " + base64.b64encode(b"\nNEON_READY=" + (b"1" if self.failure else b"0") + b"\n") + b"\n")
        if body is None:
            return self.data[path]
        self.writes.append((path, body))
        if path == "/api/console/session":
            return {"id": 5}
        if path == "/api/plugins/upload":
            return {"ok": True, "plugin": {"id": "telegram", "version": "1.1.0-neon.1"}}
        if path == "/api/standalone/reboot":
            return {"rebooting": True}
        return {"ok": True}

    def apply(self, clean=True):
        with patch.object(setup, "TELEGRAM_SHA256", hashlib.sha256(b"fixture").hexdigest()):
            return setup.activate(self.fake, self.plugin, self.supervisor, confirmed_clean=clean)

    def test_refuses_unprepared_or_busy_device(self):
        with self.assertRaises(ValueError):
            self.apply(False)
        for endpoint, state in [
            ("/api/state", {"speaker": {"model_id": "mini3pro", "busy": False}}),
            ("/api/speaker/house", {"linked": True, "peers": []}),
            ("/api/speaker/group", {"mode": "lead"}),
            ("/api/music", {"playing": True}),
            ("/api/plugins", {"installed": [{"id": "telegram"}, {"id": "pc-screen"}]}),
            ("/healthz", dict(self.data["/healthz"], version="0.11.7-neon.25")),
            ("/api/update", {"stable": {"enabled": True}}),
        ]:
            with patch.dict(self.data, {endpoint: state}), self.assertRaises(ValueError):
                self.apply()
        self.plugin.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.writes, [])

    def test_failed_check_closes_session_and_blocks_upload(self):
        self.failure = True
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual([p for p, _ in self.writes],
                         ["/api/console/session", "/api/console/input", "/api/console/close"])
        self.assertNotIn(setup.ACTIVATE, self.writes[1][1]["text"])

    def test_clean_activation_activates_last(self):
        self.assertEqual(self.apply(), "before")
        paths = [p for p, _ in self.writes]
        self.assertEqual(paths.count("/api/plugins/upload"), 1)
        self.assertEqual(paths.count("/api/standalone/reboot"), 1)
        self.assertEqual(paths[-1], "/api/standalone/reboot")
        self.assertIn(setup.ACTIVATE, self.writes[-3][1]["text"])
        self.assertNotIn(setup.ACTIVATE, self.writes[1][1]["text"])

    def test_build_digest_matches(self):
        spec = Path(__file__).resolve().parents[1] / "deploy/neon/telegram/expected.json"
        self.assertEqual(setup.TELEGRAM_SHA256, json.loads(spec.read_text())["zip_sha256"])


if __name__ == "__main__":
    unittest.main()
