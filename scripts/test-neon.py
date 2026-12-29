"""Offline release checks. No real network, keychain, devices or signing keys."""
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import neon_release as release
import neon_family as family


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "jarvisd-0.11.7-neon.25-arm64"
        self.bin.write_bytes(b"synthetic test binary")
        self.info = release.describe(self.bin, "0.11.7-neon.25", "a" * 40, [])
        self.info["dirty"] = False
        self.meta = self.root / "candidate.json"
        self.meta.write_text(json.dumps(self.info))
        self.conf = self.root / "speakers"
        self.conf.write_text("mini|mini|192.0.2.1|a.local\nmidi|midi|192.0.2.2|b.local\n")

    def test_explicit_target_and_pair_guard(self):
        for bad in ("", "mini,midi", "*", "unknown", "midi"):
            with self.assertRaises(ValueError):
                release.target(self.conf, bad, False)
        self.assertEqual(release.target(self.conf, "mini", False)[0], "192.0.2.1")
        self.assertEqual(release.target(self.conf, "midi", True)[0], "192.0.2.2")
        self.conf.write_text(self.conf.read_text() * 2)
        with self.assertRaises(ValueError):
            release.target(self.conf, "mini", False)

    def test_candidate_changed_before_use(self):
        self.bin.write_bytes(b"modified")
        with self.assertRaises(ValueError):
            release.candidate(self.meta)

    def test_ship_never_calls_deploy(self):
        scripts = Path(__file__).parent
        for name in ("ship.sh", "build-midi.sh"):
            src = (scripts / name).read_text()
            for word in ("deploy-all.sh", "/api/update", " ssh ", "curl "):
                self.assertNotIn(word, src)
        for name in ("deploy-all.sh", "deploy-midi.sh"):
            src = (scripts / name).read_text()
            self.assertNotIn("ssh ", src)
            self.assertNotIn("JARVIS_HOST", src)

    def test_fail_closed_deploy(self):
        def answer(path, *args, **kwargs):
            if path == "/healthz":
                return dict(ready=True, version="old", modules=[], instance_id="old")
            if path == "/api/state":
                return dict(speaker=dict(model_id=self.model, talking=self.busy))
            if path == "/api/update/upload":
                self.uploads += 1
                return dict(ok=False)
            return dict(ok=True)
        for self.busy, self.model, uploads in [(True, "mini3pro", 0), (False, "midi", 0),
                                               (False, "mini3pro", 1)]:
            self.uploads = 0
            with self.assertRaises(ValueError):
                release.install(answer, self.info, self.bin.read_bytes(), "mini")
            self.assertEqual(self.uploads, uploads)

    def test_new_boot_and_exact_version(self):
        old = dict(ready=True, version="old", modules=[], instance_id="old")
        want = self.info["version"]
        self.assertFalse(release.verified(old, old, self.info))
        self.assertFalse(release.verified(old, dict(old, version=want), self.info))
        self.assertFalse(release.verified(old, dict(old, version=want, ready=False, instance_id="new"), self.info))
        self.assertTrue(release.verified(old, dict(old, version=want, instance_id="new"), self.info))

    def test_no_upload_during_follower_audio_or_active_music(self):
        for busy_path, status in [("/api/speaker/group", {"receiving": True}),
                                  ("/api/speaker/group", {"streaming": True}),
                                  ("/api/music", {"playing": True})]:
            def answer(path, *args):
                self.assertNotEqual(path, "/api/update/upload")
                if path == "/healthz":
                    return dict(ready=True, version="old", modules=[])
                if path == "/api/state":
                    return dict(speaker=dict(model_id="mini3pro", talking=False))
                return status if path == busy_path else {}
            with self.assertRaises(ValueError):
                release.install(answer, self.info, self.bin.read_bytes(), "mini")

    def test_offline_checked_once_and_new_process_ready(self):
        uploads = []
        def answer(path, *args):
            if path == "/healthz":
                return dict(ready=True, version=self.info["version"] if uploads else "old", modules=[],
                            instance_id="B" if uploads else "A", boot_id="same", mic=True)
            if path == "/api/state":
                return dict(speaker=dict(model_id="mini3pro", talking=False))
            if path == "/api/update/upload":
                uploads.append(args)
            return {"ok": True}
        with patch("time.sleep"):
            release.install(answer, self.info, self.bin.read_bytes(), "mini")
        self.assertEqual(uploads, [(self.bin.read_bytes(), "PUT")])

    def test_publish_rejects_bad_pin_dirty_build_and_blocked_plugin(self):
        key = self.root / "key.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", key], check=True)
        output = self.root / "releases"
        package = self.root / "package.zip"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("plugin.json", json.dumps(dict(id="telegram", version="1.1.0")))
        pin = dict(file=str(package), version="1.1.0", id="telegram", repo="newfpv/YaJarvis",
                   sha256=hashlib.sha256(package.read_bytes()).hexdigest())
        spec = dict(release_id=27, models=["midi"], plugins=[], tested_sha256=self.info["sha256"],
                    base_url=release.GITHUB_RELEASE_BASE)
        for bad in (dict(pin, sha256="0"*64), dict(pin, id="pc-screen"), dict(pin, id="../dir")):
            with self.assertRaises(ValueError):
                release.publish(self.meta, dict(spec, plugins=[bad]), key, output, 27)
            self.assertFalse((output / "stable.json").exists())
            self.assertFalse((output / "27").exists())
        release.publish(self.meta, dict(spec, plugins=[pin]), key, output, 27)
        self.assertEqual((output / "27/telegram.zip").read_bytes(), package.read_bytes())
        envelope=json.loads((output / "27/manifest.json").read_bytes())
        manifest=json.loads(base64.b64decode(envelope["payload"]))
        self.assertEqual(manifest["plugins"][0]["url"],release.GITHUB_RELEASE_BASE+"/neon-family-27/telegram.zip")
        self.meta.write_text(json.dumps(dict(self.info, dirty=True)))
        with self.assertRaises(ValueError):
            release.publish(self.meta, dict(spec, release_id=28), key, output, 28)

    def test_encrypted_signer_uses_keychain_without_prompt(self):
        key = self.root / "ed25519-key.pem"
        password = "test-only-on-stdin"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-aes-256-cbc",
                        "-pass", "stdin", "-out", key], input=(password + "\n").encode(), check=True)
        spec = dict(release_id=1, models=["midi"], plugins=[], tested_sha256=self.info["sha256"],
                    base_url=release.GITHUB_RELEASE_BASE)
        with patch.object(family, "keychain", return_value=password) as getter:
            release.publish(self.meta, spec, key, self.root / "protected", 1)
            self.assertTrue(getter.called)
        self.assertTrue((self.root / "protected/1/manifest.json").is_file())

    def test_signed_bundle(self):
        key = self.root / "key.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", key], check=True)
        output = self.root / "releases"
        spec = dict(release_id=27, models=["midi"], plugins=[], notes="test",
                    tested_sha256=self.info["sha256"], base_url=release.GITHUB_RELEASE_BASE)
        with self.assertRaises(ValueError):
            release.publish(self.meta, spec, key, output, 26)
        release.publish(self.meta, spec, key, output, 27)
        envelope = json.loads((output / "stable.json").read_text())
        data = base64.b64decode(envelope["payload"])
        payload = json.loads(data)
        self.assertEqual(payload["core"]["sha256"], hashlib.sha256(self.bin.read_bytes()).hexdigest())
        self.assertTrue(payload["approved"])
        self.assertEqual(payload["release_id"], 27)
        self.assertEqual(payload["core"]["url"], release.GITHUB_RELEASE_BASE + "/neon-family-27/jarvisd")
        (self.root / "sig").write_bytes(base64.b64decode(envelope["signature"]))
        (self.root / "msg").write_bytes(data)
        subprocess.run(["openssl", "pkeyutl", "-verify", "-inkey", key, "-rawin",
                        "-in", self.root / "msg", "-sigfile", self.root / "sig"], check=True)
        with self.assertRaises(ValueError):
            release.publish(self.meta, spec, key, output, 27)
        with self.assertRaises(ValueError):
            release.publish(self.meta, dict(spec, release_id=28, tested_sha256="b" * 64), key, output, 28)
        self.assertFalse((output / "28").exists())

    def test_public_channel_rejects_other_hosts_paths_and_suffixes_before_signing(self):
        spec=dict(release_id=1,models=["midi"],plugins=[],tested_sha256=self.info["sha256"])
        with patch.object(release,"public_key",side_effect=AssertionError("signer must not be used")):
            for base in ["https://stable.midi.belouscloud.ru/stable",release.GITHUB_RELEASE_BASE+"/",release.GITHUB_RELEASE_BASE+"?private=true","https://github.com/other/YaJarvis/releases/download","http://github.com/conarti/YaJarvis/releases/download"]:
                with self.assertRaises(ValueError):
                    release.publish(self.meta,dict(spec,base_url=base),self.root/"unused-key",self.root/"unused-output",1)
        self.assertFalse((self.root/"unused-output").exists())


    def test_retained_validates_exact_files_unique_ids_and_xray_resources(self):
        basic=dict(id="telegram",version="1.1.0-neon.1",files={"plugin.json":"a"*64,"main.lua":"b"*64})
        self.assertEqual(release.retained_pins(dict(plugins=[],retained=[basic])),[basic])
        vpn=dict(id="vpn",version="0.5.0",files={name:"a"*64 for name in ["plugin.json","plugin","xray","geoip.dat","geosite.dat"]})
        self.assertEqual(release.retained_pins(dict(plugins=[],retained=[vpn])),[vpn])
        bad=[dict(basic,files={"plugin.json":"a"*64}),dict(basic,files={"plugin.json":"a"*64,"main.lua":"bad"}),
             dict(basic,files={"plugin.json":"a"*64,"main.lua":"a"*64,"settings.json":"a"*64}),
             dict(basic,files={"plugin.json":"a"*64,"main.lua":"a"*64,"../main.lua":"a"*64}),
             dict(basic,url="https://example.org/should-not-be-an-asset"),dict(basic,id="pc-control"),
             dict(vpn,files={"plugin.json":"a"*64,"plugin":"a"*64})]
        for entry in bad:
            with self.assertRaises(ValueError):release.retained_pins(dict(plugins=[],retained=[entry]))
        with self.assertRaises(ValueError):release.retained_pins(dict(plugins=[basic],retained=[basic]))
        with self.assertRaises(ValueError):release.retained_pins(dict(plugins=[],retained=[basic,basic]))
        with self.assertRaises(ValueError):release.retained_pins(dict(plugins=[],retained=[dict(basic,id=f"id-{n}") for n in range(65)]))

    def test_retained_publication_contains_no_plugin_archives(self):
        key=self.root/"unused-key.pem"
        retained=[dict(id="telegram",version="1.1.0-neon.1",files={"plugin.json":"a"*64,"main.lua":"b"*64})]
        spec=dict(release_id=27,models=["midi"],plugins=[],retained=retained,tested_sha256=self.info["sha256"],base_url=release.GITHUB_RELEASE_BASE)
        with patch.object(release,"public_key",return_value="A"*44),patch.object(release,"signer_command",return_value=b"s"*64):
            release.publish(self.meta,spec,key,self.root/"public-core-only",27)
        folder=self.root/"public-core-only/27"
        self.assertEqual({p.name for p in folder.iterdir()},{"jarvisd","manifest.json"})
        envelope=json.loads((folder/"manifest.json").read_bytes());payload=json.loads(base64.b64decode(envelope["payload"]))
        self.assertEqual(payload["retained"],retained)
        self.assertEqual(payload["plugins"],[])
        self.assertTrue((self.root/"public-core-only/stable.json").is_file())
        self.assertEqual(payload["core"]["url"],release.GITHUB_RELEASE_BASE+"/neon-family-27/jarvisd")


class FamilyBindingTest(unittest.TestCase):
    def setUp(self):
        self.writes = []
        self.responses = {
            "/api/state": {"speaker": {"model_id": "midi", "busy": False}},
            "/api/speaker/group": {"mode": "off"},
            "/api/speaker/house": {"linked": False, "peers": []},
            "/api/update": {"stable": {"enabled": True, "config_valid": True, "supervisor_ready": True}},
            "/api/plugins": {"installed": [{"id": "telegram", "kind": "lua", "version": "1.1.0-neon.1", "enabled": True, "running": True}]},
        }
        def lookup(_, name, identity=None):
            return "мама=101, папа=102, брат=103" if name == "allowed_users" else "0:" + "x" * 36
        mocked = patch.object(family, "keychain", lookup)
        mocked.start()
        self.addCleanup(mocked.stop)

    def call(self, path, body=None):
        if body is not None:
            self.writes.append((path, set(body)))
            return {"ok": True}
        return self.responses[path]

    def test_refuses_linked_house_active_pair_and_prior_snapshot(self):
        for url, bad in [
            ("/api/state", {"speaker": {"model_id": "mini3pro", "busy": False}}),
            ("/api/speaker/house", {"linked": True, "peers": []}),
            ("/api/speaker/group", {"mode": "lead"}),
            ("/api/plugins", {"installed": [{"id":"telegram", "kind":"lua", "version":"1.1.0"}]}),
            ("/api/update", {}),
            ("/api/update", {"stable": dict(self.responses["/api/update"]["stable"], error="corrupt")}),
            ("/api/update", {"stable": dict(self.responses["/api/update"]["stable"], can_rollback=True)}),
        ]:
            with patch.dict(self.responses, {url: bad}), self.assertRaises(ValueError):
                family.configure(self.call, apply=True)
        self.assertEqual(self.writes, [])

    def test_dry_run_and_atomic_binding(self):
        family.configure(self.call)
        self.assertEqual(self.writes, [])
        family.configure(self.call, apply=True)
        self.assertEqual(self.writes, [("/api/plugins/telegram/settings",
                                       {"bot_token", "allowed_users", "speak_on_speaker", "receive_updates"})])


if __name__ == "__main__":
    unittest.main()
