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
SESSION = "A" * 43
FLOW = "B" * 43
PANEL = "1234567890." + "a" * 64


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
        # A separate Unix-socket HTTP listener is a synthetic gateway. It has no
        # outside connectivity and shares no application data with the host.
        gate = f"""log_format gate_fixture '$request_uri|$http_cookie|$http_authorization|$http_x_neon_logout|$content_length|$http_host';
server {{
    listen unix:/run/neon-gate/gate.sock;
    access_log /tmp/gate-fixture.log gate_fixture;
    location = /verify {{
        if ($http_cookie = '__Host-NeonSession={SESSION}') {{ return 204; }}
        return 403;
    }}
    location /_access/ {{ proxy_set_header Host $http_host; proxy_pass http://127.0.0.1:18081; }}
    location / {{ return 404; }}
}}
"""
        (work / "nginx.conf").write_text("events {}\nhttp {\n" + other + config + gate + "\n}\n")
        name = f"neon-access-test-{os.getpid()}"
        run("docker", "run", "--detach", "--rm", "--pull", "never", "--name", name,
            "--publish", "127.0.0.1::443", "--volume", f"{work}:/etc/nginx/neon/tls:ro",
            "--volume", f"{work}/nginx.conf:/etc/nginx/nginx.conf:ro",
            "--volume", f"{ROOT}/tests/upstream.sh:/fixture-upstream:ro",
            "--entrypoint", "sh", "nginx:stable-alpine", "-c",
            "mkdir -p /run/neon-gate; exec nginx -g 'daemon off;'")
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
            def denied(client=None, sni=DOMAIN, path="/api/state"):
                try:
                    c, r = request(client, path=path, sni=sni,
                                   headers={"Cookie": f"__Host-NeonSession={SESSION}"} if client else {})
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
            denied("outsider", path="/_access/headers")
            c, r = request(headers={"Host": "other.invalid"})
            assert r.status == 200 and r.read() == b"existing-site"; c.close()
            for path, headers, expected in (
                ("/", {}, 303), ("/settings", {"Accept": "text/html"}, 303),
                ("/api/state", {"Accept": "text/html"}, 403),
                ("/healthz", {"Accept": "text/html"}, 403),
                ("/%61pi/state", {"Accept": "text/html"}, 403),
                ("/events", {}, 403), ("/_neon_verify", {}, 404),
                ("/verify", {}, 403), ("/_access", {}, 403),
            ):
                c, r = request(None, path=path, headers=headers)
                assert r.status == expected, (path, r.status)
                assert (r.getheader("Location") == "/_access/") == (expected == 303)
                assert b"fixture" not in r.read(); c.close()
            c, r = request(None, headers={"Cookie": f"__Host-NeonSession={SESSION}"})
            assert r.status == 200 and r.read() == b"fixture"; c.close()
            for value in ("short", "A" * 44, SESSION + "!"):
                c, r = request(None, path="/api/state", headers={"Cookie": f"__Host-NeonSession={value}"})
                assert r.status == 403; r.read(); c.close()
            mixed = f"secret=do-not-forward; __Host-NeonSession={SESSION}; __Host-NeonFlow={FLOW}; jarvis_session={PANEL}"
            c, r = request(None, path="/headers", headers={"Cookie": mixed,
                "Authorization": "Bearer fixture-only", "X-Jarvis": "fixture-jarvis",
                "X-Neon-Logout": "forged", "X-Forwarded-For": "forged"})
            fields = r.read().decode().split("|")
            assert r.status == 200 and fields[1] == f"jarvis_session={PANEL}", fields
            assert fields[2] == "Bearer fixture-only" and fields[5] == "" and fields[8] == "fixture-jarvis", fields
            assert fields[6] == DOMAIN and fields[7] != "forged" and "," not in fields[7], fields
            c.close()
            for origin in (None, "https://evil.invalid", f"https://{DOMAIN}"):
                headers = {"Cookie": mixed, "Authorization": "forged", "X-Neon-Logout": "forged",
                           "Content-Type": "application/json", "X-Jarvis": "forged"}
                if origin is not None:
                    headers["Origin"] = origin
                c, r = request(None, path="/_access/headers", body=b"{}", headers=headers)
                fields = r.read().decode().split("|")
                assert r.status == 200 and fields[0] == "/_access/headers", fields
                assert fields[1] == f"__Host-NeonSession={SESSION}; __Host-NeonFlow={FLOW}", fields
                assert fields[2] == fields[5] == fields[8] == "" and fields[3] == (origin or ""), fields
                assert fields[4] == "application/json" and fields[6] == DOMAIN, fields
                c.close()
            c, r = request(None, path="/_access/upload", body=b"gateway-body")
            assert r.status == 200 and r.read() == b"12"; c.close()
            c, r = request(None, path="/_access/upload", body=b"x" * (64 * 1024 + 1))
            assert r.status == 413; r.read(); c.close()
            c, r = request(None, path="/api/logout", headers={"Cookie": mixed, "X-Neon-Logout": "forged"})
            assert r.status == 200; r.read(); c.close()
            def cleared_logout(client, cookie=mixed):
                c, r = request(client, path="/api/logout", body=b"", headers={"Cookie": cookie})
                assert r.status == 200, r.status
                cookies = r.headers.get_all("Set-Cookie") or []
                assert any(value.startswith("__Host-NeonSession=;") and "Max-Age=0" in value
                           and "Secure" in value and "HttpOnly" in value for value in cookies), cookies
                assert any(value.startswith("jarvis_session=;") for value in cookies), cookies
                assert r.getheader("X-Fixture") == "preserved"
                assert r.read() == b"fixture"; c.close()
            cleared_logout(None)
            verification = run("docker", "exec", name, "cat", "/tmp/gate-fixture.log").splitlines()
            verify_lines = [line.split("|") for line in verification if line.startswith("/verify|")]
            assert any(row[3] == "1" for row in verify_lines), verify_lines
            assert all(row[2] == "-" and row[4] == "-" and row[5] == DOMAIN for row in verify_lines), verify_lines
            assert all(row[1] in ("-", f"__Host-NeonSession={SESSION}") for row in verify_lines), verify_lines
            assert sum(row[3] == "1" for row in verify_lines) == 1, verify_lines
            # A certificate plus a gate cookie still revokes that browser session.
            # Missing/invalid gate sessions cannot disable certificate-based logout.
            cleared_logout("phone")
            cleared_logout("phone", cookie="__Host-NeonSession=" + "C" * 43)
            before = len(run("docker", "exec", name, "cat", "/tmp/gate-fixture.log").splitlines())
            cleared_logout("phone", cookie="")
            lines = run("docker", "exec", name, "cat", "/tmp/gate-fixture.log").splitlines()
            assert len(lines) == before, "mTLS-only logout unnecessarily called gate"
            mixed_rows = [line.split("|") for line in lines if line.startswith("/verify|")][-2:]
            assert [row[1] for row in mixed_rows] == [f"__Host-NeonSession={SESSION}", "__Host-NeonSession=" + "C" * 43], mixed_rows
            assert all(row[3] == "1" for row in mixed_rows), mixed_rows
            c, r = request(path="/precondition"); assert r.status == 428; r.read(); c.close()
            c, r = request(path="/protected"); assert r.status == 401; r.read(); c.close()
            c, r = request(path="/protected", headers={"Authorization": "Bearer fixture-only"})
            assert r.status == 200; assert r.read() == b"authorized"; c.close()
            c, r = request(path="/cookie", headers={"Cookie": f"jarvis_session={PANEL}; fixture=discarded"})
            flags = r.getheader("Set-Cookie").lower()
            assert "secure" in flags and "httponly" in flags and "samesite=lax" in flags
            assert r.read() == f"jarvis_session={PANEL}".encode(); c.close()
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
            denied("mac", path="/_access/headers")
            statuses = []
            for _ in range(35):
                c, r = request(None, path="/_access/headers")
                statuses.append(r.status); r.read(); c.close()
            assert 429 in statuses and set(statuses) <= {200, 429}, statuses
            run("docker", "exec", name, "rm", "/run/neon-gate/gate.sock")
            c, r = request("phone", headers={"Cookie": mixed})
            assert r.status == 200; r.read(); c.close()
            cleared_logout("phone")
            c, r = request(None, path="/api/state", headers={"Cookie": f"__Host-NeonSession={SESSION}"})
            assert r.status == 403; r.read(); c.close()
            c, r = request(None); assert r.status == 303; r.read(); c.close()
            run("docker", "exec", name, "sh", "-c", "kill $(cat /tmp/fixture.pid)")
            time.sleep(0.2)
            c, r = request("phone"); assert r.status == 503
            assert b"offline" in r.read(); c.close()
            denied(); denied("mac"); denied("outsider"); denied(sni="other.invalid")
            print("PASS: nginx syntax; Mac/phone mTLS; no/wrong/revoked certificate denied; "
                  "individual CRL; gateway cookie auth; redirects; Unix socket isolation; logout; "
                  "panel 401/428; cookies/headers; public POST body/rate limit; live SSE; 32MiB/413; "
                  "mixed-login logout/cleared cookie; gateway-down mTLS; authorized offline503")
        finally:
            run("docker", "rm", "--force", name)


def connect(conn, context, sni, port):
    import socket
    conn.sock = context.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=8),
                                    server_hostname=sni)


if __name__ == "__main__":
    main()
