import ctypes
import os
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

import uiautomation as auto

from screen_state import STATE, capture_state, list_top_windows

DANGEROUS_LABELS = (
    "удалить",
    "оплатить",
    "купить",
    "форматировать",
    "сбросить",
    "очистить корзину",
    "delete",
    "purchase",
    "checkout",
    "pay ",
    "uninstall",
    "format",
)

KEY_MAP = {
    "enter": "{Enter}",
    "return": "{Enter}",
    "esc": "{Esc}",
    "escape": "{Esc}",
    "space": "{Space}",
    "tab": "{Tab}",
    "backspace": "{Back}",
    "delete": "{Del}",
    "del": "{Del}",
    "up": "{Up}",
    "down": "{Down}",
    "left": "{Left}",
    "right": "{Right}",
    "home": "{Home}",
    "end": "{End}",
    "pageup": "{PgUp}",
    "pagedown": "{PgDn}",
    "pgup": "{PgUp}",
    "pgdn": "{PgDn}",
    "insert": "{Ins}",
    "ins": "{Ins}",
    "printscreen": "{PrtSc}",
    "prtsc": "{PrtSc}",
    "win": "{Win}",
    "windows": "{Win}",
    "super": "{Win}",
    "apps": "{Apps}",
    "menu": "{Apps}",
    "capslock": "{CapsLock}",
    "F1": "{F1}",
    "f1": "{F1}",
    "f2": "{F2}",
    "f3": "{F3}",
    "f4": "{F4}",
    "f5": "{F5}",
    "f6": "{F6}",
    "f7": "{F7}",
    "f8": "{F8}",
    "f9": "{F9}",
    "f10": "{F10}",
    "f11": "{F11}",
    "f12": "{F12}",
}

MEDIA_KEYS = {
    "play_pause": "{Media_Play_Pause}",
    "next": "{Media_Next_Track}",
    "prev": "{Media_Prev_Track}",
    "mute": "{Volume_Mute}",
    "vol_up": "{Volume_Up}",
    "vol_down": "{Volume_Down}",
}


def _check_failsafe() -> None:
    mx, my = auto.GetCursorPos()
    if mx <= 3 and my <= 3:
        raise RuntimeError("Аварийная остановка: курсор мыши находится в верхнем левом углу экрана (0, 0).")


def _escape_sendkeys_text(text: str) -> str:
    """Экранирует спецсимволы синтаксиса uiautomation.SendKeys за один проход без двойной замены скобок."""
    out: list[str] = []
    for ch in text:
        if ch == "{":
            out.append("{{}")
        elif ch == "}":
            out.append("{}}")
        elif ch == "(":
            out.append("{(}")
        elif ch == ")":
            out.append("{)}")
        elif ch == "\r":
            continue
        elif ch == "\n":
            out.append("{Enter}")
        else:
            out.append(ch)
    return "".join(out)


def _format_chord(chord: str) -> str:
    raw = chord.strip()
    if not raw:
        raise ValueError("Пустое сочетание клавиш.")
    if raw in ("+", "-"):
        return raw
    parts = [p.strip().lower() for p in raw.replace("-", "+").split("+") if p.strip()]
    if not parts:
        raise ValueError("Пустое сочетание клавиш.")
    mods = ""
    main = parts[-1]
    for m in parts[:-1]:
        if m in ("ctrl", "control", "lctrl", "rctrl"):
            mods += "{Ctrl}"
        elif m in ("alt", "lalt", "ralt", "option"):
            mods += "{Alt}"
        elif m in ("shift", "lshift", "rshift"):
            mods += "{Shift}"
        elif m in ("win", "windows", "super", "meta"):
            mods += "{Win}"
    if main in KEY_MAP:
        return f"{mods}{KEY_MAP[main]}"
    if len(main) == 1:
        return f"{mods}{_escape_sendkeys_text(main)}"
    if main.upper() in auto.SpecialKeyNames:
        return f"{mods}{{{main}}}"
    raise ValueError(f"Неизвестная клавиша «{main}» в сочетании «{chord}».")


def _window_pattern(ctrl: auto.Control) -> Any:
    try:
        getter = getattr(ctrl, "GetWindowPattern", None)
        if callable(getter):
            return getter()
        return ctrl.GetPattern(auto.PatternId.WindowPattern)
    except Exception:
        return None


def _is_desktop_shell(ctrl: auto.Control) -> bool:
    cls = (ctrl.ClassName or "").strip().lower()
    name = (ctrl.Name or "").strip().lower()
    return cls in ("progman", "workerw", "shell_traywnd") or name == "рабочий стол"


def _find_window(query: str) -> auto.Control | None:
    q = query.strip().lower()
    root = auto.GetRootControl()
    if not q:
        fg = auto.GetForegroundControl()
        top = fg
        while top:
            parent = top.GetParentControl()
            if not parent or parent.NativeWindowHandle == root.NativeWindowHandle:
                break
            top = parent
        if top and not _is_desktop_shell(top):
            return top
        return None
    for ctrl in root.GetChildren():
        try:
            if ctrl.IsOffscreen or _is_desktop_shell(ctrl):
                continue
            title = (ctrl.Name or "").strip()
            cls = (ctrl.ClassName or "").strip()
            if title and (q in title.lower() or q in cls.lower()):
                return ctrl
        except Exception:
            continue
    return None


def _find_shortcut_or_app(target: str) -> str | None:
    q = target.strip().lower()
    roots = [
        os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
        os.path.expandvars(r"%PROGRAMDATA%\Microsoft\Windows\Start Menu\Programs"),
        os.path.expandvars(r"%USERPROFILE%\Desktop"),
    ]
    best: str | None = None
    for root in roots:
        p = Path(root)
        if not p.exists():
            continue
        for item in p.rglob("*.lnk"):
            stem = item.stem.lower()
            if stem == q:
                return str(item)
            if q in stem and best is None:
                best = str(item)
    return best


def run_quick_action(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action") or "").strip()
    target = str(payload.get("target") or "").strip()
    confirmed = bool(payload.get("confirmed"))

    with auto.UIAutomationInitializerInThread():
        if action == "list_windows":
            wins = list_top_windows(limit=20)
            if not wins:
                return {"result": "Сейчас нет открытых видимых окон."}
            names = ", ".join(f"«{w['title']}»" for w in wins)
            return {"result": f"Открытые окна ({len(wins)}): {names}."}

        _check_failsafe()

        if action in ("focus_window", "minimize_window", "maximize_window", "close_window"):
            ctrl = _find_window(target)
            if not ctrl:
                if not target:
                    return {"result": "Сейчас активно только окно рабочего стола, открытого окна приложения нет."}
                return {"result": f"Окно «{target}» не найдено."}
            title = (ctrl.Name or target or "окно").strip()
            hwnd = int(ctrl.NativeWindowHandle or 0)
            wp = _window_pattern(ctrl)
            user32 = ctypes.windll.user32
            if action == "focus_window":
                try:
                    if wp and wp.WindowVisualState == auto.WindowVisualState.Minimized:
                        wp.SetWindowVisualState(auto.WindowVisualState.Normal)
                    elif hwnd and user32.IsIconic(hwnd):
                        user32.ShowWindow(hwnd, 9)
                except Exception:
                    pass
                try:
                    ctrl.SetActive()
                    ctrl.SetFocus()
                except Exception:
                    if hwnd:
                        user32.SetForegroundWindow(hwnd)
                return {"result": f"Переключил на окно «{title}»."}
            if action == "minimize_window":
                if wp:
                    try:
                        wp.SetWindowVisualState(auto.WindowVisualState.Minimized)
                        return {"result": f"Свернул окно «{title}»."}
                    except Exception:
                        pass
                if hwnd:
                    user32.ShowWindow(hwnd, 6)
                    return {"result": f"Свернул окно «{title}»."}
                return {"result": f"Окно «{title}» не поддерживает сворачивание."}
            if action == "maximize_window":
                if wp:
                    try:
                        wp.SetWindowVisualState(auto.WindowVisualState.Maximized)
                        return {"result": f"Развернул окно «{title}»."}
                    except Exception:
                        pass
                if hwnd:
                    user32.ShowWindow(hwnd, 3)
                    return {"result": f"Развернул окно «{title}»."}
                return {"result": f"Окно «{title}» не поддерживает разворачивание."}
            if action == "close_window":
                if wp:
                    try:
                        wp.Close()
                        return {"result": f"Отправил запрос на закрытие окна «{title}»."}
                    except Exception:
                        pass
                if hwnd:
                    user32.PostMessageW(hwnd, 0x0010, 0, 0)
                    return {"result": f"Отправил запрос на закрытие окна «{title}»."}
                return {"result": f"Не удалось закрыть окно «{title}»."}

        if action == "media":
            cmd = target.lower() or "play_pause"
            key = MEDIA_KEYS.get(cmd)
            if not key:
                return {"result": f"Неизвестная медиа-команда «{target}»."}
            repeats = 3 if cmd in ("vol_up", "vol_down") else 1
            for _ in range(repeats):
                auto.SendKeys(key, waitTime=0.05)
            return {"result": f"Выполнена медиа-команда: {cmd}."}

        if action == "open_target":
            if not target:
                return {"result": "Укажи ссылку или название программы."}
            if target.startswith("ms-settings:"):
                os.startfile(target)
                return {"result": f"Открыл раздел параметров Windows ({target})."}
            if target.startswith(("http://", "https://", "steam://")):
                webbrowser.open(target)
                return {"result": f"Открыл ссылку {target}."}
            lnk = _find_shortcut_or_app(target)
            if lnk:
                os.startfile(lnk)
                return {"result": f"Запустил «{Path(lnk).stem}»."}
            known = {
                "блокнот": "notepad.exe",
                "notepad": "notepad.exe",
                "notepad.exe": "notepad.exe",
                "проводник": "explorer.exe",
                "explorer": "explorer.exe",
                "explorer.exe": "explorer.exe",
                "калькулятор": "calc.exe",
                "calculator": "calc.exe",
                "calc": "calc.exe",
                "calc.exe": "calc.exe",
                "paint": "mspaint.exe",
                "mspaint": "mspaint.exe",
                "mspaint.exe": "mspaint.exe",
                "диспетчер задач": "taskmgr.exe",
                "taskmgr": "taskmgr.exe",
                "taskmgr.exe": "taskmgr.exe",
            }.get(target.lower())
            if known:
                subprocess.Popen([known])
                return {"result": f"Запустил {known}."}
            return {"result": f"Ярлык приложения «{target}» не найден в меню Пуск или на Рабочем столе."}

        if action == "power":
            cmd = target.lower()
            if cmd == "lock":
                subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
                return {"result": "Экран компьютера заблокирован."}
            if cmd in ("sleep", "hibernate", "shutdown", "restart"):
                labels = {
                    "sleep": "перевод компьютера в спящий режим",
                    "hibernate": "перевод компьютера в гибернацию",
                    "shutdown": "выключение компьютера",
                    "restart": "перезагрузку компьютера",
                }
                if not confirmed:
                    return {
                        "result": f"Требуется подтверждение: переспроси пользователя вслух, точно ли выполнить {labels[cmd]}, и после его согласия вызови quick_pc_action повторно с confirmed=true."
                    }
                if cmd == "sleep":
                    def _enter_sleep() -> None:
                        fn = ctypes.windll.powrprof.SetSuspendState
                        fn.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte]
                        fn.restype = ctypes.c_ubyte
                        fn(0, 0, 0)

                    threading.Timer(1.0, _enter_sleep).start()
                    return {"result": "Перевожу компьютер в спящий режим (пробуждение по сети остаётся активным)."}
                if cmd == "hibernate":
                    subprocess.Popen(["shutdown.exe", "/h"])
                    return {"result": "Перевожу компьютер в гибернацию."}
                if cmd == "shutdown":
                    subprocess.Popen(["shutdown.exe", "/s", "/hybrid", "/t", "5"])
                    return {"result": "Компьютер выключится через 5 секунд (гибридный режим с поддержкой быстрого запуска)."}
                if cmd == "restart":
                    subprocess.Popen(["shutdown.exe", "/r", "/t", "5"])
                    return {"result": "Компьютер перезагрузится через 5 секунд."}
            return {"result": f"Неизвестная команда питания «{target}»."}

    return {"result": f"Неизвестное действие «{action}»."}


def _clean_elem_id(raw_id: Any) -> int | None:
    if raw_id is None:
        return None
    val = int(raw_id)
    return val if val > 0 else None


def _execute_single_ui_step(step: dict[str, Any], confirmed: bool) -> tuple[str | None, str]:
    action = str(step.get("action") or "").strip()
    elem_id = _clean_elem_id(step.get("element_id"))
    nx = step.get("x")
    ny = step.get("y")
    has_coords = nx is not None and ny is not None

    if action in ("click", "double_click", "right_click", "move"):
        px, py, label = STATE.resolve_point(elem_id, nx, ny)
        lower_label = label.lower()
        if not confirmed and any(word in lower_label for word in DANGEROUS_LABELS):
            return (
                f"Требуется подтверждение: элемент {label} выглядит как потенциально опасное действие. Спроси устное согласие пользователя и повтори вызов с confirmed=true.",
                "",
            )
        if action == "move":
            auto.MoveTo(px, py, moveSpeed=2)
            return None, f"Переместил курсор на {label}."
        if action == "click":
            auto.Click(px, py, waitTime=0.08)
            return None, f"Кликнул по {label}."
        if action == "double_click":
            auto.DoubleClick(px, py, waitTime=0.08)
            return None, f"Двойной клик по {label}."
        auto.RightClick(px, py, waitTime=0.08)
        return None, f"Правый клик по {label}."

    if action == "drag":
        px1, py1, l1 = STATE.resolve_point(elem_id, nx, ny)
        px2, py2, l2 = STATE.resolve_point(None, step.get("to_x"), step.get("to_y"))
        auto.DragDrop(px1, py1, px2, py2, moveSpeed=1.5, waitTime=0.1)
        return None, f"Перетащил из {l1} в {l2}."

    if action == "scroll":
        if elem_id is not None or has_coords:
            px, py, _ = STATE.resolve_point(elem_id, nx, ny)
            auto.MoveTo(px, py, moveSpeed=3)
        delta = int(step.get("scroll_delta") or 5)
        steps_n = max(1, min(25, abs(delta)))
        if delta >= 0:
            auto.WheelDown(wheelTimes=steps_n, waitTime=0.05)
            return None, f"Прокрутил вниз ({steps_n})."
        auto.WheelUp(wheelTimes=steps_n, waitTime=0.05)
        return None, f"Прокрутил вверх ({steps_n})."

    if action == "type_text":
        text = str(step.get("text") or "")
        if not text:
            raise ValueError("Пустой текст для ввода.")
        if elem_id is not None or has_coords:
            px, py, _ = STATE.resolve_point(elem_id, nx, ny)
            auto.Click(px, py, waitTime=0.08)
        escaped = _escape_sendkeys_text(text)
        auto.SendKeys(escaped, interval=0.008, waitTime=0.05)
        if step.get("press_enter"):
            auto.SendKeys("{Enter}", waitTime=0.05)
        return None, f"Ввёл текст ({len(text)} симв.)."

    if action == "press_key":
        chord = str(step.get("key") or "").strip()
        seq = _format_chord(chord)
        auto.SendKeys(seq, waitTime=0.05)
        return None, f"Нажал клавишу {chord}."

    if action == "wait":
        sec = float(step.get("wait_sec") or 1.5)
        sec = max(0.2, min(15.0, sec))
        time.sleep(sec)
        return None, f"Подождал {sec:g} сек."

    raise ValueError(f"Неизвестное UI-действие «{action}».")


def run_ui_action(payload: dict[str, Any]) -> dict[str, Any]:
    confirmed = bool(payload.get("confirmed"))
    raw_steps = payload.get("steps")
    step_list: list[dict[str, Any]] = (
        [s for s in raw_steps if isinstance(s, dict)][:8]
        if isinstance(raw_steps, list) and raw_steps
        else [payload]
    )

    notes: list[str] = []
    with auto.UIAutomationInitializerInThread():
        _check_failsafe()
        for step in step_list:
            _check_failsafe()
            blocked, note = _execute_single_ui_step(step, confirmed)
            if blocked:
                return {"result": blocked}
            if note:
                notes.append(note)

    time.sleep(0.25)
    scope = str(payload.get("scope") or "monitor")
    if scope not in ("monitor", "window", "cursor"):
        scope = "monitor"
    return capture_state(scope=scope, prefix_note=" ".join(notes))
