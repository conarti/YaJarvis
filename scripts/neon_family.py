#!/usr/bin/env python3
"""Bind a pre-registered family bot only through the authenticated family panel."""
import argparse
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
from urllib.request import build_opener, HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request

from neon_release import encode, NoRedirect, require

ORIGIN = "https://midi.belouscloud.ru"


def pki_root(identity=None):
    configured = os.environ.get("NEON_PKI_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    if identity is not None:
        for directory in Path(identity).expanduser().resolve().parents:
            if (directory / "tools/keychain").is_file():
                return directory
    raise ValueError("Укажите NEON_PKI_DIR или identity внутри каталога PKI с tools/keychain")


def keychain(service, account, identity=None):
    # Existing panel and Telegram items predate the PKI helper and have their own ACLs.
    if (service, account) in {
        ("YaJarvis-Midi", "panel"),
        ("YaJarvis-Telegram-Parents", "bot"),
        ("YaJarvis-Telegram-Parents", "allowed_users"),
    }:
        value = subprocess.check_output(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account, "-w"],
            stderr=subprocess.DEVNULL,
        ).decode().rstrip("\n")
        # macOS security -w may hex-encode an item containing Cyrillic text.
        if account == "allowed_users" and re.fullmatch(r"(?:[a-fA-F0-9]{2})+", value):
            value = bytes.fromhex(value).decode("utf-8")
        return value
    # The prepared Security.framework helper disables authentication UI. Locked
    # Keychain / unapproved legacy ACLs fail closed instead of opening a dialog.
    bridge = pki_root(identity) / "tools/keychain"
    require(bridge.is_file(), "Подготовьте локальный PKI bridge для доступа к Связке ключей")
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen([bridge, "get", service, account, str(write_fd)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   pass_fds=(write_fd,))
        os.close(write_fd)
        write_fd = None
        with os.fdopen(read_fd, "rb") as stream:
            value = stream.read()
        read_fd = None
        require(process.wait() == 0 and value, "Связка ключей недоступна без диалога авторизации")
        return value.decode().rstrip("\n")
    finally:
        if read_fd is not None:
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)


def admin_context(identity):
    identity = Path(identity)
    key = identity.with_name("mac-key.pem") if identity.name == "mac.pem" else None
    for path in (identity, key) if key else (identity,):
        require(path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o077 == 0
                and path.stat().st_uid == os.getuid(),
                "Нужны сертификат и ключ администратора в PEM с правами 0600")
    ctx = ssl.create_default_context()
    # A callback prevents OpenSSL from prompting on the terminal. It is not
    # invoked for an unencrypted legacy combined PEM.
    ctx.load_cert_chain(identity, keyfile=key,
                        password=lambda: keychain("YaJarvis-Neon-PKI-v1", "admin-mac-key", identity=identity))
    return ctx


def panel(identity, password=None):
    ctx = admin_context(identity)
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ctx), HTTPCookieProcessor(CookieJar()), NoRedirect())

    def call(path, body=None, *, stream=False):
        binary = isinstance(body, bytes)
        data = body if binary or body is None else encode(body)
        req = Request(ORIGIN + path, data=data, headers={
            "X-Jarvis": "1", "Content-Type": "application/octet-stream" if binary else "application/json"})
        if stream:
            return opener.open(req, timeout=12)
        with opener.open(req, timeout=40) as response:
            return json.load(response)

    if password is None:
        password = keychain("YaJarvis-Midi", "panel", identity=identity)
    require(call("/api/login", {"password": password}).get("ok") is True,
            "Вход в панель не выполнен")
    return call


def preflight(call):
    state = call("/api/state")["speaker"]
    require(state.get("model_id") == "midi" and state.get("busy") is False,
            "Нужна свободная Миди с новой прошивкой")
    require(call("/api/speaker/group").get("mode") == "off", "Миди всё ещё в стереопаре")
    house = call("/api/speaker/house")
    require(house.get("linked") is False and house.get("peers") == [], "Миди привязана к прежнему дому")
    stable = call("/api/update").get("stable") or {}
    require(all(stable.get(k) is True for k in ("enabled", "config_valid", "supervisor_ready")),
            "Проверьте семейный режим, сертификат и программу запуска")
    require(not stable.get("transaction") and not stable.get("can_rollback") and not stable.get("error"),
            "Первичная привязка бота должна предшествовать первому снимку Stable")
    pkg = next((p for p in call("/api/plugins")["installed"] if p["id"] == "telegram"), {})
    require(pkg.get("version") == "1.1.0-neon.1" and pkg.get("kind") == "lua",
            "Нужен Telegram 1.1.0-neon.1 с запретом групповых чатов")
    return pkg


def configure(call, apply=False, identity=None):
    pkg = preflight(call)
    users = keychain("YaJarvis-Telegram-Parents", "allowed_users", identity=identity)
    match = re.fullmatch(r"мама=([1-9]\d+), папа=([1-9]\d+), брат=([1-9]\d+)", users)
    require(match and len(set(match.groups())) == 3, "Список должен содержать три разных личных чата")
    token = keychain("YaJarvis-Telegram-Parents", "bot", identity=identity)
    require(re.fullmatch(r"\d+:[a-zA-Z0-9_-]{30,}", token), "Нет токена родительского бота")
    if apply:
        # Keep the new token and the non-empty allowlist in the same settings transaction.
        result = call("/api/plugins/telegram/settings",
                      {"bot_token": token, "allowed_users": users, "speak_on_speaker": False,
                       "receive_updates": True})
        require(result.get("ok") is True, "Плагин отклонил параметры")
        if not pkg.get("enabled"):
            require(call("/api/plugins/telegram/enable", {"on": True}).get("ok") is True,
                    "Плагин не удалось включить")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--bind-after-separation", action="store_true")
    parser.add_argument("--ask-password", action="store_true", help="Ввести новый пароль семейной панели скрыто")
    args = parser.parse_args()
    from getpass import getpass
    password = getpass("Пароль семейной панели Миди. ") if args.ask_password else None
    configure(panel(args.identity, password), args.bind_after_separation, identity=args.identity)
    print("Настройки сохранены. Доставка сообщений не проверялась." if args.bind_after_separation
          else "Проверка пройдена. Настройки не изменялись.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc) if type(exc) is ValueError else "Подключение или проверка не удались") from None
