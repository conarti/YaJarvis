"""Local TLS context tests with synthetic identities, no network/real accounts."""
import os
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

from manage import PKI, write
from test_manage import MemoryPasswords

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import neon_family


class ContextTest(unittest.TestCase):
    def test_encrypted_mac_and_legacy_combined_pem(self):
        with tempfile.TemporaryDirectory(prefix="context-fixture-") as temporary:
            root = Path(temporary).resolve()
            passwords = MemoryPasswords()
            pki = PKI(root, passwords)
            pki.init()
            with patch.object(neon_family, "keychain", return_value=passwords.get("admin-mac-key").decode()) as lookup:
                context = neon_family.admin_context(root / "admin/mac.pem")
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(context.check_hostname)
                lookup.assert_called_once_with("YaJarvis-Neon-PKI-v1", "admin-mac-key", identity=root / "admin/mac.pem")
            combined = root / "legacy.pem"
            plain = pki.openssl("pkey", "-in", root / "admin/mac-key.pem", "-passin", "@PASS0@",
                                passwords=(passwords.get("admin-mac-key"),))
            write(combined, (root / "admin/mac.pem").read_bytes() + plain)
            with patch.object(neon_family, "keychain", side_effect=AssertionError("Unexpected lookup")):
                context = neon_family.admin_context(combined)
                self.assertTrue(context.check_hostname)
            combined.chmod(0o644)
            with self.assertRaises(ValueError):
                neon_family.admin_context(combined)

    def test_pki_directory_is_derived_or_explicitly_configured(self):
        with tempfile.TemporaryDirectory(prefix="path-fixture-") as temporary:
            root = Path(temporary).resolve()
            (root / "admin").mkdir(mode=0o700)
            (root / "tools").mkdir(mode=0o700)
            write(root / "tools/keychain", b"synthetic bridge placeholder")
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(neon_family.pki_root(root / "admin/mac.pem"), root)
                with self.assertRaises(ValueError):
                    neon_family.pki_root()
            with patch.dict(os.environ, {"NEON_PKI_DIR": str(root / "explicit")}, clear=True):
                self.assertEqual(neon_family.pki_root(root / "admin/mac.pem"), root / "explicit")


if __name__ == "__main__":
    os.umask(0o077)
    unittest.main()
