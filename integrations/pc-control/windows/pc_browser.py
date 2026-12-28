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

BASE_DIR = Path(__file__).resolve().parent
WORK_DIR = BASE_DIR / "browser-work"
HELIUM_CONFIG_FILE = WORK_DIR / "helium.config.json"
CLI_LOCK = threading.Lock()

HELIUM_EXE = Path(r"C:\Program Files\imput\Helium\Application\chrome.exe")
HELIUM_USER_DATA = Path(os.environ.get("LOCALAPPDATA", "")) / "imput" / "Helium" / "User Data"
SESSION_NAME = "jarvis-pc"
_ATTACHED = False
_TAB_LINE_RE = re.compile(r"^\s*-\s*(\d+):\s*(?:\(current\)\s*)?\[(.*?)\]\((.*?)\)\s*$")


def _restore_foreground(prev_hwnd: int) -> None:
    """Возвращает фокус активному окну игры, если расширение браузера перехватило его при подключении."""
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


def _pw_cmd() -> list[str]:
    """Запускает node.exe напрямую с playwright-cli.js в обход cmd.exe,
    чтобы символы &, |, <, > в JS-выражениях не интерпретировались командной оболочкой Windows."""
    node = shutil.which("node.exe") or shutil.which("node")
    if not node:
        cand_node = Path(r"C:\Program Files\nodejs\node.exe")
        if cand_node.is_file():
            node = str(cand_node)
    appdata_npm = Path(os.environ.get("APPDATA", "")) / "npm"
    cli_js_candidates = [
        appdata_npm / "node_modules" / "@playwright" / "cli" / "playwright-cli.js",
    ]
    cmd_wrapper = shutil.which("playwright-cli.cmd") or shutil.which("playwright-cli")
    if cmd_wrapper:
        cli_js_candidates.append(
            Path(cmd_wrapper).resolve().parent / "node_modules" / "@playwright" / "cli" / "playwright-cli.js"
        )
    for cli_js in cli_js_candidates:
        if node and cli_js.is_file():
            return [node, str(cli_js)]
    raise RuntimeError("Не найден node.exe или @playwright/cli на ПК.")


def _run_cli(args: list[str], timeout: float = 12.0, with_session: bool = True) -> tuple[int, str]:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [*_pw_cmd()]
    if with_session:
        cmd.append(f"-s={SESSION_NAME}")
    cmd.extend(args)
    res = subprocess.run(
        cmd,
        cwd=str(WORK_DIR),
        env=dict(os.environ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    lines = [ln for ln in out.splitlines() if not ln.startswith(("╔", "║", "╚"))]
    return res.returncode, "\n".join(lines).strip()


def _helium_running() -> bool:
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=3.0,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "chrome.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def _ensure_open(force_check: bool = False) -> str:
    global _ATTACHED
    if _ATTACHED and not force_check:
        return "Helium (живая сессия на ПК)"
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    rc, lst = _run_cli(["list"], timeout=6.0)
    if rc == 0 and SESSION_NAME in lst and "(no browsers)" not in lst:
        _ATTACHED = True
        return "Helium (живая сессия на ПК)"

    token = (os.environ.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN") or "").strip()
    if not token or not HELIUM_EXE.is_file():
        raise RuntimeError("Браузер Helium или токен расширения не настроены на ПК.")

    prev_hwnd = int(user32.GetForegroundWindow() or 0)
    if not _helium_running():
        subprocess.Popen(
            [str(HELIUM_EXE), "--no-startup-window"],
            cwd=str(HELIUM_EXE.parent),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        time.sleep(1.5)
        _restore_foreground(prev_hwnd)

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
    arc, out = _run_cli(
        [
            "attach",
            "--extension=chrome",
            f"--session={SESSION_NAME}",
            "--session-color=cyan",
            f"--config={HELIUM_CONFIG_FILE}",
        ],
        timeout=10.0,
        with_session=False,
    )
    _restore_foreground(prev_hwnd)
    if arc == 0:
        trc, _ = _run_cli(["tab-list"], timeout=6.0)
        _restore_foreground(prev_hwnd)
        if trc == 0:
            _ATTACHED = True
            return "Helium (живая сессия на ПК)"
    raise RuntimeError(f"Не удалось подключиться к браузеру Helium на ПК (проверь, открыт ли Helium): {out}")


def _exec_cli(args: list[str], timeout: float = 12.0) -> tuple[int, str]:
    global _ATTACHED
    rc, out = _run_cli(args, timeout=timeout)
    if rc != 0 and ("is not open" in out or "is not attached" in out or "Daemon process exited" in out):
        _ATTACHED = False
        _ensure_open(force_check=True)
        rc, out = _run_cli(args, timeout=timeout)
    return rc, out


def _read_latest_snapshot(cli_output: str, max_chars: int, find_query: str = "") -> str:
    snap_dir = WORK_DIR / ".playwright-cli"
    yml_path: Path | None = None
    norm_out = cli_output.replace("\\", "/")
    for marker in (".yml)", ".yaml)"):
        if marker in norm_out and ".playwright-cli/" in norm_out:
            part = norm_out.split(".playwright-cli/", 1)[1].split(")", 1)[0]
            cand = snap_dir / part
            if cand.is_file():
                yml_path = cand
                break
    if yml_path is None and snap_dir.is_dir():
        files = sorted(snap_dir.glob("page-*.yml"), key=lambda p: p.stat().st_mtime, reverse=True)
        if files:
            yml_path = files[0]
    if yml_path is None or not yml_path.is_file():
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
            "используй action=text, action=find с find_text или action=scroll]"
        )
    return content


def _parse_tabs(tab_list_output: str) -> list[tuple[int, str, str]]:
    tabs: list[tuple[int, str, str]] = []
    for ln in tab_list_output.splitlines():
        m = _TAB_LINE_RE.match(ln)
        if m:
            tabs.append((int(m.group(1)), m.group(2), m.group(3)))
    return tabs


def _close_matching_tabs(query: str) -> str:
    rc, listing = _exec_cli(["tab-list"], timeout=6.0)
    if rc != 0:
        raise RuntimeError(listing)
    tabs = _parse_tabs(listing)
    q = query.strip().lower()
    if not q:
        return "Укажи подстроку URL или заголовка в url/find_text для закрытия вкладок.\n" + listing
    matched = [idx for idx, title, tab_url in tabs if q in tab_url.lower() or q in title.lower()]
    if not matched:
        return f"Вкладок с «{query}» не найдено.\n{listing}"
    if len(matched) >= len(tabs):
        _exec_cli(["tab-new", "about:blank"], timeout=6.0)
    closed = 0
    for idx in sorted(matched, reverse=True):
        crc, _ = _exec_cli(["tab-close", str(idx)], timeout=6.0)
        if crc == 0:
            closed += 1
    _, after = _exec_cli(["tab-list"], timeout=6.0)
    return f"Закрыто вкладок по фильтру «{query}»: {closed}.\n{after}"


def _maybe_select_tab(payload: dict[str, Any]) -> None:
    raw_idx = payload.get("tab_index")
    if raw_idx is None or raw_idx == "":
        return
    idx = int(raw_idx)
    if idx >= 0:
        _exec_cli(["tab-select", str(idx)], timeout=6.0)


def _extract_page_text(max_chars: int, find_query: str = "") -> str:
    js = "() => ({ title: document.title || '', url: location.href || '', text: document.body ? document.body.innerText : '' })"
    rc, raw = _exec_cli(["--raw", "eval", js], timeout=10.0)
    if rc != 0:
        raise RuntimeError(raw)
    try:
        parsed = json.loads(raw)
    except Exception:
        return raw[:max_chars]
    title = str(parsed.get("title") or "")
    cur_url = str(parsed.get("url") or "")
    body = str(parsed.get("text") or "").strip()
    head = f"Страница: {title}\nURL: {cur_url}\n\n"
    if find_query:
        q = find_query.lower()
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        chunks: list[str] = []
        for i, ln in enumerate(lines):
            if q in ln.lower():
                lo = max(0, i - 3)
                hi = min(len(lines), i + 10)
                block = "\n".join(lines[lo:hi])
                if block not in chunks:
                    chunks.append(block)
                if sum(len(c) for c in chunks) >= max_chars:
                    break
        if chunks:
            return (head + "\n---\n".join(chunks))[:max_chars]
    if len(head) + len(body) > max_chars:
        avail = max(500, max_chars - len(head) - 80)
        return f"{head}{body[:avail]}\n... [показано {avail} из {len(body)} симв. текста страницы]"
    return head + body


def handle_pc_browser(payload: dict[str, Any]) -> dict[str, Any]:
    global _ATTACHED
    with CLI_LOCK:
        action = str(payload.get("action") or "open").strip().lower()
        url = str(payload.get("url") or "").strip()
        ref = str(payload.get("ref") or "").strip()
        text = str(payload.get("text") or "")
        find_text = str(payload.get("find_text") or "").strip()
        max_chars = max(1000, min(16000, int(payload.get("max_chars") or 6000)))

        if action == "close":
            _ATTACHED = False
            _run_cli(["detach"], timeout=5.0)
            return {"result": "Сессия браузера на ПК отключена."}

        mode_label = _ensure_open()

        if action == "current_url":
            rc, cur = _exec_cli(["--raw", "eval", "location.href"], timeout=6.0)
            cur_url = cur.strip().strip('"') if rc == 0 else ""
            return {"url": cur_url, "result": cur_url or "about:blank"}

        if action == "close_tabs":
            return {"result": _close_matching_tabs(url or find_text or text)}

        if action == "tabs":
            rc, out = _exec_cli(["tab-list"], timeout=6.0)
            if rc != 0:
                raise RuntimeError(out)
            return {"result": out}

        if action == "switch_tab":
            idx = max(0, int(payload.get("tab_index") or 0))
            rc, out = _exec_cli(["tab-select", str(idx)], timeout=6.0)
        elif action == "close_tab":
            raw_idx = payload.get("tab_index")
            if (url or find_text) and (raw_idx is None or int(raw_idx) < 0):
                return {"result": _close_matching_tabs(url or find_text)}
            args = ["tab-close"]
            if raw_idx is not None and int(raw_idx) >= 0:
                args.append(str(int(raw_idx)))
            rc, out = _exec_cli(args, timeout=6.0)
            if rc != 0:
                _, listing = _exec_cli(["tab-list"], timeout=6.0)
                return {"result": f"Вкладка не закрыта (индекс сместился). Текущие вкладки:\n{listing}"}
        elif action == "text":
            return {"result": _extract_page_text(max_chars=max_chars, find_query=find_text or text)}
        elif action == "open":
            if not url:
                raise ValueError("Для action=open укажи url.")
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            cmd = ["tab-new", url] if payload.get("new_tab") else ["goto", url]
            rc, out = _exec_cli(cmd, timeout=12.0)
            if rc == 0 and payload.get("settle_ms", 600):
                wait_s = max(0.0, min(2.0, float(payload.get("settle_ms", 600)) / 1000.0))
                if wait_s > 0:
                    time.sleep(wait_s)
                    _, out = _exec_cli(["snapshot"], timeout=8.0)
        elif action == "snapshot":
            args = ["snapshot"]
            if payload.get("depth"):
                args.append(f"--depth={int(payload['depth'])}")
            if ref:
                args.append(ref)
            rc, out = _exec_cli(args, timeout=10.0)
        elif action == "find":
            q = find_text or text
            if not q:
                raise ValueError("Для action=find укажи find_text или text.")
            args = ["find"]
            if payload.get("regex"):
                args.append("--regex")
            args.append(q)
            rc, out = _exec_cli(args, timeout=10.0)
            if rc != 0:
                raise RuntimeError(out)
            return {"result": out[:max_chars]}
        elif action == "click":
            if not ref:
                raise ValueError("Для action=click укажи ref элемента из снапшота.")
            rc, out = _exec_cli(["click", ref], timeout=10.0)
        elif action == "dblclick":
            if not ref:
                raise ValueError("Для action=dblclick укажи ref элемента.")
            rc, out = _exec_cli(["dblclick", ref], timeout=10.0)
        elif action == "hover":
            if not ref:
                raise ValueError("Для action=hover укажи ref элемента.")
            rc, out = _exec_cli(["hover", ref], timeout=10.0)
        elif action == "fill":
            if not ref:
                raise ValueError("Для action=fill укажи ref поля ввода.")
            args = ["fill", ref, text]
            if payload.get("press_enter") or payload.get("submit"):
                args.append("--submit")
            rc, out = _exec_cli(args, timeout=10.0)
        elif action == "type":
            rc, out = _exec_cli(["type", text], timeout=10.0)
        elif action == "select":
            if not ref:
                raise ValueError("Для action=select укажи ref элемента.")
            rc, out = _exec_cli(["select", ref, text], timeout=10.0)
        elif action == "press":
            key = str(payload.get("key") or "Enter").strip()
            rc, out = _exec_cli(["press", key], timeout=8.0)
        elif action == "scroll":
            dy = int(payload.get("scroll_delta") or 750)
            rc, out = _exec_cli(["mousewheel", "0", str(dy)], timeout=8.0)
            if rc == 0:
                time.sleep(0.2)
                _, out = _exec_cli(["snapshot"], timeout=8.0)
        elif action == "back":
            rc, out = _exec_cli(["go-back"], timeout=10.0)
        elif action == "reload":
            rc, out = _exec_cli(["reload"], timeout=12.0)
        elif action == "eval":
            if not text:
                raise ValueError("Для action=eval передай JS-выражение в поле text.")
            args = ["--raw", "eval", text]
            if ref:
                args.append(ref)
            rc, out = _exec_cli(args, timeout=10.0)
            if rc != 0:
                raise RuntimeError(out)
            return {"result": out[:max_chars]}
        else:
            raise ValueError(f"Неизвестное действие «{action}».")

        if rc != 0:
            raise RuntimeError(f"Ошибка команды браузера ({action}): {out}")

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
            src, _ = _run_cli(s_args, timeout=10.0)
            if src == 0 and shot_file.is_file():
                reply["image"] = {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(shot_file.read_bytes()).decode("ascii"),
                }
        return reply
