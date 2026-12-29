"""Exercise the real access gate with synthetic passkeys; no external targets.

Run with a built gate binary as the positional argument. Requires an existing
Playwright installation, Google Chrome and openssl; installs nothing. Chrome
resolves the test origin only to a loopback HTTPS fixture, which forwards access
requests to the gate's temporary Unix socket. All other DNS is blocked.
"""
import argparse
import http.client
import http.server
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ORIGIN = "https://midi.belouscloud.ru"
COOKIE = "__Host-NeonSession"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
MARKER = "Local protected fixture"


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Gate:
    def __init__(self, binary, work):
        self.binary = str(binary)
        self.socket = work / "gate.sock"
        self.env = {**os.environ, "NEON_STATE_DIR": str(work / "state"),
                    "NEON_SOCKET": str(self.socket)}
        Path(self.env["NEON_STATE_DIR"]).mkdir(mode=0o700)
        self.process = None

    def start(self):
        self.process = subprocess.Popen([self.binary, "serve"], env=self.env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if self.process.poll() is not None:
                raise AssertionError("gate exited before listening")
            try:
                self.request("GET", "/verify")
                return
            except (OSError, http.client.HTTPException):
                time.sleep(0.05)
        raise AssertionError("gate did not create its local Unix listener")

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
            self.process = None
            self.socket.unlink(missing_ok=True)

    def invite(self, *args):
        result = subprocess.run([self.binary, "invite", *args], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, check=True)
        token = result.stdout.strip()
        assert re.fullmatch(r"[A-Za-z0-9_-]+", token), "unexpected invitation output"
        return token

    def request(self, method, path, body=None, headers=None):
        conn = UnixHTTP(self.socket)
        try:
            forwarded = {key: value for key, value in (headers or {}).items()
                         if key.lower() not in ("host", "connection", "transfer-encoding")}
            conn.request(method, path, body=body,
                         headers={"Host": urlsplit(ORIGIN).hostname, **forwarded})
            response = conn.getresponse()
            response_headers = {}
            for key, value in response.getheaders():
                key = key.lower()
                separator = "\n" if key == "set-cookie" else ", "
                response_headers[key] = (response_headers[key] + separator + value
                                         if key in response_headers else value)
            return response.status, response_headers, response.read()
        finally:
            conn.close()


def session(context):
    cookies = [c for c in context.cookies(ORIGIN) if c["name"] == COOKIE]
    assert len(cookies) == 1, "expected one authenticated session cookie"
    cookie = cookies[0]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie["value"]), "invalid session encoding"
    assert cookie["secure"] and cookie["httpOnly"], "session cookie flags missing"
    assert cookie["sameSite"] == "Strict" and cookie["path"] == "/", "session scope incorrect"
    assert cookie["domain"] == urlsplit(ORIGIN).hostname, "session domain incorrect"


def local_proxy(gate, work, tokens, leaked):
    """TLS and redirect fixture; every upstream request uses only the Unix socket."""
    cert, key = work / "server.pem", work / "server.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-days", "1", "-subj", "/CN=" + urlsplit(ORIGIN).hostname,
                    "-keyout", str(key), "-out", str(cert)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.forward()

        def do_POST(self):
            self.forward()

        def forward(self):
            if any(secret in self.path or secret in self.headers.get("Referer", "")
                   for secret in tokens):
                leaked.append(True)
            headers = dict(self.headers)
            if self.path.startswith("/_access/"):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                status, response_headers, body = gate.request(self.command, self.path, body, headers)
            else:
                status, _, _ = gate.request("GET", "/verify", headers=headers)
                status, response_headers, body = (
                    (200, {"content-type": "text/plain"}, MARKER.encode()) if status == 204
                    else (303, {"location": "/_access/"}, b""))
            self.send_response(status)
            for name, value in response_headers.items():
                if name.lower() not in ("content-length", "transfer-encoding", "connection"):
                    for part in value.split("\n"):
                        self.send_header(name, part)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def exercise(binary, screenshot):
    with tempfile.TemporaryDirectory(prefix="neon-passkey-", dir="/private/tmp") as directory:
        work = Path(directory)
        os.chmod(work, 0o700)
        gate = Gate(binary, work)
        tokens = []
        unexpected = []
        leaked = []
        proxy = None
        try:
            gate.start()
            token = gate.invite()
            tokens.append(token)
            proxy = local_proxy(gate, work, tokens, leaked)
            mapping = f"MAP {urlsplit(ORIGIN).hostname} 127.0.0.1:{proxy.server_port}, MAP * ~NOTFOUND"
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path=CHROME, headless=True,
                    args=["--host-resolver-rules=" + mapping,
                          "--no-proxy-server", "--disable-quic",
                          "--disable-background-networking", "--disable-component-update",
                          "--disable-sync", "--no-first-run"])
                context = browser.new_context(service_workers="block", ignore_https_errors=True)

                def route_request(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    headers = request.all_headers()
                    if any(secret in request.url or secret in headers.get("referer", "")
                           for secret in tokens):
                        leaked.append(True)
                    if parsed.scheme != "https" or parsed.netloc != urlsplit(ORIGIN).netloc:
                        unexpected.append(True)
                        route.abort("blockedbyclient")
                        return
                    route.continue_()

                context.route("**/*", route_request)
                page = context.new_page()
                page.set_default_timeout(12000)
                cdp = context.new_cdp_session(page)
                cdp.send("WebAuthn.enable")
                cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
                    "protocol": "ctap2", "transport": "internal",
                    "hasResidentKey": True, "hasUserVerification": True,
                    "isUserVerified": True, "automaticPresenceSimulation": True}})

                page.goto(ORIGIN + "/")
                assert page.url == ORIGIN + "/_access/", "anonymous root was not gated"
                page.goto("about:blank")
                page.goto(ORIGIN + "/_access/#enroll=" + token)
                assert not urlsplit(page.url).fragment, "invitation fragment was not removed"
                page.get_by_role("button", name="Создать ключ доступа", exact=True).click()
                page.wait_for_url(ORIGIN + "/")
                assert page.locator("body").inner_text() == MARKER, "registration did not grant access"
                session(context)

                # Restart revokes in-memory sessions while retaining registered keys.
                gate.stop()
                gate.start()
                page.reload()
                assert page.url == ORIGIN + "/_access/", "restart did not revoke session"
                page.get_by_role("button", name="Войти с ключом доступа", exact=True).click()
                page.wait_for_url(ORIGIN + "/")
                assert page.locator("body").inner_text() == MARKER, "passkey lost after restart"
                session(context)
                page.goto(ORIGIN + "/_access/#logout")
                assert not urlsplit(page.url).fragment, "logout fragment was not removed"
                page.get_by_role("button", name="Выйти на этом устройстве", exact=True).click()
                page.locator("#logout-section").wait_for(state="hidden")
                assert not [c for c in context.cookies(ORIGIN) if c["name"] == COOKIE], "logout kept session"
                page.goto(ORIGIN + "/")
                assert page.url == ORIGIN + "/_access/", "logout did not revoke access"

                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.locator("#action")).to_be_enabled()
                page.screenshot(path=str(screenshot), full_page=True)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "mobile overflow"
                page.get_by_role("button", name="Войти с ключом доступа", exact=True).click()
                page.wait_for_url(ORIGIN + "/")
                assert page.locator("body").inner_text() == MARKER, "mobile passkey login failed"
                session(context)

                page.goto(ORIGIN + "/_access/#logout")
                assert not urlsplit(page.url).fragment, "logout fragment was not removed"
                page.get_by_role("button", name="Выйти на этом устройстве", exact=True).click()
                page.locator("#logout-section").wait_for(state="hidden")
                page.goto("about:blank")
                page.goto(ORIGIN + "/_access/#enroll=" + token)
                page.locator("#status.error").wait_for(state="visible")
                assert page.url.startswith(ORIGIN + "/_access/"), "reused invitation granted access"
                assert not [c for c in context.cookies(ORIGIN) if c["name"] == COOKIE], "reused invitation created session"
                assert not leaked, "invitation leaked into request URL or Referer"
                assert not unexpected, "browser attempted an unexpected origin"
                browser.close()
        finally:
            gate.stop()
            if proxy is not None:
                proxy.shutdown()
                proxy.server_close()
    print("PASS: isolated browser registration; fragment removed; session flags; restart; "
          "logout; mobile passkey login; reused invitation rejected; no URL secret leaks")
    print("Screenshot:", screenshot)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--screenshot", type=Path,
                        default=Path("/private/tmp/neon-passkey-browser.png"))
    args = parser.parse_args()
    try:
        exercise(args.binary.resolve(), args.screenshot.resolve())
    except Exception as error:
        # Exception messages from browser navigation can contain enrollment URLs.
        frames = [frame for frame in traceback.extract_tb(error.__traceback__)
                  if frame.filename == __file__]
        location = f" at line {frames[-1].lineno}" if frames else ""
        detail = ": " + re.sub(r"[A-Za-z0-9_-]{43,}", "[REDACTED]", str(error))
        print("FAIL:", type(error).__name__ + location + detail,
              "(invitation and cookie details withheld)")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
