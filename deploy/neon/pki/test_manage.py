"""Synthetic local PKI only. Tests never access Keychain or external hosts."""
import os
import datetime
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

from manage import PKI, write


class MemoryPasswords:
    def __init__(self):
        self.values = {}

    def exists(self, account):
        return account in self.values

    def create(self, account):
        if self.exists(account):
            raise ValueError("Duplicate test account")
        self.values[account] = secrets.token_urlsafe(36).encode()
        return self.values[account]

    def get(self, account):
        return self.values[account]


class PKITest(unittest.TestCase):
    def test_isolated_certificates_encryption_revocation_and_signing(self):
        with tempfile.TemporaryDirectory(prefix="fixture-") as temporary:
            root = Path(temporary).resolve()
            passwords = MemoryPasswords()
            pki = PKI(root, passwords)
            pki.init()
            self.assertEqual(json.loads((root / "inventory.json").read_text())["crl_days"], 365)
            for ca in ("admin",):
                dates = pki.openssl("crl", "-in", root / ca / "client-crl.pem", "-noout",
                                     "-lastupdate", "-nextupdate").decode().splitlines()
                times = [datetime.datetime.strptime(s.split("=", 1)[1], "%b %d %H:%M:%S %Y %Z") for s in dates]
                self.assertEqual(times[1] - times[0], datetime.timedelta(days=365))
                self.assertIn("default_crl_days=365", (root / ca / "ca.conf").read_text())
            self.assertEqual(len(set(passwords.values.values())), 6)
            for path in (root / "admin/ca-key.pem",
                         root / "admin/mac-key.pem", root / "admin/phone-key.pem",
                         root / "signing/ed25519-key.pem"):
                self.assertIn(b"BEGIN ENCRYPTED PRIVATE KEY", path.read_bytes())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertFalse((root / "family-stable-client.pem").exists())
            self.assertEqual((root / "admin").stat().st_mode & 0o777, 0o700)
            for ca, clients in (("admin", ("mac", "phone")),):
                for client in clients:
                    result = pki.openssl("verify", "-purpose", "sslclient", "-CAfile",
                                         root / ca / "client-ca.pem", root / ca / f"{client}.pem")
                    self.assertIn(b": OK", result)
                    cert = pki.openssl("x509", "-in", root / ca / f"{client}.pem", "-text", "-noout")
                    self.assertIn(b"TLS Web Client Authentication", cert)
                    self.assertIn(b"CA:FALSE", cert)
            for client in ("mac", "phone"):
                pki.openssl("pkcs12", "-in", root / "admin" / f"{client}.p12", "-passin", "@PASS0@",
                            "-noout", passwords=(passwords.get(f"admin-{client}-p12"),))
                with self.assertRaises(RuntimeError):
                    pki.openssl("pkcs12", "-in", root / "admin" / f"{client}.p12", "-passin", "@PASS0@",
                                "-noout", passwords=(b"deliberately-wrong-fixture-password",))
            pki.revoke("admin", "mac")
            revoked = subprocess.run(["openssl", "verify", "-crl_check", "-CAfile",
                                       str(root / "admin/client-ca.pem"), "-CRLfile",
                                       str(root / "admin/client-crl.pem"), str(root / "admin/mac.pem")],
                                      capture_output=True)
            self.assertNotEqual(revoked.returncode, 0)
            self.assertIn(b"certificate revoked", revoked.stderr)
            self.assertIn(b": OK", pki.openssl("verify", "-crl_check", "-CAfile", root / "admin/client-ca.pem",
                                               "-CRLfile", root / "admin/client-crl.pem", root / "admin/phone.pem"))
            pki.crl("admin")
            message, signature = root / "fixture-payload", root / "fixture-signature"
            write(message, b"synthetic local release payload")
            pki.sign(message, signature)
            self.assertEqual(signature.stat().st_size, 64)
            result = pki.openssl("pkeyutl", "-verify", "-rawin", "-pubin", "-inkey",
                                 root / "signing/ed25519-public.pem", "-in", message, "-sigfile", signature)
            self.assertIn(b"Successfully", result)
            with self.assertRaises(ValueError):
                pki.init()


if __name__ == "__main__":
    os.umask(0o077)
    unittest.main()
