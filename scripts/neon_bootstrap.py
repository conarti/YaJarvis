#!/usr/bin/env python3
"""Check or activate the staged Midi installation after physical family handoff preparation.

Does not erase accounts, change Wi-Fi, approve a release or send a Telegram message.
"""
import argparse
import base64
from getpass import getpass
import hashlib
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode

from neon_family import configure, panel
from neon_release import require

BLOCKED = {"pc-control", "pc-screen", "web-browser", "wake-pc"}
TELEGRAM_SHA256 = "ce11a583fa7868f1f41511133c7b63e6008aa8b2085ab40b1aafe2945c4cf544"

# No user-controlled terminal commands. The check never reads user settings, keys or logs.
CHECK = """cd /data/opt/jarvisd; test ! -f update-rust.json; test ! -e jarvisd.next-rust;
test ! -e family-stable-previous; test ! -e family-before-manual-rollback;
test ! -e family-stable-transaction.json; test ! -e family-stable-packages;
test ! -e family-stable-manifest.json; test ! -e family-stable-candidate.json;
test ! -e family-stable-state.json; test ! -e family-stable-rollback;
test ! -e neon-prep/family-stable-client.pem;
test -f neon-prep/family-stable.json; test ! -L neon-prep/family-stable.json;
grep -Fq 'https://api.github.com/repos/conarti/YaJarvis/releases?per_page=30' neon-prep/family-stable.json;
test -f /tmp/jarvisd/family-supervisor-v1;
p=$(cat /tmp/jarvisd/family-supervisor-v1); test "$(readlink /proc/$p/exe)" = /data/opt/jarvisd/jarvis-supervisor;
test ! -e family-stable.json; test ! -e family-stable-client.pem;"""
ACTIVATE = """chmod 600 neon-prep/family-stable.json;
ln neon-prep/family-stable.json family-stable.json;
sync;"""


def device_check(call, supervisor=None):
    operation = CHECK
    if supervisor is not None:
        require(re.fullmatch("[0-9a-f]{64}", supervisor), "Неверная контрольная сумма supervisor")
        operation += f"\necho '{supervisor}  jarvis-supervisor' | sha256sum -c - >/dev/null;\n" + ACTIVATE
    session = call("/api/console/session", {"ssh": False})["id"]
    try:
        text = "printf '\\n'; (set -e; umask 077; " + operation + " ); printf '\\nNEON_READY=%s\\n' \"$?\"\n"
        call("/api/console/input", {"id": session, "text": text})
        buf = bytearray()
        with call("/api/console/stream?" + urlencode({"id": session}), stream=True) as stream:
            for line in stream:
                if line.startswith(b"data: "):
                    try:
                        buf.extend(base64.b64decode(line[6:].strip(), validate=True))
                    except ValueError:
                        continue
                if len(buf) > 32768 or re.search(rb"[\r\n]NEON_READY=\d+[\r\n]", buf):
                    break
        require(re.search(rb"[\r\n]NEON_READY=0[\r\n]", buf), "Проверьте программу запуска, подготовленные файлы и отсутствие старого снимка")
    finally:
        call("/api/console/close", {"id": session})


def separated(call):
    state = call("/api/state")["speaker"]
    require(state.get("model_id") == "midi" and state.get("busy") is False and not state.get("talking"),
            "Нужна свободная Миди")
    require(call("/api/speaker/group").get("mode") == "off", "Сначала отключите пару")
    house = call("/api/speaker/house")
    require(house.get("linked") is False and house.get("peers") == [] and not house.get("call"),
            "Сначала отключите прежний дом")
    require(not call("/api/music").get("playing") and not call("/api/bluetooth").get("connected"),
            "Остановите воспроизведение и отсоедините Bluetooth")
    plugins = call("/api/plugins")
    ids = {p["id"] for p in plugins["installed"]}
    require("telegram" in ids and not ids.intersection(BLOCKED) and not plugins.get("composition_pending"),
            "Проверьте наличие Telegram и удалите плагины управления ПК и браузером")
    require(not call("/api/update").get("stable", {}).get("enabled"), "Семейный режим уже включён")


def activate(call, package, supervisor, *, confirmed_clean):
    require(confirmed_clean is True, "Требуется подтверждение чистого семейного профиля")
    separated(call)
    old = call("/healthz")
    require(old.get("ready") and old.get("version") == "0.11.7-neon.26" and old.get("boot_id"),
            "Для первичной настройки требуется проверенный кандидат neon.26")
    require(supervisor.name == "jarvis-supervisor-0.11.7-neon.26-arm64" and
            supervisor.is_file() and not supervisor.is_symlink(), "Нужен проверенный supervisor той же сборки")
    digest = hashlib.sha256(supervisor.read_bytes()).hexdigest()
    data = package.read_bytes()
    require(hashlib.sha256(data).hexdigest() == TELEGRAM_SHA256, "Неверный пакет семейного Telegram")
    device_check(call)
    result = call("/api/plugins/upload", data)
    require(result.get("ok") and result["plugin"]["id"] == "telegram"
            and result["plugin"]["version"] == "1.1.0-neon.1" and not result.get("reboot_from"),
            "Проверьте семейный плагин в панели")
    separated(call)
    device_check(call, digest)
    require(call("/api/standalone/reboot", {}).get("rebooting"), "Проверьте перезапуск вручную")
    return old["boot_id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--activate-clean-family", action="store_true")
    parser.add_argument("--telegram", type=Path)
    parser.add_argument("--supervisor", type=Path)
    args = parser.parse_args()
    if args.activate_clean_family:
        require(args.telegram and args.supervisor, "Нужны --telegram и --supervisor")
        password = getpass("Новый пароль семейной панели Миди. ")
        require(password, "Введите пароль семейной панели")
    else:
        password = None
    call = panel(args.identity, password)
    require(call("/api/state")["speaker"]["model_id"] == "midi", "Ожидается Миди")
    if not args.activate_clean_family:
        device_check(call)
        print("Подготовленные файлы и служба запуска на месте. Настройки не изменялись.")
        separated(call)
        print("Пара и старый дом отключены. Чистоту профиля нужно подтвердить отдельно.")
        return
    boot = activate(call, args.telegram, args.supervisor, confirmed_clean=True)
    for _ in range(32):
        time.sleep(4)
        try:
            new = call("/healthz")
        except OSError:
            continue
        if new.get("ready") and new.get("boot_id") and new["boot_id"] != boot:
            configure(call, apply=True, identity=args.identity)
            print("Миди перезапущена. Проверьте голос, музыку и три личных чата.")
            return
    raise ValueError("Повторная установка запрещена до проверки текущего состояния Миди")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, TypeError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc) if type(exc) is ValueError else "Связь или проверка Миди не удалась") from None
