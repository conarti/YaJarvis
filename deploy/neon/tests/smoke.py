"""Local Docker fixtures only; temporary CA/keys are deleted, no real hosts contacted."""
import http.client
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "midi.belouscloud.ru"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, **kwargs).stdout.strip()


def main():
    with tempfile.TemporaryDirectory(prefix="neon-mtls-fixture-") as temporary:
        work = Path(temporary)
        os.chmod(work, 0o700)
        (work / "newcerts").mkdir()
        (work / "index").touch()
        (work / "serial").write_text("1000\n")
        (work / "crlnumber").write_text("1000\n")
        (work / "ca.conf").write_text(f"""[ca]
default_ca=local
[local]
dir={work}
database=$dir/index
new_certs_dir=$dir/newcerts
serial=$dir/serial
crlnumber=$dir/crlnumber
certificate=$dir/client-ca.pem
private_key=$dir/ca-key.pem
default_md=sha256
default_days=2
default_crl_days=2
policy=names
[names]
commonName=supplied
[client]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
""")
        def openssl(*args):
            return run("openssl", *map(str, args))
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                "-subj", "/CN=Temporary fixture CA", "-addext", "basicConstraints=critical,CA:TRUE",
                "-keyout", work / "ca-key.pem", "-out", work / "client-ca.pem")
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                "-subj", f"/CN={DOMAIN}", "-addext", f"subjectAltName=DNS:{DOMAIN},DNS:other.invalid",
                "-keyout", work / "server-key.pem", "-out", work / "server-fullchain.pem")
        for name in ("mac", "phone", "outsider"):
            openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN=fixture-{name}",
                    "-keyout", work / f"{name}.key", "-out", work / f"{name}.csr")
            if name == "outsider":
                openssl("x509", "-req", "-in", work / f"{name}.csr", "-signkey", work / f"{name}.key",
                        "-days", "2", "-out", work / f"{name}.pem")
            else:
                openssl("ca", "-batch", "-config", work / "ca.conf", "-extensions", "client",
                        "-in", work / f"{name}.csr", "-out", work / f"{name}.pem")
        def crl():
            openssl("ca", "-gencrl", "-config", work / "ca.conf", "-out", work / "client-crl.pem")
        crl()
        config = (ROOT / "nginx/midi.conf").read_text()
        # Also exercise a second TLS virtual host: no certificate and mismatched SNI
        # must never bypass the target virtual host's certificate requirement.
        other = """server { listen 443 ssl default_server; server_name other.invalid;
ssl_certificate /etc/nginx/neon/tls/server-fullchain.pem;
ssl_certificate_key /etc/nginx/neon/tls/server-key.pem;
location / { return 200 'existing-site'; } }
"""
        (work / "nginx.conf").write_text("events {}\nhttp {\n" + other + config + "\n}\n")
        name = f"neon-access-test-{os.getpid()}"
        run("docker", "run", "--detach", "--rm", "--pull", "never", "--name", name,
            "--publish", "127.0.0.1::443", "--volume", f"{work}:/etc/nginx/neon/tls:ro",
            "--volume", f"{work}/nginx.conf:/etc/nginx/nginx.conf:ro",
            "--volume", f"{ROOT}/tests/upstream.sh:/fixture-upstream:ro",
            "nginx:stable-alpine")
        try:
            port = int(run("docker", "port", name, "443/tcp").rsplit(":", 1)[1])
            run("docker", "exec", name, "nginx", "-t")
            run("docker", "exec", "-d", name, "sh", "-c",
                "echo $$ >/tmp/fixture.pid; exec nc -lk -s 127.0.0.1 -p 18081 -e /fixture-upstream")
            def request(client="mac", path="/", body=None, headers=None, sni=DOMAIN):
                context = ssl.create_default_context(cafile=str(work / "server-fullchain.pem"))
                if client:
                    context.load_cert_chain(work / f"{client}.pem", work / f"{client}.key")
                # Connect only to local mapped port, while retaining real SNI/Host verification.
                conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=8)
                conn.connect = lambda: connect(conn, context, sni, port)
                conn.request("POST" if body is not None else "GET", path, body,
                             {"Host": DOMAIN, **(headers or {})})
                return conn, conn.getresponse()
            def denied(client=None, sni=DOMAIN):
                try:
                    c, r = request(client, sni=sni)
                    assert r.status in (400, 403, 421), r.status
                    assert b"offline" not in r.read()
                    c.close()
                except ssl.SSLError:
                    pass
            for _ in range(50):
                try:
                    c, r = request(); assert r.status == 200; r.read(); c.close(); break
                except (ConnectionError, OSError):
                    time.sleep(0.1)
            else:
                raise AssertionError("local nginx unavailable")
            for client in ("mac", "phone"):
                c, r = request(client); assert r.status == 200; r.read(); c.close()
            denied(); denied("outsider"); denied(sni="other.invalid")
            c, r = request(path="/protected"); assert r.status == 401; r.read(); c.close()
            c, r = request(path="/protected", headers={"Authorization": "Bearer fixture-only"})
            assert r.status == 200; assert r.read() == b"authorized"; c.close()
            c, r = request(path="/cookie", headers={"Cookie": "fixture=returned"})
            flags = r.getheader("Set-Cookie").lower()
            assert "secure" in flags and "httponly" in flags and "samesite=lax" in flags
            assert r.read() == b"fixture=returned"; c.close()
            start = time.monotonic()
            c, r = request(path="/events")
            assert r.getheader("Content-Type") == "text/event-stream"
            assert r.readline() == b"data: first\n"
            assert time.monotonic() - start < 1.5, "SSE buffered until second event"
            assert b"second" in r.read(); c.close()
            c, r = request(path="/upload", body=b"x" * (32 * 1024 * 1024))
            assert r.status == 200; assert r.read() == b"33554432"; c.close()
            c, r = request(path="/upload", headers={"Content-Length": str(32 * 1024 * 1024 + 1)})
            assert r.status == 413; r.read(); c.close()
            openssl("ca", "-config", work / "ca.conf", "-revoke", work / "mac.pem")
            crl()
            run("docker", "exec", name, "nginx", "-s", "reload")
            time.sleep(0.3)
            denied("mac")
            c, r = request("phone"); assert r.status == 200; r.read(); c.close()
            run("docker", "exec", name, "sh", "-c", "kill $(cat /tmp/fixture.pid)")
            time.sleep(0.2)
            c, r = request("phone"); assert r.status == 503
            assert b"offline" in r.read(); c.close()
            denied(); denied("mac"); denied("outsider"); denied(sni="other.invalid")
            print("PASS: nginx syntax; Mac/phone mTLS; no/wrong/revoked certificate denied; "
                  "individual CRL; panel auth; cookies; live SSE; 32MiB/413; TLS-gated offline503")
        finally:
            run("docker", "rm", "--force", name)


def connect(conn, context, sni, port):
    import socket
    conn.sock = context.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=8),
                                    server_hostname=sni)


if __name__ == "__main__":
    main()
