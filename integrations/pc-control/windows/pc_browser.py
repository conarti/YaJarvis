import base64
import ctypes
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
SW_HIDE = 0

BASE_DIR = Path(__file__).resolve().parent
WORK_DIR = BASE_DIR / "browser-work"
PROFILE_DIR = BASE_DIR / "browser-profile"
HELIUM_CONFIG_FILE = WORK_DIR / "helium.config.json"
EDGE_CONFIG_FILE = WORK_DIR / "edge.config.json"
STATE_FILE = WORK_DIR / "imported-cookies.json"
CLI_LOCK = threading.Lock()

HELIUM_EXE = Path(r"C:\Program Files\imput\Helium\Application\chrome.exe")
HELIUM_USER_DATA = Path(os.environ.get("LOCALAPPDATA", "")) / "imput" / "Helium" / "User Data"
SESSION_NAME = "jarvis-pc"
_ACTIVE_MODE: str | None = None
_TAB_LINE_RE = re.compile(r"^\s*-\s*(\d+):\s*(?:\(current\)\s*)?\[(.*?)\]\((.*?)\)\s*$")


def _restore_foreground(prev_hwnd: int) -> None:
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


def _hide_fallback_edge_windows() -> None:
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


def _pw_bin() -> str:
    for cand in ("playwright-cli.cmd", "playwright-cli"):
        found = shutil.which(cand)
        if found:
            return found
    fallback = Path(os.environ.get("APPDATA", "")) / "npm" / "playwright-cli.cmd"
    if fallback.exists():
        return str(fallback)
    raise RuntimeError("playwright-cli не найден на ПК.")


def _run_cli(args: list[str], timeout: float = 35.0, keep_extension_env: bool = True) -> tuple[int, str]:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if not keep_extension_env:
        for key in list(env.keys()):
            if key.startswith("PLAYWRIGHT_MCP_"):
                env.pop(key, None)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [_pw_bin(), f"-s={SESSION_NAME}", *args],
        cwd=str(WORK_DIR),
        env=env,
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


def _run_raw_cli(args: list[str], timeout: float = 35.0, keep_extension_env: bool = True) -> tuple[int, str]:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if not keep_extension_env:
        for key in list(env.keys()):
            if key.startswith("PLAYWRIGHT_MCP_"):
                env.pop(key, None)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [_pw_bin(), *args],
        cwd=str(WORK_DIR),
        env=env,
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


def _helium_extension_ready() -> bool:
    token = (os.environ.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN") or "").strip()
    return bool(token) and HELIUM_EXE.exists() and HELIUM_USER_DATA.exists()


def _ensure_open(force_check: bool = False) -> str:
    """Подключается к фоновой вкладке основного браузера Helium (с живой авторизацией хозяина),
    а если он недоступен - поднимает скрытый профиль Edge."""
    global _ACTIVE_MODE
    if _ACTIVE_MODE and not force_check:
        return _ACTIVE_MODE
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    rc, lst = _run_cli(["list"], timeout=10.0)
    if rc == 0 and SESSION_NAME in lst and "(no browsers)" not in lst:
        _ACTIVE_MODE = "Helium (живая сессия хозяина)" if "extension" in lst.lower() or _helium_extension_ready() else "Edge (фоновый профиль)"
        return _ACTIVE_MODE

    prev_hwnd = int(user32.GetForegroundWindow() or 0)

    if _helium_extension_ready():
        cfg = {
            "extension": True,
            "background": True,
            "browser": {
                "browserName": "chromium",
                "userDataDir": str(HELIUM_USER_DATA),
                "launchOptions": {
                    "executablePath": str(HELIUM_EXE),
                },
            },
        }
        HELIUM_CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        arc, _ = _run_raw_cli(
            [
                "attach",
                "--extension=chrome",
                f"--session={SESSION_NAME}",
                "--session-color=cyan",
                f"--config={HELIUM_CONFIG_FILE}",
            ],
            timeout=25.0,
            keep_extension_env=True,
        )
        _restore_foreground(prev_hwnd)
        if arc == 0:
            trc, _ = _run_cli(["tab-list"], timeout=12.0, keep_extension_env=True)
            _restore_foreground(prev_hwnd)
            if trc == 0:
                _ACTIVE_MODE = "Helium (живая сессия хозяина)"
                return _ACTIVE_MODE

    # Фоллбэк: скрытый профиль Edge, если Helium закрыт и не удалось подключиться к расширению
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    edge_cfg = {
        "browser": {
            "browserName": "chromium",
            "launchOptions": {
                "channel": "msedge",
                "headless": False,
                "args": [
                    "--window-position=-32000,-32000",
                    "--window-size=1440,900",
                    "--disable-blink-features=AutomationControlled",
                ],
            },
        }
    }
    EDGE_CONFIG_FILE.write_text(json.dumps(edge_cfg, indent=2), encoding="utf-8")
    orc, out = _run_cli(
        [
            "open",
            "about:blank",
            "--browser=msedge",
            "--headed",
            f"--profile={PROFILE_DIR}",
            f"--config={EDGE_CONFIG_FILE}",
            "--idle-timeout=1800000",
        ],
        timeout=30.0,
        keep_extension_env=False,
    )
    _hide_fallback_edge_windows()
    _restore_foreground(prev_hwnd)
    if orc != 0:
        raise RuntimeError(f"Не удалось открыть браузер на ПК: {out}")
    if STATE_FILE.exists():
        _run_cli(["state-load", str(STATE_FILE)], timeout=15.0, keep_extension_env=False)
    _ACTIVE_MODE = "Edge (фоновый профиль)"
    return _ACTIVE_MODE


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


def _exec_cli(args: list[str], timeout: float = 35.0) -> tuple[int, str]:
    global _ACTIVE_MODE
    rc, out = _run_cli(args, timeout=timeout)
    if rc != 0 and ("is not open" in out or "is not attached" in out or "Daemon process exited" in out):
        _ACTIVE_MODE = None
        _ensure_open(force_check=True)
        rc, out = _run_cli(args, timeout=timeout)
    return rc, out


def _parse_tabs(tab_list_output: str) -> list[tuple[int, str, str]]:
    tabs: list[tuple[int, str, str]] = []
    for ln in tab_list_output.splitlines():
        m = _TAB_LINE_RE.match(ln)
        if m:
            tabs.append((int(m.group(1)), m.group(2), m.group(3)))
    return tabs


def _close_matching_tabs(query: str) -> str:
    rc, listing = _exec_cli(["tab-list"], timeout=10.0)
    if rc != 0:
        raise RuntimeError(listing)
    tabs = _parse_tabs(listing)
    q = query.strip().lower()
    if not q:
        return "Укажи подстроку URL или заголовка в url/find_text для пакетного закрытия вкладок.\n" + listing
    matched = [idx for idx, title, tab_url in tabs if q in tab_url.lower() or q in title.lower()]
    if not matched:
        return f"Вкладок с «{query}» не найдено.\n{listing}"
    if len(matched) >= len(tabs):
        _exec_cli(["tab-new", "about:blank"], timeout=10.0)
    closed = 0
    for idx in sorted(matched, reverse=True):
        crc, _ = _exec_cli(["tab-close", str(idx)], timeout=10.0)
        if crc == 0:
            closed += 1
    _, after = _exec_cli(["tab-list"], timeout=10.0)
    return f"Закрыто вкладок по фильтру «{query}»: {closed}.\n{after}"


def handle_pc_browser(payload: dict[str, Any]) -> dict[str, Any]:
    global _ACTIVE_MODE
    with CLI_LOCK:
        action = str(payload.get("action") or "open").strip().lower()
        url = str(payload.get("url") or "").strip()
        ref = str(payload.get("ref") or "").strip()
        text = str(payload.get("text") or "")
        find_text = str(payload.get("find_text") or "").strip()
        max_chars = max(1000, min(16000, int(payload.get("max_chars") or 6000)))

        if action == "close":
            _ACTIVE_MODE = None
            _run_cli(["detach"], timeout=8.0)
            _run_cli(["close"], timeout=8.0, keep_extension_env=False)
            return {"result": "Фоновая сессия браузера на ПК отключена."}

        if action == "login_window":
            mode = _ensure_open()
            target = url if url else "https://www.pathofexile.com/trade2"
            if not target.startswith(("http://", "https://")):
                target = "https://" + target
            _run_cli(["goto", target], timeout=25.0)
            return {
                "result": (
                    f"Подключён напрямую к основному браузеру ({mode}) и открыл {target} в фоновой группе вкладок Джарвиса. "
                    "Там уже действует твоя живая авторизация!"
                )
            }

        mode_label = _ensure_open()

        if action == "current_url":
            rc, cur = _exec_cli(["--raw", "eval", "location.href"], timeout=8.0)
            cur_url = cur.strip().strip('"') if rc == 0 else ""
            return {"url": cur_url, "result": cur_url or "about:blank"}

        if action == "close_tabs":
            return {"result": _close_matching_tabs(url or find_text or text)}

        if action == "open":
            if not url:
                raise ValueError("Для action=open укажи url.")
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            cmd = ["tab-new", url] if payload.get("new_tab") else ["goto", url]
            rc, out = _exec_cli(cmd, timeout=30.0)
            if rc == 0 and payload.get("settle_ms", 1000):
                wait_s = max(0.0, min(5.0, float(payload.get("settle_ms", 1000)) / 1000.0))
                if wait_s > 0:
                    time.sleep(wait_s)
                    _, out = _exec_cli(["snapshot"], timeout=15.0)
        elif action == "snapshot":
            if payload.get("tab_index") is not None:
                idx = int(payload["tab_index"])
                if idx >= 0:
                    _exec_cli(["tab-select", str(idx)], timeout=8.0)
            args = ["snapshot"]
            if payload.get("depth"):
                args.append(f"--depth={int(payload['depth'])}")
            if ref:
                args.append(ref)
            rc, out = _exec_cli(args, timeout=15.0)
        elif action == "find":
            q = find_text or text
            if not q:
                raise ValueError("Для action=find укажи find_text или text.")
            args = ["find"]
            if payload.get("regex"):
                args.append("--regex")
            args.append(q)
            rc, out = _exec_cli(args, timeout=15.0)
            if rc != 0:
                raise RuntimeError(out)
            return {"result": out[:max_chars]}
        elif action == "click":
            if not ref:
                raise ValueError("Для action=click укажи ref элемента из снапшота.")
            rc, out = _exec_cli(["click", ref], timeout=15.0)
        elif action == "dblclick":
            if not ref:
                raise ValueError("Для action=dblclick укажи ref элемента.")
            rc, out = _exec_cli(["dblclick", ref], timeout=15.0)
        elif action == "hover":
            if not ref:
                raise ValueError("Для action=hover укажи ref элемента.")
            rc, out = _exec_cli(["hover", ref], timeout=15.0)
        elif action == "fill":
            if not ref:
                raise ValueError("Для action=fill укажи ref поля ввода.")
            args = ["fill", ref, text]
            if payload.get("press_enter") or payload.get("submit"):
                args.append("--submit")
            rc, out = _exec_cli(args, timeout=15.0)
        elif action == "type":
            rc, out = _exec_cli(["type", text], timeout=15.0)
        elif action == "select":
            if not ref:
                raise ValueError("Для action=select укажи ref элемента.")
            rc, out = _exec_cli(["select", ref, text], timeout=15.0)
        elif action == "press":
            key = str(payload.get("key") or "Enter").strip()
            rc, out = _exec_cli(["press", key], timeout=10.0)
        elif action == "scroll":
            dy = int(payload.get("scroll_delta") or 750)
            rc, out = _exec_cli(["mousewheel", "0", str(dy)], timeout=10.0)
            if rc == 0:
                time.sleep(0.25)
                _, out = _exec_cli(["snapshot"], timeout=15.0)
        elif action == "back":
            rc, out = _exec_cli(["go-back"], timeout=15.0)
        elif action == "reload":
            rc, out = _exec_cli(["reload"], timeout=20.0)
        elif action == "tabs":
            rc, out = _exec_cli(["tab-list"], timeout=10.0)
            return {"result": out}
        elif action == "switch_tab":
            idx = str(max(0, int(payload.get("tab_index") or 0)))
            rc, out = _exec_cli(["tab-select", idx], timeout=10.0)
        elif action == "close_tab":
            if (url or find_text) and payload.get("tab_index") in (None, 0, ""):
                return {"result": _close_matching_tabs(url or find_text)}
            args = ["tab-close"]
            if payload.get("tab_index") is not None:
                args.append(str(int(payload["tab_index"])))
            rc, out = _exec_cli(args, timeout=10.0)
            if rc != 0:
                _, listing = _exec_cli(["tab-list"], timeout=10.0)
                return {"result": f"Вкладка не закрыта (индекс уже сместился). Текущие вкладки:\n{listing}"}
        elif action == "eval":
            if not text:
                raise ValueError("Для action=eval передай JS-выражение в поле text.")
            args = ["--raw", "eval", text]
            if ref:
                args.append(ref)
            rc, out = _exec_cli(args, timeout=15.0)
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
        parts: list[str] = [f"({mode_label})"]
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
        mode = _ensure_open()
        rc, out = _run_cli(["state-load", str(STATE_FILE)], timeout=20.0)
        if rc != 0:
            raise RuntimeError(f"state-load ({mode}): {out}")
        return {"ok": True, "imported": len(cookies)}
