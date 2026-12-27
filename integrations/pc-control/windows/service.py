import hmac
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cookie_exporter import export_browser_cookies
from pc_browser import handle_pc_browser, handle_pc_import_cookies
from screen_state import (
    active_window_summary,
    capture_raw_bytes,
    capture_state,
    is_screencast_active,
    record_screencast_mp4,
    stop_active_screencast,
)
from ui_controller import run_quick_action, run_ui_action

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "service.log"


def write_log(line: str) -> None:
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 512 * 1024:
            LOG_PATH.write_text("", encoding="utf-8")
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except OSError:
            pass


def load_config() -> dict[str, Any]:
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    token = str(data.get("token") or "").strip()
    if len(token) < 32:
        raise RuntimeError("В config.json должен быть задан token длиной не менее 32 символов.")
    return {
        "host": str(data.get("host") or "0.0.0.0"),
        "port": int(data.get("port") or 8765),
        "token": token,
    }


class Handler(BaseHTTPRequestHandler):
    token: str = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        write_log(f"[{self.log_date_time_string()}] {self.command} {self.path}")

    def _reply(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        expected = f"Bearer {self.token}"
        return hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8"))

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 8 * 1024 * 1024:
            raise ValueError("Слишком большой запрос.")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Ожидался JSON-объект.")
        return data

    def do_GET(self) -> None:
        if not self._authorized():
            self._reply(403, {"error": "Доступ запрещён: неверный токен."})
            return
        if self.path == "/health":
            try:
                title, (w, h) = active_window_summary()
                self._reply(200, {
                    "ok": True,
                    "active_window": title,
                    "resolution": f"{w}x{h}",
                    "recording": is_screencast_active(),
                })
            except Exception as exc:
                self._reply(500, {"error": f"Ошибка чтения экрана: {exc}"})
            return
        self._reply(404, {"error": "Маршрут не найден."})

    def do_POST(self) -> None:
        if not self._authorized():
            self._reply(403, {"error": "Доступ запрещён: неверный токен."})
            return
        try:
            payload = self._read_json()
            if self.path == "/screen":
                raw_scope = str(payload.get("scope") or "monitor")
                scope = raw_scope if raw_scope in ("monitor", "window", "cursor") else "monitor"
                window_title = str(payload.get("window_title") or "")
                self._reply(200, capture_state(scope=scope, window_title=window_title))
                return
            if self.path == "/cookies/export":
                domain = str(payload.get("domain") or "")
                self._reply(200, export_browser_cookies(domain_filter=domain))
                return
            if self.path == "/browser":
                self._reply(200, handle_pc_browser(payload))
                return
            if self.path == "/browser/cookies":
                self._reply(200, handle_pc_import_cookies(payload))
                return
            if self.path == "/quick":
                self._reply(200, run_quick_action(payload))
                return
            if self.path == "/ui":
                self._reply(200, run_ui_action(payload))
                return
            if self.path == "/capture_raw":
                scope = "window" if payload.get("scope") == "window" else "monitor"
                fmt = "png" if payload.get("format") == "png" else "jpeg"
                raw, mime, _ = capture_raw_bytes(scope=scope, fmt=fmt)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/screencast":
                dur = int(payload.get("duration_sec") or 20)
                fps = int(payload.get("fps") or 15)
                raw, w, h, actual_dur = record_screencast_mp4(duration_sec=dur, fps=fps)
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-Video-Width", str(w))
                self.send_header("X-Video-Height", str(h))
                self.send_header("X-Video-Duration", str(actual_dur))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/screencast/stop":
                tail = float(payload.get("tail_delay_sec") if payload.get("tail_delay_sec") is not None else 0.8)
                self._reply(200, stop_active_screencast(tail_delay_sec=tail))
                return
            if self.path == "/restart":
                self._reply(200, {"ok": True})
                srv = self.server
                def _reexec() -> None:
                    import subprocess
                    time.sleep(0.2)
                    srv.shutdown()
                    srv.server_close()
                    subprocess.Popen([sys.executable, str(Path(__file__).resolve())], cwd=str(BASE_DIR))
                    os._exit(0)
                threading.Thread(target=_reexec, daemon=True).start()
                return
            self._reply(404, {"error": "Маршрут не найден."})
        except Exception as exc:
            self._reply(400, {"error": str(exc)})


def main() -> None:
    cfg = load_config()
    Handler.token = cfg["token"]
    try:
        server = ThreadingHTTPServer((cfg["host"], cfg["port"]), Handler)
    except OSError as exc:
        write_log(f"Port {cfg['port']} busy or unavailable: {exc}")
        return
    write_log(f"Ready: listening on {cfg['host']}:{cfg['port']} for Station requests.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        (BASE_DIR / "last_error.log").write_text(str(exc), encoding="utf-8")
        sys.exit(1)
