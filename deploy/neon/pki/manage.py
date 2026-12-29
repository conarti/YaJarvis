"""Local Neon CA management. Private material stays under the explicit private root."""
import argparse
import base64
import datetime
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tempfile

SERVICE = "YaJarvis-Neon-PKI-v1"
ACCOUNTS = ("admin-ca-key", "admin-mac-key", "admin-phone-key",
            "admin-mac-p12", "admin-phone-p12", "stable-signing-key")
DEFAULT_ROOT = os.environ.get("NEON_PKI_DIR")


def private_root(root):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("Private root must not be a symlink")
    root.mkdir(mode=0o700, parents=False, exist_ok=True)
    info = root.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Private root must belong to this user and have mode 0700")
    return root.resolve()


def write(path, data):
    if isinstance(data, str):
        data = data.encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def command(args, passwords=(), data=None):
    # Each password reaches OpenSSL through an anonymous pipe. Only descriptor
    # numbers occur in argv. Neither stderr nor captured private data is logged.
    descriptors = []
    try:
        final = list(map(str, args))
        for index, password in enumerate(passwords):
            read_fd, write_fd = os.pipe()
            descriptors.append(read_fd)
            with os.fdopen(write_fd, "wb") as pipe:
                pipe.write(password + b"\n")
            final = [s.replace(f"@PASS{index}@", f"fd:{read_fd}") for s in final]
        result = subprocess.run(final, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, pass_fds=tuple(descriptors))
        if result.returncode:
            raise RuntimeError("Local subprocess failed; private stderr suppressed")
        return result.stdout
    finally:
        for fd in descriptors:
            os.close(fd)


class Keychain:
    def __init__(self, root):
        self.binary = root / "tools/keychain"
        self.binary.parent.mkdir(mode=0o700, exist_ok=True)
        if not self.binary.exists():
            source = Path(__file__).with_name("keychain.swift")
            command(["swiftc", source, "-o", self.binary])
            self.binary.chmod(0o700)

    def exists(self, account):
        result = subprocess.run([self.binary, "exists", SERVICE, account],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode not in (0, 10):
            raise RuntimeError("Keychain unavailable")
        return result.returncode == 0

    def create(self, account):
        password = secrets.token_urlsafe(36).encode()
        command([self.binary, "add", SERVICE, account], data=password)
        if self.get(account) != password:
            raise RuntimeError("Keychain verification failed")
        return password

    def get(self, account):
        read_fd, write_fd = os.pipe()
        try:
            process = subprocess.Popen([self.binary, "get", SERVICE, account, str(write_fd)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       pass_fds=(write_fd,))
            os.close(write_fd)
            write_fd = None
            with os.fdopen(read_fd, "rb") as pipe:
                value = pipe.read()
            read_fd = None
            if process.wait() or len(value) < 32:
                raise RuntimeError("Keychain password unavailable")
            return value
        finally:
            if read_fd is not None:
                os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)


class PKI:
    def __init__(self, root, keychain):
        self.root, self.keychain = root, keychain

    def openssl(self, *args, passwords=(), data=None):
        return command(["openssl", *args], passwords, data)

    def config(self, ca):
        directory = self.root / ca
        # All paths originate from the explicit private root, not user subjects.
        return f"""[ca]
default_ca=neon
[neon]
dir={directory}
database=$dir/index.txt
new_certs_dir=$dir/newcerts
serial=$dir/serial
crlnumber=$dir/crlnumber
certificate=$dir/client-ca.pem
private_key=$dir/ca-key.pem
default_md=sha256
default_days=365
default_crl_days=365
unique_subject=no
policy=names
[names]
commonName=supplied
[client]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
"""

    def encrypted_key(self, path, account, algorithm="EC"):
        password = self.keychain.create(account)
        args = ["genpkey", "-algorithm", algorithm]
        if algorithm == "EC":
            args += ["-pkeyopt", "ec_paramgen_curve:prime256v1"]
        self.openssl(*args, "-aes-256-cbc", "-pass", "@PASS0@", "-out", path,
                     passwords=(password,))
        path.chmod(0o600)

    def create_ca(self, ca):
        d = self.root / ca
        d.mkdir(mode=0o700)
        (d / "newcerts").mkdir(mode=0o700)
        write(d / "index.txt", b"")
        write(d / "serial", secrets.token_hex(16) + "\n")
        write(d / "crlnumber", "1000\n")
        write(d / "ca.conf", self.config(ca))
        account = f"{ca}-ca-key"
        self.encrypted_key(d / "ca-key.pem", account)
        self.openssl("req", "-new", "-x509", "-sha256", "-days", "1825",
                     "-key", d / "ca-key.pem", "-passin", "@PASS0@",
                     "-subj", f"/CN=YaJarvis Neon {ca} Client CA",
                     "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                     "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                     "-addext", "subjectKeyIdentifier=hash", "-out", d / "client-ca.pem",
                     passwords=(self.keychain.get(account),))
        self.crl(ca)

    def crl(self, ca):
        d = self.root / ca
        temporary = d / "client-crl.next.pem"
        if temporary.exists():
            raise ValueError("Unfinished CRL file exists; inspect before retrying")
        self.openssl("ca", "-config", d / "ca.conf", "-gencrl", "-passin", "@PASS0@",
                     "-out", temporary, passwords=(self.keychain.get(f"{ca}-ca-key"),))
        temporary.chmod(0o600)
        temporary.replace(d / "client-crl.pem")

    def issue(self, ca, client, p12=False):
        d = self.root / ca
        account = f"{ca}-{client}-key"
        self.encrypted_key(d / f"{client}-key.pem", account)
        self.openssl("req", "-new", "-key", d / f"{client}-key.pem", "-passin", "@PASS0@",
                     "-subj", f"/CN=neon-{ca}-{client}", "-out", d / f"{client}.csr",
                     passwords=(self.keychain.get(account),))
        self.openssl("ca", "-batch", "-config", d / "ca.conf", "-extensions", "client",
                     "-passin", "@PASS0@", "-in", d / f"{client}.csr", "-out", d / f"{client}.pem",
                     "-notext", passwords=(self.keychain.get(f"{ca}-ca-key"),))
        if p12:
            p12_account = f"{ca}-{client}-p12"
            password = self.keychain.create(p12_account)
            self.openssl("pkcs12", "-export", "-in", d / f"{client}.pem",
                         "-inkey", d / f"{client}-key.pem", "-certfile", d / "client-ca.pem",
                         "-name", f"Neon admin {client}", "-passin", "@PASS0@", "-passout", "@PASS1@",
                         "-out", d / f"{client}.p12", passwords=(self.keychain.get(account), password))

    def init(self):
        if any((self.root / p).exists() for p in ("admin", "signing", "inventory.json")):
            raise ValueError("PKI already exists; initialization never overwrites keys")
        if any(self.keychain.exists(account) for account in ACCOUNTS):
            raise ValueError("PKI Keychain accounts already exist; initialization refused")
        self.create_ca("admin")
        self.issue("admin", "mac", p12=True)
        self.issue("admin", "phone", p12=True)
        signing = self.root / "signing"
        signing.mkdir(mode=0o700)
        self.encrypted_key(signing / "ed25519-key.pem", "stable-signing-key", "ED25519")
        public_der = self.openssl("pkey", "-in", signing / "ed25519-key.pem", "-passin", "@PASS0@",
                                  "-pubout", "-outform", "DER",
                                  passwords=(self.keychain.get("stable-signing-key"),))
        # RFC 8410 SubjectPublicKeyInfo for Ed25519: fixed algorithm prefix + 32 bytes.
        if not public_der.startswith(bytes.fromhex("302a300506032b6570032100")) or len(public_der) != 44:
            raise RuntimeError("Unexpected Ed25519 public key encoding")
        write(signing / "ed25519-public.der", public_der)
        write(signing / "ed25519-public-key.base64", base64.b64encode(public_der[-32:]) + b"\n")
        self.openssl("pkey", "-pubin", "-inform", "DER", "-out", signing / "ed25519-public.pem", data=public_der)
        write(self.root / "inventory.json", json.dumps({"schema": 1, "created_utc": datetime.datetime.now(
              datetime.timezone.utc).isoformat(), "keychain_service": SERVICE, "accounts": ACCOUNTS,
              "ca_days": 1825, "client_days": 365, "crl_days": 365}, indent=2) + "\n")
        for path in self.root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                path.chmod(0o700 if path == self.root / "tools/keychain" else 0o600)

    def revoke(self, ca, client):
        allowed = {"admin": ("mac", "phone")}
        if client not in allowed[ca]:
            raise ValueError("Client does not belong to selected CA")
        d = self.root / ca
        self.openssl("ca", "-config", d / "ca.conf", "-revoke", d / f"{client}.pem",
                     "-crl_reason", "keyCompromise", "-passin", "@PASS0@",
                     passwords=(self.keychain.get(f"{ca}-ca-key"),))
        self.crl(ca)

    def sign(self, source, destination):
        source, destination = Path(source), Path(destination)
        if not source.is_file() or destination.exists():
            raise ValueError("Signing needs an existing input and a new signature output")
        self.openssl("pkeyutl", "-sign", "-rawin", "-inkey", self.root / "signing/ed25519-key.pem",
                     "-passin", "@PASS0@", "-in", source, "-out", destination,
                     passwords=(self.keychain.get("stable-signing-key"),))

    def check(self):
        for path in self.root.rglob("*"):
            if path.is_symlink():
                raise ValueError("Symlinks are not allowed in private PKI")
            mode = stat.S_IMODE(path.stat().st_mode)
            expected = 0o700 if path.is_dir() or path == self.root / "tools/keychain" else 0o600
            if mode != expected or path.stat().st_uid != os.getuid():
                raise ValueError("Unexpected PKI ownership or permissions")
        for ca, clients in (("admin", ("mac", "phone")),):
            d = self.root / ca
            ca_public = self.openssl("pkey", "-in", d / "ca-key.pem", "-passin", "@PASS0@", "-pubout",
                                     passwords=(self.keychain.get(f"{ca}-ca-key"),))
            if ca_public != self.openssl("x509", "-in", d / "client-ca.pem", "-pubkey", "-noout"):
                raise ValueError("CA key does not match certificate")
            for client in clients:
                self.openssl("verify", "-purpose", "sslclient", "-crl_check", "-CAfile", d / "client-ca.pem",
                             "-CRLfile", d / "client-crl.pem", d / f"{client}.pem")
                password = self.keychain.get(f"{ca}-{client}-key")
                key_public = self.openssl("pkey", "-in", d / f"{client}-key.pem", "-passin", "@PASS0@",
                                          "-pubout", passwords=(password,))
                certificate_public = self.openssl("x509", "-in", d / f"{client}.pem", "-pubkey", "-noout")
                if key_public != certificate_public:
                    raise ValueError("Client key does not match certificate")
                if ca == "admin":
                    self.openssl("pkcs12", "-in", d / f"{client}.p12", "-passin", "@PASS0@", "-noout",
                                 passwords=(self.keychain.get(f"admin-{client}-p12"),))
        checks = self.root / ".checks"
        checks.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="sign-", dir=checks) as directory:
            message, signature = Path(directory) / "payload", Path(directory) / "signature"
            write(message, b"local PKI signing consistency check")
            self.sign(message, signature)
            self.openssl("pkeyutl", "-verify", "-rawin", "-pubin", "-inkey",
                         self.root / "signing/ed25519-public.pem", "-in", message, "-sigfile", signature)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, required=not DEFAULT_ROOT)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("init")
    sub.add_parser("check")
    renew = sub.add_parser("renew-crl")
    renew.add_argument("ca", choices=("admin",))
    revoke = sub.add_parser("revoke")
    revoke.add_argument("ca", choices=("admin",))
    revoke.add_argument("client", choices=("mac", "phone"))
    sign = sub.add_parser("sign")
    sign.add_argument("source", type=Path)
    sign.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    root = private_root(args.root)
    pki = PKI(root, Keychain(root))
    if args.action == "init":
        pki.init()
    elif args.action == "renew-crl":
        pki.crl(args.ca)
    elif args.action == "revoke":
        pki.revoke(args.ca, args.client)
    elif args.action == "sign":
        pki.sign(args.source, args.destination)
    else:
        pki.check()
    print("Local PKI operation completed; no secret values were printed")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Local PKI operation failed; private diagnostics suppressed")
