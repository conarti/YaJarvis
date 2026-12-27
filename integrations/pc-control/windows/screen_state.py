import base64
import ctypes
import ctypes.wintypes as wintypes
import io
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import mss
from PIL import Image, ImageDraw
import uiautomation as auto

auto.SetGlobalSearchTimeout(1.0)
RECORD_LOCK = threading.Lock()
CAST_PROC_LOCK = threading.Lock()
ACTIVE_CAST_PROC: subprocess.Popen[bytes] | None = None
ACTIVE_CAST_DONE = threading.Event()
ACTIVE_CAST_DONE.set()

INTERACTIVE_CONTROLS = {
    "ButtonControl",
    "EditControl",
    "ComboBoxControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "TabItemControl",
    "MenuItemControl",
    "HyperlinkControl",
    "ListItemControl",
    "SliderControl",
    "SplitButtonControl",
}

TITLEBAR_BUTTON_NAMES = {
    "свернуть",
    "развернуть",
    "восстановить",
    "закрыть",
    "minimize",
    "maximize",
    "restore",
    "close",
}
TITLEBAR_AUTO_IDS = {
    "minimize",
    "maximize",
    "close",
    "minimizebutton",
    "maximizebutton",
    "closebutton",
    "systemmenubar",
}


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class ScreenMemory:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.box: dict[str, int] = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        self.elements: dict[int, dict[str, Any]] = {}
        self.updated_at: float = 0.0

    def update(self, box: dict[str, int], elements: dict[int, dict[str, Any]]) -> None:
        with self.lock:
            self.box = dict(box)
            self.elements = dict(elements)
            self.updated_at = time.monotonic()

    def resolve_point(self, element_id: int | None, nx: float | None, ny: float | None) -> tuple[int, int, str]:
        with self.lock:
            if element_id is not None and int(element_id) > 0:
                item = self.elements.get(int(element_id))
                if not item:
                    raise ValueError(f"Элемент [{element_id}] не найден. Сначала обнови снимок экрана.")
                return item["px"], item["py"], item["label"]
            if nx is None or ny is None:
                raise ValueError("Укажи element_id (>0) или координаты x и y (0..1000).")
            b = self.box
            clamped_x = max(0.0, min(1000.0, float(nx)))
            clamped_y = max(0.0, min(1000.0, float(ny)))
            px = int(round(b["left"] + (clamped_x / 1000.0) * max(1, b["width"] - 1)))
            py = int(round(b["top"] + (clamped_y / 1000.0) * max(1, b["height"] - 1)))
            return px, py, f"({int(clamped_x)}, {int(clamped_y)})"


STATE = ScreenMemory()


def list_top_windows(limit: int = 18) -> list[dict[str, Any]]:
    root = auto.GetRootControl()
    items: list[dict[str, Any]] = []
    for ctrl in root.GetChildren():
        try:
            if ctrl.ControlTypeName not in ("WindowControl", "PaneControl"):
                continue
            if ctrl.IsOffscreen:
                continue
            title = (ctrl.Name or "").strip()
            if not title or title in ("Program Manager",):
                continue
            rect = ctrl.BoundingRectangle
            if rect.width() < 80 or rect.height() < 50:
                continue
            items.append({
                "title": title[:120],
                "class_name": (ctrl.ClassName or "")[:60],
                "handle": int(ctrl.NativeWindowHandle or 0),
                "rect": (rect.left, rect.top, rect.right, rect.bottom),
            })
            if len(items) >= limit:
                break
        except Exception:
            continue
    return items


def active_window_summary() -> tuple[str, tuple[int, int]]:
    with auto.UIAutomationInitializerInThread():
        fg = auto.GetForegroundControl()
        top = fg
        while top:
            parent = top.GetParentControl()
            if not parent or parent.ControlTypeName == "PaneControl" and (parent.ClassName or "") == "#32769":
                break
            if parent.NativeWindowHandle == auto.GetRootControl().NativeWindowHandle:
                break
            top = parent
        title = ((top.Name if top else "") or (fg.Name if fg else "") or "Рабочий стол").strip()
        w, h = auto.GetScreenSize()
        return title[:120], (w, h)


def _norm(val: int, origin: int, span: int) -> int:
    if span <= 1:
        return 0
    return max(0, min(1000, int(round(((val - origin) / float(span)) * 1000.0))))


def _collect_interactive(top_ctrl: auto.Control, box: dict[str, int], max_items: int = 45) -> tuple[dict[int, dict[str, Any]], list[str]]:
    elements: dict[int, dict[str, Any]] = {}
    lines: list[str] = []
    if not top_ctrl:
        return elements, lines

    deadline = time.monotonic() + 0.35
    queue: list[tuple[auto.Control, int]] = [(top_ctrl, 0)]
    visited = 0

    while queue and len(elements) < max_items and visited < 320 and time.monotonic() < deadline:
        ctrl, depth = queue.pop(0)
        visited += 1
        try:
            ctype = ctrl.ControlTypeName
            if ctype == "TitleBarControl":
                continue
            if depth > 0 and ctype in INTERACTIVE_CONTROLS and not ctrl.IsOffscreen:
                auto_id = (ctrl.AutomationId or "").strip().lower()
                if auto_id in TITLEBAR_AUTO_IDS:
                    continue
                rect = ctrl.BoundingRectangle
                w, h = rect.width(), rect.height()
                if w >= 8 and h >= 8:
                    cx = rect.left + w // 2
                    cy = rect.top + h // 2
                    if (
                        box["left"] <= cx <= box["left"] + box["width"]
                        and box["top"] <= cy <= box["top"] + box["height"]
                    ):
                        name = (ctrl.Name or "").strip().replace("\n", " ").replace("\r", " ")
                        if ctype == "ButtonControl" and name.lower() in TITLEBAR_BUTTON_NAMES and cy - box["top"] <= 64:
                            continue
                        short_type = ctype.replace("Control", "")
                        nx = _norm(cx, box["left"], box["width"])
                        ny = _norm(cy, box["top"], box["height"])
                        idx = len(elements) + 1
                        label = f"{short_type} «{name[:60]}»" if name else short_type
                        elements[idx] = {
                            "px": cx,
                            "py": cy,
                            "nx": nx,
                            "ny": ny,
                            "name": name[:80],
                            "type": short_type,
                            "label": label,
                        }
                        if name or short_type in ("Edit", "CheckBox", "Slider"):
                            lines.append(f"[{idx}] {label} (x={nx}, y={ny})")
            if depth < 6:
                for child in ctrl.GetChildren():
                    queue.append((child, depth + 1))
        except Exception:
            continue

    return elements, lines


def _capture_background_window_image(hwnd: int) -> tuple[Image.Image | None, dict[str, int] | None]:
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    if not hwnd or user32.IsIconic(hwnd):
        return None, None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None, None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w < 80 or h < 60:
        return None, None

    hwnd_dc = user32.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None, None
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    try:
        old = gdi32.SelectObject(mem_dc, bmp)
        ok = user32.PrintWindow(hwnd, mem_dc, 2)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 0)
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        gdi32.SelectObject(mem_dc, old)
        if not ok or lines <= 0:
            return None, None
        img = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
        return img, {"left": rect.left, "top": rect.top, "width": w, "height": h}
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)


def _find_window_by_title(query: str) -> auto.Control | None:
    q = query.strip().lower()
    if not q:
        return None
    for ctrl in auto.GetRootControl().GetChildren():
        try:
            if ctrl.ControlTypeName not in ("WindowControl", "PaneControl") or ctrl.IsOffscreen:
                continue
            title = (ctrl.Name or "").strip()
            cls = (ctrl.ClassName or "").strip()
            if title and (q in title.lower() or q in cls.lower()):
                return ctrl
        except Exception:
            continue
    return None


def capture_state(scope: str = "monitor", prefix_note: str = "", window_title: str = "") -> dict[str, Any]:
    with auto.UIAutomationInitializerInThread():
        fg = auto.GetForegroundControl()
        top = fg
        root_handle = auto.GetRootControl().NativeWindowHandle
        while top:
            parent = top.GetParentControl()
            if not parent or parent.NativeWindowHandle == root_handle:
                break
            top = parent

        active_title = ((top.Name if top else "") or "Рабочий стол").strip()[:120]
        windows = list_top_windows(limit=12)
        bg_note = ""
        img: Image.Image | None = None
        chosen: dict[str, int] = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        inspect_ctrl = top

        if window_title.strip():
            target_ctrl = _find_window_by_title(window_title)
            if target_ctrl is None:
                win_names = ", ".join(f"«{w['title']}»" for w in windows[:8]) or "нет открытых окон"
                return {"result": f"Окно «{window_title}» не найдено. Открытые окна: {win_names}."}
            hwnd = int(target_ctrl.NativeWindowHandle or 0)
            if hwnd and ctypes.windll.user32.IsIconic(hwnd):
                return {
                    "result": f"Окно «{target_ctrl.Name}» сейчас свёрнуто в панель задач - для веб-сайтов используй серверный инструмент web_browser или разверни окно."
                }
            bg_img, bg_box = _capture_background_window_image(hwnd)
            if bg_img is not None and bg_box is not None:
                img = bg_img
                chosen = bg_box
                inspect_ctrl = target_ctrl
                bg_note = f"Снято фоновое окно «{(target_ctrl.Name or window_title).strip()[:100]}» без переключения из активного окна «{active_title}»."

        if img is None:
            with mss.mss() as sct:
                monitors = sct.monitors[1:] or sct.monitors
                chosen = dict(monitors[0])
                mx, my = auto.GetCursorPos()
                if scope == "cursor":
                    for m in monitors:
                        if m["left"] <= mx < m["left"] + m["width"] and m["top"] <= my < m["top"] + m["height"]:
                            chosen = dict(m)
                            break
                    crop_size = 960
                    half = crop_size // 2
                    left = max(chosen["left"], min(mx - half, chosen["left"] + chosen["width"] - crop_size))
                    top_y = max(chosen["top"], min(my - half, chosen["top"] + chosen["height"] - crop_size))
                    right = min(chosen["left"] + chosen["width"], left + crop_size)
                    bottom = min(chosen["top"] + chosen["height"], top_y + crop_size)
                    chosen = {
                        "left": left,
                        "top": top_y,
                        "width": max(80, right - left),
                        "height": max(80, bottom - top_y),
                    }
                elif top:
                    try:
                        r = top.BoundingRectangle
                        if r.width() > 60 and r.height() > 60:
                            cx, cy = r.left + r.width() // 2, r.top + r.height() // 2
                            for m in monitors:
                                if m["left"] <= cx < m["left"] + m["width"] and m["top"] <= cy < m["top"] + m["height"]:
                                    chosen = dict(m)
                                    break
                            if scope == "window":
                                left = max(chosen["left"], r.left)
                                top_y = max(chosen["top"], r.top)
                                right = min(chosen["left"] + chosen["width"], r.right)
                                bottom = min(chosen["top"] + chosen["height"], r.bottom)
                                if right - left > 80 and bottom - top_y > 80:
                                    chosen = {
                                        "left": left,
                                        "top": top_y,
                                        "width": right - left,
                                        "height": bottom - top_y,
                                    }
                    except Exception:
                        pass

                raw = sct.grab(chosen)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

            try:
                mx, my = auto.GetCursorPos()
                if chosen["left"] <= mx <= chosen["left"] + chosen["width"] and chosen["top"] <= my <= chosen["top"] + chosen["height"]:
                    rx = mx - chosen["left"]
                    ry = my - chosen["top"]
                    draw = ImageDraw.Draw(img)
                    draw.ellipse((rx - 9, ry - 9, rx + 9, ry + 9), outline=(255, 64, 64), width=3)
                    draw.ellipse((rx - 2, ry - 2, rx + 2, ry + 2), fill=(255, 255, 255))
            except Exception:
                pass

        max_w = 1920
        if scope != "cursor" and img.width > max_w:
            new_h = max(1, int(round(img.height * (max_w / float(img.width)))))
            img = img.resize((max_w, new_h), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=86 if scope == "cursor" else 84, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        elements, elem_lines = _collect_interactive(inspect_ctrl, chosen)
        STATE.update(chosen, elements)

        win_names = ", ".join(f"«{w['title']}»" for w in windows[:8]) or "нет открытых окон"
        parts: list[str] = []
        if prefix_note:
            parts.append(prefix_note)
        if bg_note:
            parts.append(bg_note)
        parts.append(
            f"Область снимка ({scope}): {chosen['width']}x{chosen['height']}. Активное окно: «{active_title}»."
        )
        parts.append(f"Открытые окна: {win_names}.")
        if elem_lines:
            parts.append("Элементы активного окна (координаты 0..1000 по снимку): " + "; ".join(elem_lines[:35]))
        else:
            parts.append("Элементы UI Automation недоступны (игра или кастомный холст) - для кликов используй координаты x, y (0..1000) по снимку.")

        return {
            "result": " ".join(parts),
            "image": {
                "mime_type": "image/jpeg",
                "data": b64,
            },
        }


def _select_capture_region(scope: str) -> tuple[dict[str, int], str]:
    with auto.UIAutomationInitializerInThread():
        fg = auto.GetForegroundControl()
        top = fg
        root_handle = auto.GetRootControl().NativeWindowHandle
        while top:
            parent = top.GetParentControl()
            if not parent or parent.NativeWindowHandle == root_handle:
                break
            top = parent
        active_title = ((top.Name if top else "") or "Рабочий стол").strip()[:120]
        with mss.mss() as sct:
            monitors = sct.monitors[1:] or sct.monitors
            chosen = dict(monitors[0])
            if top:
                try:
                    r = top.BoundingRectangle
                    if r.width() > 60 and r.height() > 60:
                        cx, cy = r.left + r.width() // 2, r.top + r.height() // 2
                        for m in monitors:
                            if m["left"] <= cx < m["left"] + m["width"] and m["top"] <= cy < m["top"] + m["height"]:
                                chosen = dict(m)
                                break
                        if scope == "window":
                            left = max(chosen["left"], r.left)
                            top_y = max(chosen["top"], r.top)
                            right = min(chosen["left"] + chosen["width"], r.right)
                            bottom = min(chosen["top"] + chosen["height"], r.bottom)
                            if right - left > 80 and bottom - top_y > 80:
                                chosen = {
                                    "left": left,
                                    "top": top_y,
                                    "width": right - left,
                                    "height": bottom - top_y,
                                }
                except Exception:
                    pass
    return chosen, active_title


def capture_raw_bytes(scope: str = "monitor", fmt: str = "jpeg") -> tuple[bytes, str, str]:
    chosen, active_title = _select_capture_region(scope)
    with mss.mss() as sct:
        raw = sct.grab(chosen)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    buf = io.BytesIO()
    if fmt == "png":
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), "image/png", active_title
    img.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue(), "image/jpeg", active_title


def _find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"))
    if candidate.exists():
        return str(candidate)
    raise RuntimeError("Не найден ffmpeg.exe на Windows.")


def is_screencast_active() -> bool:
    with CAST_PROC_LOCK:
        return ACTIVE_CAST_PROC is not None and ACTIVE_CAST_PROC.poll() is None


def stop_active_screencast(tail_delay_sec: float = 0.8) -> dict[str, Any]:
    with CAST_PROC_LOCK:
        proc = ACTIVE_CAST_PROC
    if proc is None or proc.poll() is not None:
        return {
            "stopped": False,
            "result": "Активной записи скринкаста сейчас нет (возможно, она уже завершилась по таймеру и отправляется).",
        }
    if tail_delay_sec > 0:
        time.sleep(min(2.5, float(tail_delay_sec)))
    with CAST_PROC_LOCK:
        proc = ACTIVE_CAST_PROC
        if proc is not None and proc.poll() is None and proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
                proc.stdin.close()
            except (OSError, ValueError):
                pass
    ACTIVE_CAST_DONE.wait(timeout=12.0)
    return {
        "stopped": True,
        "result": "Запись скринкаста остановлена, готовое видео отправляется.",
    }


def record_screencast_mp4(duration_sec: int = 20, fps: int = 15) -> tuple[bytes, int, int, int]:
    global ACTIVE_CAST_PROC
    if not RECORD_LOCK.acquire(blocking=False):
        raise RuntimeError("Запись скринкаста уже идёт, дождитесь завершения текущей записи.")
    ACTIVE_CAST_DONE.clear()
    try:
        duration = max(2, min(3600, int(duration_sec)))
        rate = max(5, min(30, int(fps)))
        chosen, _ = _select_capture_region("monitor")
        w = chosen["width"] - (chosen["width"] % 2)
        h = chosen["height"] - (chosen["height"] % 2)
        ffmpeg_bin = _find_ffmpeg()

        with tempfile.TemporaryDirectory(prefix="yajarvis_cast_") as tmp:
            out_path = Path(tmp) / "screencast.mp4"
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "gdigrab",
                "-draw_mouse",
                "1",
                "-framerate",
                str(rate),
                "-offset_x",
                str(chosen["left"]),
                "-offset_y",
                str(chosen["top"]),
                "-video_size",
                f"{w}x{h}",
                "-t",
                str(duration),
                "-i",
                "desktop",
                "-vf",
                "scale='min(1920,iw)':-2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "25",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            started_at = time.monotonic()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
            with CAST_PROC_LOCK:
                ACTIVE_CAST_PROC = proc
            stderr_chunks: list[bytes] = []

            def _drain_stderr() -> None:
                if proc.stderr is not None:
                    try:
                        stderr_chunks.append(proc.stderr.read())
                    except OSError:
                        pass

            err_thread = threading.Thread(target=_drain_stderr, daemon=True)
            err_thread.start()
            try:
                proc.wait(timeout=duration + 30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise RuntimeError("Превышено время записи скринкаста.")
            finally:
                if proc.stdin is not None and not proc.stdin.closed:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                err_thread.join(timeout=2.0)
                with CAST_PROC_LOCK:
                    if ACTIVE_CAST_PROC is proc:
                        ACTIVE_CAST_PROC = None
            stderr_bytes = b"".join(stderr_chunks)
            actual_dur = max(1, min(duration, int(round(time.monotonic() - started_at))))
            if not out_path.exists() or out_path.stat().st_size == 0:
                err = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()[:240] or "ошибка записи ffmpeg"
                raise RuntimeError(f"Не удалось записать скринкаст: {err}")
            data = out_path.read_bytes()
            out_w = min(1920, w)
            out_h = int(round(h * (out_w / float(w))))
            out_h -= out_h % 2
            return data, out_w, out_h, actual_dur
    finally:
        ACTIVE_CAST_DONE.set()
        RECORD_LOCK.release()
