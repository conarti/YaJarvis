import base64
import hmac
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
WORK_DIR = DATA_DIR / "work"
PROFILE_DIR = DATA_DIR / "profile"
STATE_FILE = WORK_DIR / "imported-cookies.json"
CLI_LOCK = threading.Lock()


def _pw_bin() -> str:
    found = shutil.which("playwright-cli")
    if not found:
        raise RuntimeError("playwright-cli не найден в контейнере.")
    return found


def _run_cli(args: list[str], timeout: float = 30.0) -> tuple[int, str]:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [_pw_bin(), "-s=jarvis", *args],
        cwd=str(WORK_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    lines = [
        ln for ln in out.splitlines()
        if not ln.startswith(("╔", "║", "╚"))
    ]
    return res.returncode, "\n".join(lines).strip()


def _ensure_open() -> None:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    rc, lst = _run_cli(["list"], timeout=10.0)
    if rc == 0 and "jarvis" in lst and "(no browsers)" not in lst:
        return
    # Запускаем headless Chromium с постоянным профилем и автозасыпанием через 20 минут простоя
    rc, out = _run_cli(
        [
            "open",
            "about:blank",
            "--browser=chromium",
            f"--profile={PROFILE_DIR}",
            "--idle-timeout=1200000",
        ],
        timeout=25.0,
    )
    if rc != 0:
        raise RuntimeError(f"Не удалось запустить браузер playwright-cli: {out}")
    if STATE_FILE.exists():
        _run_cli(["state-load", str(STATE_FILE)], timeout=15.0)


def _read_latest_snapshot(cli_output: str, max_chars: int, find_query: str = "") -> str:
    snap_dir = WORK_DIR / ".playwright-cli"
    yml_path: Path | None = None
    for marker in (".yml)", ".yaml)"):
        if marker in cli_output and ".playwright-cli/" in cli_output:
            part = cli_output.split(".playwright-cli/", 1)[1].split(")", 1)[0]
            cand = snap_dir / part
            if cand.exists():
                yml_path = cand
                break
    if yml_path is None and snap_dir.exists():
        files = sorted(snap_dir.glob("page-*.yml"), key=lambda p: p.stat().st_mtime, reverse=True)
        if files:
            yml_path = files[0]
    if yml_path is None or not yml_path.exists():
        return ""
    content = yml_path.read_text(encoding="utf-8", errors="replace").strip()
    try:
        for old in sorted(snap_dir.glob("page-*.yml"), key=lambda p: p.stat().st_mtime, reverse=True)[6:]:
            old.unlink(missing_ok=True)
    except Exception:
        pass
    if find_query:
        q = find_query.lower()
        lines = content.splitlines()
        blocks: list[str] = []
        for i, ln in enumerate(lines):
            if q in ln.lower():
                lo = max(0, i - 2)
                hi = min(len(lines), i + 7)
                chunk = "\n".join(lines[lo:hi])
                if chunk not in blocks:
                    blocks.append(chunk)
                if sum(len(b) for b in blocks) >= max_chars:
                    break
        if blocks:
            return "\n---\n".join(blocks)[:max_chars]
    if len(content) > max_chars:
        return content[:max_chars] + (
            f"\n... [показано {max_chars} из {len(content)} симв. ARIA-дерева; "
            "используй action=find с find_text или action=scroll]"
        )
    return content


def handle_browser(payload: dict[str, Any]) -> dict[str, Any]:
    with CLI_LOCK:
        action = str(payload.get("action") or "open").strip().lower()
        url = str(payload.get("url") or "").strip()
        ref = str(payload.get("ref") or "").strip()
        text = str(payload.get("text") or "")
        find_text = str(payload.get("find_text") or "").strip()
        max_chars = max(1000, min(16000, int(payload.get("max_chars") or 6000)))

        if action == "close":
            _run_cli(["close"], timeout=10.0)
            return {"result": "Сессия браузера закрыта."}

        _ensure_open()

        if action == "current_url":
            rc, cur = _run_cli(["--raw", "eval", "location.href"], timeout=8.0)
            cur_url = cur.strip().strip('"') if rc == 0 else ""
            return {"url": cur_url, "result": cur_url or "about:blank"}

        if action == "open":
            if not url:
                raise ValueError("Для action=open укажи url.")
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            cmd = ["tab-new", url] if payload.get("new_tab") else ["goto", url]
            rc, out = _run_cli(cmd, timeout=30.0)
            # Даём динамическим SPA (Mobalytics, PoE2 Trade и др.) дорендерить контент
            if rc == 0 and payload.get("settle_ms", 700):
                wait_s = max(0.0, min(5.0, float(payload.get("settle_ms", 700)) / 1000.0))
                if wait_s > 0:
                    time.sleep(wait_s)
                    _, out = _run_cli(["snapshot"], timeout=15.0)
        elif action == "snapshot":
            args = ["snapshot"]
            if payload.get("depth"):
                args.append(f"--depth={int(payload['depth'])}")
            if ref:
                args.append(ref)
            rc, out = _run_cli(args, timeout=15.0)
        elif action == "find":
            q = find_text or text
            if not q:
                raise ValueError("Для action=find укажи find_text или text.")
            args = ["find"]
            if payload.get("regex"):
                args.append("--regex")
            args.append(q)
            rc, out = _run_cli(args, timeout=15.0)
            if rc != 0:
                raise RuntimeError(out)
            return {"result": out[:max_chars]}
        elif action == "click":
            if not ref:
                raise ValueError("Для action=click укажи ref элемента из снапшота (например e15).")
            rc, out = _run_cli(["click", ref], timeout=15.0)
        elif action == "dblclick":
            if not ref:
                raise ValueError("Для action=dblclick укажи ref элемента.")
            rc, out = _run_cli(["dblclick", ref], timeout=15.0)
        elif action == "hover":
            if not ref:
                raise ValueError("Для action=hover укажи ref элемента.")
            rc, out = _run_cli(["hover", ref], timeout=15.0)
        elif action == "fill":
            if not ref:
                raise ValueError("Для action=fill укажи ref поля ввода (например e5).")
            args = ["fill", ref, text]
            if payload.get("press_enter") or payload.get("submit"):
                args.append("--submit")
            rc, out = _run_cli(args, timeout=15.0)
        elif action == "type":
            rc, out = _run_cli(["type", text], timeout=15.0)
        elif action == "select":
            if not ref:
                raise ValueError("Для action=select укажи ref элемента.")
            rc, out = _run_cli(["select", ref, text], timeout=15.0)
        elif action == "press":
            key = str(payload.get("key") or "Enter").strip()
            rc, out = _run_cli(["press", key], timeout=10.0)
        elif action == "scroll":
            dy = int(payload.get("scroll_delta") or 750)
            rc, out = _run_cli(["mousewheel", "0", str(dy)], timeout=10.0)
            if rc == 0:
                time.sleep(0.25)
                _, out = _run_cli(["snapshot"], timeout=15.0)
        elif action == "back":
            rc, out = _run_cli(["go-back"], timeout=15.0)
        elif action == "reload":
            rc, out = _run_cli(["reload"], timeout=20.0)
        elif action == "tabs":
            rc, out = _run_cli(["tab-list"], timeout=10.0)
            return {"result": out}
        elif action == "switch_tab":
            idx = str(max(0, int(payload.get("tab_index") or 0)))
            rc, out = _run_cli(["tab-select", idx], timeout=10.0)
        elif action == "close_tab":
            args = ["tab-close"]
            if payload.get("tab_index") is not None:
                args.append(str(int(payload["tab_index"])))
            rc, out = _run_cli(args, timeout=10.0)
        elif action == "eval":
            if not text:
                raise ValueError("Для action=eval передай JS-выражение в поле text.")
            args = ["--raw", "eval", text]
            if ref:
                args.append(ref)
            rc, out = _run_cli(args, timeout=15.0)
            if rc != 0:
                raise RuntimeError(out)
            return {"result": out[:max_chars]}
        else:
            raise ValueError(f"Неизвестное действие «{action}».")

        if rc != 0:
            raise RuntimeError(f"playwright-cli ({action}): {out}")

        snap_text = _read_latest_snapshot(out, max_chars=max_chars, find_query=find_text)
        raw_head = out.split("### Snapshot", 1)[0] if "### Snapshot" in out else out
        header_lines = [ln for ln in raw_head.splitlines() if not ln.startswith("[Snapshot](")]
        parts: list[str] = []
        if header_lines:
            parts.append("\n".join(header_lines).strip())
        if snap_text:
            parts.append("ARIA-снапшот страницы (используй ref вроде e12 для click/fill/hover):\n" + snap_text)

        reply: dict[str, Any] = {"result": "\n\n".join(parts) or "Выполнено."}
        if bool(payload.get("screenshot")):
            shot_file = WORK_DIR / "shot.jpg"
            shot_file.unlink(missing_ok=True)
            s_args = ["screenshot", f"--filename={shot_file}"]
            if ref:
                s_args.insert(1, ref)
            src, _ = _run_cli(s_args, timeout=15.0)
            if src == 0 and shot_file.exists():
                reply["image"] = {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(shot_file.read_bytes()).decode("ascii"),
                }
        return reply


def handle_import_cookies(payload: dict[str, Any]) -> dict[str, Any]:
    cookies = payload.get("cookies")
    if not isinstance(cookies, list):
        raise ValueError("Ожидался массив cookies.")
    with CLI_LOCK:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        state = {"cookies": cookies, "origins": payload.get("origins") if isinstance(payload.get("origins"), list) else []}
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        _ensure_open()
        rc, out = _run_cli(["state-load", str(STATE_FILE)], timeout=20.0)
        if rc != 0:
            raise RuntimeError(f"state-load: {out}")
        # Принудительно сохраняем куки в persistent-профиль, чтобы они пережили засыпание браузера
        return {"ok": True, "imported": len(cookies), "result": f"В серверный браузер загружено {len(cookies)} куки."}


class Handler(BaseHTTPRequestHandler):
    token: str = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {self.command} {self.path}", flush=True)

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        return hmac.compare_digest(auth.encode("utf-8"), f"Bearer {self.token}".encode("utf-8"))

    def _reply(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 8 * 1024 * 1024:
            raise ValueError("Слишком большой запрос (>8 МБ).")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Ожидался JSON-объект.")
        return data

    def do_GET(self) -> None:
        if not self._authorized():
            self._reply(403, {"error": "Неверный токен."})
            return
        if self.path == "/health":
            with CLI_LOCK:
                rc, lst = _run_cli(["list"], timeout=8.0)
            active = rc == 0 and "jarvis" in lst and "(no browsers)" not in lst
            self._reply(200, {"ok": True, "browser_running": active})
            return
        self._reply(404, {"error": "Маршрут не найден."})

    def do_POST(self) -> None:
        if not self._authorized():
            self._reply(403, {"error": "Неверный токен."})
            return
        try:
            payload = self._read_json()
            if self.path == "/browser":
                self._reply(200, handle_browser(payload))
                return
            if self.path == "/cookies":
                self._reply(200, handle_import_cookies(payload))
                return
            self._reply(404, {"error": "Маршрут не найден."})
        except Exception as exc:
            self._reply(400, {"error": str(exc)})


def main() -> None:
    token = (os.environ.get("BROWSER_TOKEN") or "").strip()
    if len(token) < 24:
        raise RuntimeError("Задайте переменную окружения BROWSER_TOKEN (не менее 24 символов).")
    Handler.token = token
    host = os.environ.get("BROWSER_HOST", "0.0.0.0")
    port = int(os.environ.get("BROWSER_PORT", "8790"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"YaJarvis Browser Server listening on {host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
