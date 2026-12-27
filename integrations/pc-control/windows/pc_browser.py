import base64
import ctypes
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

BASE_DIR = Path(__file__).resolve().parent
WORK_DIR = BASE_DIR / "browser-work"
PROFILE_DIR = BASE_DIR / "browser-profile"
CONFIG_FILE = WORK_DIR / "cli.config.json"
STATE_FILE = WORK_DIR / "imported-cookies.json"
CLI_LOCK = threading.Lock()


def _hide_jarvis_browser_windows_and_restore_focus(prev_hwnd: int) -> None:
    """Прячет окно фонового профиля Edge с панели задач и возвращает фокус игре/активному окну."""
    target_dir = str(PROFILE_DIR).lower()
    pids: set[int] = set()
    try:
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                (
                    "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
                    "Where-Object { $_.CommandLine -like '*YaJarvis-PC*browser-profile*' } | "
                    "ForEach-Object { $_.ProcessId }"
                ),
            ],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for ln in out.splitlines():
            ln = ln.strip()
            if ln.isdigit():
                pids.add(int(ln))
    except Exception:
        pass

    if pids:
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                pid = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if int(pid.value) in pids:
                    user32.ShowWindow(hwnd, SW_HIDE)
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)

    if prev_hwnd and user32.IsWindow(prev_hwnd):
        cur = user32.GetForegroundWindow()
        if cur != prev_hwnd:
            cur_tid = kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(cur, None) if cur else 0
            target_tid = user32.GetWindowThreadProcessId(prev_hwnd, None)
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, fg_tid, True)
            if target_tid and target_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, target_tid, True)
            user32.SetForegroundWindow(prev_hwnd)
            if target_tid and target_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, target_tid, False)
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, fg_tid, False)


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    # Игнорируем глобальные переменные Playwright Extension от других инструментов,
    # чтобы фоновый браузер запускался автономно и не ждал расширения в чужом окне.
    for key in list(env.keys()):
        if key.startswith("PLAYWRIGHT_MCP_"):
            env.pop(key, None)
    return env


def _pw_bin() -> str:
    for cand in ("playwright-cli.cmd", "playwright-cli"):
        found = shutil.which(cand)
        if found:
            return found
    fallback = Path(os.environ.get("APPDATA", "")) / "npm" / "playwright-cli.cmd"
    if fallback.exists():
        return str(fallback)
    raise RuntimeError("playwright-cli не найден на ПК.")


def _write_config(offscreen: bool = True) -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    args = ["--window-size=1440,900", "--disable-blink-features=AutomationControlled"]
    if offscreen:
        args.insert(0, "--window-position=-32000,-32000")
    cfg = {
        "browser": {
            "browserName": "chromium",
            "launchOptions": {
                "channel": "msedge",
                "headless": False,
                "args": args,
            },
        }
    }
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _run_cli(args: list[str], timeout: float = 35.0) -> tuple[int, str]:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [_pw_bin(), "-s=jarvis-pc", *args],
        cwd=str(WORK_DIR),
        env=_clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
    )
    out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    lines = [ln for ln in out.splitlines() if not ln.startswith(("╔", "║", "╚"))]
    return res.returncode, "\n".join(lines).strip()


def _ensure_open(visible_login: bool = False) -> None:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    rc, lst = _run_cli(["list"], timeout=10.0)
    running = rc == 0 and "jarvis-pc" in lst and "(no browsers)" not in lst
    if visible_login and running:
        _run_cli(["close"], timeout=10.0)
        running = False
    if running:
        return
    prev_hwnd = int(user32.GetForegroundWindow() or 0) if not visible_login else 0
    _write_config(offscreen=not visible_login)
    rc, out = _run_cli(
        [
            "open",
            "about:blank",
            "--browser=msedge",
            "--headed",
            f"--profile={PROFILE_DIR}",
            f"--config={CONFIG_FILE}",
            "--idle-timeout=1800000",
        ],
        timeout=30.0,
    )
    if not visible_login:
        _hide_jarvis_browser_windows_and_restore_focus(prev_hwnd)
    if rc != 0:
        raise RuntimeError(f"Не удалось открыть фоновый браузер на ПК: {out}")
    if STATE_FILE.exists():
        _run_cli(["state-load", str(STATE_FILE)], timeout=15.0)


def _read_latest_snapshot(cli_output: str, max_chars: int, find_query: str = "") -> str:
    snap_dir = WORK_DIR / ".playwright-cli"
    yml_path: Path | None = None
    norm_out = cli_output.replace("\\", "/")
    for marker in (".yml)", ".yaml)"):
        if marker in norm_out and ".playwright-cli/" in norm_out:
            part = norm_out.split(".playwright-cli/", 1)[1].split(")", 1)[0]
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


def handle_pc_browser(payload: dict[str, Any]) -> dict[str, Any]:
    with CLI_LOCK:
        action = str(payload.get("action") or "open").strip().lower()
        url = str(payload.get("url") or "").strip()
        ref = str(payload.get("ref") or "").strip()
        text = str(payload.get("text") or "")
        find_text = str(payload.get("find_text") or "").strip()
        max_chars = max(1000, min(16000, int(payload.get("max_chars") or 6000)))

        if action == "close":
            _run_cli(["close"], timeout=10.0)
            return {"result": "Фоновая сессия браузера на ПК закрыта."}

        if action == "login_window":
            target = url if url else "https://google.com"
            if not target.startswith(("http://", "https://")):
                target = "https://" + target
            _ensure_open(visible_login=True)
            _run_cli(["goto", target], timeout=25.0)
            return {
                "result": (
                    f"Открыл видимое окно профиля Джарвиса на ПК ({target}). "
                    "Войди в нужный аккаунт и закрой окно - сессия сохранится для фоновой работы."
                )
            }

        _ensure_open(visible_login=False)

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
            if rc == 0 and payload.get("settle_ms", 900):
                wait_s = max(0.0, min(5.0, float(payload.get("settle_ms", 900)) / 1000.0))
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
                raise ValueError("Для action=click укажи ref элемента из снапшота.")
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
                raise ValueError("Для action=fill укажи ref поля ввода.")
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
        header_lines = [ln for ln in raw_head.splitlines() if not ln.startswith("- [Snapshot](") and not ln.startswith("[Snapshot](")]
        parts: list[str] = ["(Фоновый браузер на домашнем ПК)"]
        if header_lines:
            parts.append("\n".join(header_lines).strip())
        if snap_text:
            parts.append("ARIA-снапшот страницы (используй ref вроде e12 для click/fill/hover):\n" + snap_text)

        reply: dict[str, Any] = {"result": "\n\n".join(parts)}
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


def handle_pc_import_cookies(payload: dict[str, Any]) -> dict[str, Any]:
    cookies = payload.get("cookies")
    if not isinstance(cookies, list):
        raise ValueError("Ожидался массив cookies.")
    with CLI_LOCK:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        state = {"cookies": cookies, "origins": payload.get("origins") if isinstance(payload.get("origins"), list) else []}
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        _ensure_open(visible_login=False)
        rc, out = _run_cli(["state-load", str(STATE_FILE)], timeout=20.0)
        if rc != 0:
            raise RuntimeError(f"state-load: {out}")
        return {"ok": True, "imported": len(cookies)}
