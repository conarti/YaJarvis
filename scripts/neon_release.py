#!/usr/bin/env python3
"""Build metadata, one explicit LAN target or offline Stable publication."""
import argparse
import base64
import hashlib
import io
from http.cookiejar import CookieJar
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import zipfile
from urllib.request import build_opener, HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request

MODELS = {"mini": "mini3pro", "midi": "midi"}
VERSION = r"[0-9][0-9A-Za-z._+-]{0,63}"
PLUGIN = r"[a-z0-9][a-z0-9-]{1,31}"
GITHUB_RELEASE_BASE = "https://github.com/conarti/YaJarvis/releases/download"
GITHUB_RELEASE_FEED = "https://api.github.com/repos/conarti/YaJarvis/releases?per_page=30"


def require(condition, why):
    if not condition:
        raise ValueError(why)


def artifact(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def describe(path, version, commit, modules):
    require(re.fullmatch(VERSION, version) and re.fullmatch(r"[a-f0-9]{40}", commit), "Версия или ревизия")
    require(path.name == f"jarvisd-{version}-arm64" and not path.is_symlink(), "Неверное имя сборки")
    require(0 < path.stat().st_size <= 32 << 20, "Размер ядра вне допустимых границ")
    require(isinstance(modules, list) and all(re.fullmatch(PLUGIN, m) for m in modules)
            and len(set(modules)) == len(modules), "Неверный список модулей")
    return dict(file=path.name, version=version, commit=commit, modules=sorted(modules),
                arch="arm64", **artifact(path.read_bytes()))


def candidate(meta):
    info = json.loads(meta.read_bytes())
    require(Path(info["file"]).name == info["file"], "Неверный путь ядра")
    path = meta.parent / info["file"]
    clean = describe(path, info["version"], info["commit"], info["modules"])
    require({k: info[k] for k in clean} == clean, "Сборка изменилась")
    data = path.read_bytes()
    require(artifact(data)["sha256"] == info["sha256"], "Сборка изменилась")
    return info, data


def target(conf, name, pair_test):
    require(name in MODELS and (name == "mini" or pair_test), "Нужна одна цель, для Миди также --pair-test")
    rows = [line.strip().split("|") for line in conf.read_text().splitlines() if line.strip()
            and not line.lstrip().startswith("#")]
    matches = [row for row in rows if row[0] == name]
    require(len(matches) == 1 and len(matches[0]) == 4, "Неоднозначная цель")
    _, _, ip, mdns = matches[0]
    addr = ipaddress.IPv4Address(ip)
    require(addr.is_private and not addr.is_loopback and not addr.is_link_local
            and re.fullmatch(r"[A-Za-z0-9-]+\.local\.?", mdns), "Цель за пределами домашней сети")
    return ip, mdns


def verified(old, new, info):
    # boot_id changes on a Linux reboot, instance_id changes on a jarvisd restart.
    return (new.get("ready") is True and new.get("version") == info["version"]
            and bool(new.get("instance_id")) and new["instance_id"] != old.get("instance_id")
            and sorted(new.get("modules", [None])) == info["modules"] and new.get("mic") is not False)


def install(answer, info, data, name):
    require(artifact(data)["sha256"] == info["sha256"], "Файл изменился")
    old = answer("/healthz")
    require(old.get("ready") is True and old.get("version") and old["version"] != info["version"]
            and sorted(old["modules"]) == info["modules"], "Проверьте версию и набор модулей")
    speaker = answer("/api/state")["speaker"]
    require(speaker.get("model_id") == MODELS[name], "Модель устройства не совпала")
    require(speaker.get("talking") is False and not speaker.get("busy"), "Колонка занята")
    music = answer("/api/music")
    group = answer("/api/speaker/group")
    require(not (music.get("playing") or group.get("receiving") or group.get("streaming")),
            "Колонка воспроизводит звук или принимает его от стереопары")
    require(answer("/api/update/upload", data, "PUT").get("ok") is True, "Панель не приняла обновление")
    for _ in range(60):
        time.sleep(2)
        try:
            if verified(old, answer("/healthz"), info):
                return
        except (OSError, ValueError):
            pass
    raise ValueError("Новая версия или готовность не подтверждены. Повторной установки не будет")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def connect(hosts):
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()), NoRedirect())

    def request(path, data=None, method="GET"):
        content = "application/octet-stream" if path == "/api/update/upload" else "application/json"
        req = Request(base + path, data=data, method=method, headers={"X-Jarvis": "1", "Content-Type": content})
        with opener.open(req, timeout=100 if method == "PUT" else 4) as resp:
            return json.load(resp)

    for host in hosts:
        for port in (8080, 8088, 8081, 8090):
            base = f"http://{host}:{port}"
            try:
                if request("/healthz").get("ready") is not True:
                    continue
            except (OSError, ValueError):
                continue
            password = subprocess.check_output(["/usr/bin/security", "find-generic-password",
                                                "-s", "YaJarvis-Midi", "-a", "panel", "-w"])
            auth = request("/api/login", encode({"password": password.decode().rstrip("\n")}), "POST")
            require(auth.get("ok") is True, "Вход не выполнен")
            return request
    raise ValueError("Панель недоступна")


def signer_command(key, *args):
    with key.open("rb") as stream:
        encrypted = stream.readline(128).strip() == b"-----BEGIN ENCRYPTED PRIVATE KEY-----"
    password = b""
    if encrypted:
        from neon_family import keychain
        password = keychain("YaJarvis-Neon-PKI-v1", "stable-signing-key", identity=key).encode()
    return subprocess.check_output(["openssl", *args, "-passin", "stdin"], input=password + b"\n",
                                   stderr=subprocess.DEVNULL)


def public_key(key):
    der = signer_command(key, "pkey", "-in", key, "-pubout", "-outform", "DER")
    require(len(der) == 44 and der.startswith(bytes.fromhex("302a300506032b6570032100")), "Нужен Ed25519")
    return base64.b64encode(der[-32:]).decode()


RETAINED_FILES = {"plugin.json", "main.lua", "plugin", "xray", "geoip.dat", "geosite.dat", "icon.svg", "README.md", "LICENSE", "yandex-maps"}
BLOCKED_PLUGINS = {"pc-screen", "web-browser", "pc-control", "wake-pc"}


def retained_pins(spec):
    pins=spec.get("plugins",[])
    retained=spec.get("retained",[])
    require(isinstance(pins,list) and isinstance(retained,list) and len(pins)+len(retained)<=64,"Неверный состав выпуска")
    seen=set()
    for pin in pins+retained:
        require(isinstance(pin,dict) and isinstance(pin.get("id"),str) and re.fullmatch(PLUGIN,pin["id"])
                and isinstance(pin.get("version"),str) and re.fullmatch(VERSION,pin["version"])
                and pin["id"] not in seen and pin["id"] not in BLOCKED_PLUGINS,"Повторяющийся или запрещённый плагин")
        seen.add(pin["id"])
    for pin in retained:
        files=pin.get("files")
        require(set(pin)=={"id","version","files"} and isinstance(files,dict)
                and set(files)<=RETAINED_FILES and "plugin.json" in files
                and bool({"main.lua","plugin","yandex-maps"}.intersection(files)),"Неверные файлы сохранённого плагина")
        require(all(isinstance(value,str) and re.fullmatch(r"[a-f0-9]{64}",value) for value in files.values()),"Неверный SHA256 сохранённого плагина")
        if pin["id"]=="vpn":
            require({"xray","geoip.dat","geosite.dat"}<=set(files),"Для сохранённого VPN нужны все ресурсы Xray")
    return retained


def publish(meta, spec, key, output, approve):
    info, core = candidate(meta)
    release_id = spec["release_id"]
    require(type(release_id) is int and 0 < release_id < 2**64 and approve == release_id
            and spec["tested_sha256"] == info["sha256"], "Нужно одобрить проверенный файл и номер выпуска")
    require(info.get("dirty") is False, "Stable требует сборки из чистой ревизии")
    base = spec["base_url"]
    require(base == GITHUB_RELEASE_BASE, "Stable использует только публичные релизы conarti/YaJarvis")
    tag = f"neon-family-{release_id}"
    retained = retained_pins(spec)
    require(spec["models"] == ["midi"] and len(spec["plugins"]) + len(retained) <= 64
            and len(spec.get("notes", "").encode()) <= 32000, "Неверный состав выпуска")
    require(not key.resolve().is_relative_to(output.resolve()), "Ключ должен храниться отдельно")
    public_key(key)
    output.mkdir(parents=True, exist_ok=True)
    require(all(int(p.name) < release_id for p in output.iterdir() if p.name.isdigit()), "Номер уже использован")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        tmp = Path(tmp)
        stage = tmp / str(release_id)
        stage.mkdir()

        def put(name, data):
            path = stage / name
            with path.open("xb") as file:
                file.write(data)
            return dict(url=f"{base}/{tag}/{name}", **artifact(data))

        pins = []
        for p in spec["plugins"]:
            pid = p["id"]
            require(re.fullmatch(PLUGIN, pid) and re.fullmatch(VERSION, p["version"])
                    and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", p["repo"])
                    and not {".", ".."}.intersection(p["repo"].split("/")), "Неверные данные плагина")
            require(pid not in BLOCKED_PLUGINS,
                    "Управление компьютером исключено из семейного комплекта")
            data = Path(p["file"]).read_bytes()
            require(0 < len(data) <= (24 << 20) and artifact(data)["sha256"] == p["sha256"],
                    "Плагин не прошёл проверку")
            require(zipfile.is_zipfile(io.BytesIO(data)), "Плагин должен быть архивом ZIP")
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                require(archive.namelist().count("plugin.json") == 1
                        and archive.getinfo("plugin.json").file_size <= (128 << 10), "Неверная структура архива")
                plugin = json.loads(archive.read("plugin.json"))
                require(plugin["id"] == pid and plugin["version"] == p["version"]
                        and not plugin.get("reboot_on_update"), "Архив не соответствует выпуску")
            pins.append(dict(id=pid, version=p["version"], repo=p["repo"], **put(pid + ".zip", data)))
        payload = dict(schema_version=1, approved=True, release_id=release_id, models=spec["models"],
                       notes=spec.get("notes", ""), version=info["version"], arch=info["arch"],
                       modules=info["modules"], core=put("jarvisd", core), plugins=pins)
        if retained:
            payload["retained"] = retained
        message = tmp / "payload"
        message.write_bytes(encode(payload))
        sig = signer_command(key, "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", message)
        envelope = encode(dict(payload=base64.b64encode(message.read_bytes()).decode(),
                               signature=base64.b64encode(sig).decode()))
        require(len(sig) == 64 and len(envelope) <= 256 << 10, "Неверный размер подписи или описания")
        (stage / "manifest.json").write_bytes(envelope)
        (tmp / "stable.json").write_bytes(envelope)
        stage.rename(output / str(release_id))
        (tmp / "stable.json").replace(output / "stable.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    build = sub.add_parser("describe")
    build.add_argument("binary", type=Path)
    build.add_argument("version")
    deploy = sub.add_parser("deploy")
    deploy.add_argument("meta", type=Path)
    deploy.add_argument("--target", default=os.environ.get("JARVIS_TARGETS", ""))
    deploy.add_argument("--pair-test", action="store_true")
    sign = sub.add_parser("publish")
    sign.add_argument("meta", type=Path)
    sign.add_argument("spec", type=Path)
    sign.add_argument("--key", required=True, type=Path)
    sign.add_argument("--output", required=True, type=Path)
    sign.add_argument("--approve", required=True, type=int)
    args = parser.parse_args()
    if args.action == "describe":
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        info = describe(args.binary, args.version, rev, [])
        changes = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], text=True)
        info["dirty"] = any(not line.endswith(".DS_Store") for line in changes.splitlines())
        with Path(str(args.binary) + ".json").open("xb") as meta:
            meta.write(encode(info) + b"\n")
        print(args.binary.name, info["sha256"])
    elif args.action == "deploy":
        require(not os.environ.get("JARVIS_HOST"), "Явный адрес запрещён")
        conf = Path(os.environ.get("JARVIS_SPEAKERS_CONF", Path(__file__).with_name("speakers.conf")))
        hosts = target(conf, args.target, args.pair_test)
        info, data = candidate(args.meta)
        install(connect(hosts), info, data, args.target)
        print(args.target, info["version"], "готова")
    else:
        spec = json.loads(args.spec.read_bytes())
        publish(args.meta, spec, args.key, args.output, args.approve)
        print("Stable", args.approve, "подписан локально. Публичный ключ", public_key(args.key))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc) if type(exc) is ValueError else "Проверка или операция не завершена") from None
