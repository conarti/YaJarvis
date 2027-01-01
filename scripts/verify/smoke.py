#!/usr/bin/env python3
"""Read-only smoke check of a YaJarvis speaker through its panel API.

Usage:
  scripts/verify/smoke.sh <host[:port]> [--out DIR] [--label NAME] [--expect-version V]
  python3 scripts/verify/smoke.py <host[:port]> [...]

What it does (never changes speaker state):
  * GET /healthz (no login): reachable, ready, version, mic, boot_id, instance_id.
  * POST /api/login with the panel password from the macOS Keychain
    (service YaJarvis-Midi, account panel) -- the only non-GET request; it opens a
    session and changes no settings. The password is never printed or saved.
  * GET-only reads of state, plugins, VPN view, assistants, player, Bluetooth,
    multiroom, timers, smart home, Wi-Fi, update status, diagnostics and logs.
  * Writes report.json (checks + sanitized snapshots), summary.txt and the
    sanitized diagnostic report to --out.

Only endpoints listed in READ_ENDPOINTS are requested, and only with GET.
Exit code: 0 = no failed checks, 1 = at least one failed check, 2 = usage/setup error.
"""
import argparse
import datetime as dt
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

KEYCHAIN_SERVICE = "YaJarvis-Midi"
KEYCHAIN_ACCOUNT = "panel"
DEFAULT_PORTS = (8080, 8088, 8081, 8090)

# Every path the check may read. All are GET routes in jarvis/core/src/web/mod.rs.
READ_ENDPOINTS = {
    "state": "/api/state",
    "plugins": "/api/plugins",
    "music": "/api/music",
    "bluetooth": "/api/bluetooth",
    "speaker_group": "/api/speaker/group",
    "speaker_house": "/api/speaker/house",
    "timers": "/api/timers",
    "stats": "/api/stats",
    "journal": "/api/journal",
    "update": "/api/update",
    "wifi": "/api/wifi",
    "home": "/api/home",
    "home_assistant": "/api/home-assistant",
    "ha_status": "/api/ha/status",
    "hw_vqe": "/api/hw/vqe",
    "train_wake_profiles": "/api/train/wake/profiles",
    "people": "/api/people",
    "logs_hardware": "/api/logs/hardware",
    "logs_jarvis": "/api/logs?src=jarvis&n=400",
    "logs_alice": "/api/logs?src=alice&n=200",
    "logs_media": "/api/logs?src=media&n=200",
    "logs_report": "/api/logs/report",
}
# Endpoints whose failure fails the run. Others are recorded as warnings.
REQUIRED = {"state", "plugins", "music", "bluetooth", "speaker_group", "timers", "update",
            "logs_jarvis", "logs_report", "logs_hardware"}

SECRET_KEY = re.compile(
    r"(passw|pwd|token|secret|cookie|auth(?!or)|credential|private|api_?key|^key$|_key$|^keys$|"
    r"uuid|e-?mail|^login$|hwid|fingerprint)", re.I)


URL_SECRET = re.compile(r"\b(vless|vmess|trojan|ss|hysteria2?|hy2|tuic|socks5h?|wireguard|wg)://\S+", re.I)
QUERY_SECRET = re.compile(r"([?&](?:token|key|password|passwd|auth|access_token|sig|signature)=)[^&\s\"']+", re.I)
BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.I)
LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")


def redact_text(text, secrets=()):
    if not isinstance(text, str):
        return text
    for s in secrets:
        if s and len(s) >= 4:
            text = text.replace(s, "[REDACTED]")
    text = URL_SECRET.sub(lambda m: m.group(1) + "://[REDACTED]", text)
    text = QUERY_SECRET.sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = BEARER.sub(lambda m: m.group(1) + "[REDACTED]", text)
    return text


def sanitize(value, secrets=(), key=None):
    """Drop values under secret-looking keys and scrub secret-looking strings."""
    if key is not None and SECRET_KEY.search(key) and not isinstance(value, bool):
        if isinstance(value, (dict, list)):
            return "[REDACTED]" if value else value
        if value in (None, "", 0):
            return value
        return "[REDACTED]"
    if isinstance(value, dict):
        return {k: sanitize(v, secrets, k) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(v, secrets, key) for v in value]
    if isinstance(value, str):
        return redact_text(value, secrets)
    return value


KEYCHAIN_SERVICES = ("YaJarvis-Midi", "YaJarvis-Midi-Family")
# Which Keychain service worked last time for a host. Only the service name is stored, never the password.
CACHE_PATH = Path.home() / ".cache" / "yajarvis-verify" / "keychain-service.json"


def keychain_candidates(host, forced=None):
    """Return [(service, password)]. Env YJ_PANEL_PASSWORD wins; then --keychain-service; then the
    service that worked for this host before; then YaJarvis-Midi, then YaJarvis-Midi-Family."""
    env = os.environ.get("YJ_PANEL_PASSWORD")
    if env:
        return [("env", env.rstrip("\n"))]
    order = list(KEYCHAIN_SERVICES)
    if forced:
        order = [forced]
    else:
        try:
            cached = json.loads(CACHE_PATH.read_text()).get(host)
            if cached in order:
                order.remove(cached)
                order.insert(0, cached)
        except (OSError, ValueError):
            pass
    out = []
    for svc in order:
        res = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", svc,
                              "-a", KEYCHAIN_ACCOUNT, "-w"], capture_output=True)
        if res.returncode == 0 and res.stdout:
            out.append((svc, res.stdout.decode().rstrip("\n")))
    if not out:
        raise SystemExit("Не удалось прочитать пароль панели из Связки ключей "
                         f"(сервисы {', '.join(order)}, аккаунт {KEYCHAIN_ACCOUNT})")
    return out


def remember_service(host, svc):
    if svc == "env":
        return
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(CACHE_PATH.read_text()) if CACHE_PATH.exists() else {}
        data[host] = svc
        CACHE_PATH.write_text(json.dumps(data))
    except (OSError, ValueError):
        pass


def login_with_keychain(panel, host, forced=None):
    """Log in, trying at most the known Keychain entries. Stops at the first success.
    Returns (ok, service_used, secrets, attempts)."""
    secrets, attempts = [], []
    for svc, pw in keychain_candidates(host, forced):
        secrets.append(pw)
        status, ok = panel.login(pw)
        attempts.append({"service": svc, "http": status})
        if ok:
            remember_service(host, svc)
            return True, svc, tuple(secrets), attempts
        if status == 429:
            break
    return False, None, tuple(secrets), attempts


class Panel:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _open(self, path, data=None, method="GET", timeout=15):
        headers = {"X-Jarvis": "1"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.headers.get("content-type", ""), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("content-type", "") if e.headers else "", e.read()
        except (OSError, urllib.error.URLError) as e:
            return None, "", str(getattr(e, "reason", e)).encode()

    def get(self, name):
        path = READ_ENDPOINTS[name]
        status, ctype, body = self._open(path, method="GET")
        text = body.decode("utf-8", "replace")
        parsed = None
        if "json" in ctype or text[:1] in "{[":
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
        return {"path": path, "status": status, "content_type": ctype, "json": parsed, "text": text}

    def login(self, password):
        data = json.dumps({"password": password}).encode()
        status, _, body = self._open("/api/login", data=data, method="POST")
        try:
            ok = json.loads(body).get("ok") is True
        except (ValueError, AttributeError):
            ok = False
        return status, ok


def find_panel(host):
    if ":" in host and not host.startswith("["):
        h, p = host.rsplit(":", 1)
        candidates = [(h, int(p))]
    else:
        candidates = [(host, p) for p in DEFAULT_PORTS]
    for h, p in candidates:
        panel = Panel(f"http://{h}:{p}")
        status, _, body = panel._open("/healthz", timeout=4)
        if status == 200:
            try:
                return panel, json.loads(body)
            except ValueError:
                pass
    return None, None


def pick(d, *keys):
    out = {}
    if isinstance(d, dict):
        for k in keys:
            if k in d:
                out[k] = d[k]
    return out


def main():
    ap = argparse.ArgumentParser(description="Read-only YaJarvis smoke check")
    ap.add_argument("host", help="speaker host or host:port")
    ap.add_argument("--out", help="evidence directory (default ./verify-evidence/<label>-<ts>)")
    ap.add_argument("--label", default=None, help="name for the evidence directory")
    ap.add_argument("--expect-version", default=None, help="fail if /healthz version differs")
    ap.add_argument("--keychain-service", default=None, help="use only this Keychain service for the panel password")
    args = ap.parse_args()

    now = dt.datetime.now().astimezone()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    label = args.label or re.sub(r"[^A-Za-z0-9_.-]", "_", args.host)
    out = Path(args.out or f"verify-evidence/{label}-{stamp}")
    out.mkdir(parents=True, exist_ok=True)

    checks = []

    def check(cid, ok, detail="", warn=False, feature=""):
        status = "pass" if ok else ("warn" if warn else "fail")
        checks.append({"id": cid, "status": status, "detail": detail, "feature": feature})

    report = {"schema": "yajarvis-smoke/1", "read_only": True, "host": args.host,
              "started_at": now.isoformat(timespec="seconds"), "checks": checks,
              "endpoints": {}, "snapshot": {}}

    panel, health = find_panel(args.host)
    check("reachable", panel is not None, f"GET /healthz on {args.host}", feature="I.panel")
    if panel is None:
        return finish(report, out, 1)
    report["base_url"] = panel.base
    report["snapshot"]["healthz"] = health
    check("health_ready", health.get("ready") is True, f"ready={health.get('ready')}", feature="I.panel")
    version = health.get("version")
    check("version", bool(version), f"version={version}", feature="I.update")
    if args.expect_version:
        check("version_expected", version == args.expect_version,
              f"expected {args.expect_version}, got {version}", feature="I.update")
    check("mic_healthz", health.get("mic") is True, f"mic={health.get('mic')}", warn=True, feature="A.wake")
    check("boot_instance_ids", bool(health.get("boot_id")) and bool(health.get("instance_id")),
          f"boot_id={health.get('boot_id')} instance_id={health.get('instance_id')}", feature="D.watchdog")

    ok, svc, secrets, attempts = login_with_keychain(panel, args.host, args.keychain_service)
    report["login_info"] = {"service": svc, "attempts": attempts}
    check("login", ok, "POST /api/login " + ", ".join(f"{a['service']}: HTTP {a['http']}" for a in attempts), feature="I.panel")
    if not ok:
        return finish(report, out, 1)

    results = {}
    for name in READ_ENDPOINTS:
        r = panel.get(name)
        results[name] = r
        good = r["status"] == 200
        report["endpoints"][name] = {"path": r["path"], "status": r["status"],
                                     "bytes": len(r["text"]), "json": r["json"] is not None}
        check(f"endpoint:{name}", good, f"GET {r['path']} -> HTTP {r['status']}",
              warn=name not in REQUIRED, feature="I.logs" if name.startswith("logs") else "")

    def js(name):
        r = results.get(name) or {}
        return r.get("json") if r.get("status") == 200 else None

    snap = report["snapshot"]
    state = js("state")
    if isinstance(state, dict):
        speaker = state.get("speaker") or {}
        settings = state.get("settings") or {}
        standalone = state.get("standalone") or {}
        model = speaker.get("model_id") or speaker.get("model")
        snap["identity"] = {"version": state.get("version"), "model": speaker.get("model"),
                            "model_id": speaker.get("model_id"),
                            "uptime_s": speaker.get("uptime_s"),
                            "local_domain": speaker.get("local_domain"),
                            "panel_port": speaker.get("panel_port")}
        check("state_version_matches", state.get("version") == version,
              f"state.version={state.get('version')} healthz.version={version}", feature="I.update")
        check("model_known", bool(model) and model != "unknown", f"model={speaker.get('model')} id={speaker.get('model_id')}")
        check("settings_present", isinstance(settings, dict) and len(settings) > 10,
              f"{len(settings) if isinstance(settings, dict) else 0} keys in state.settings", feature="I.settings")
        snap["settings"] = sanitize(settings, secrets)
        mic_ok = speaker.get("mic") is True and speaker.get("muted") is not True
        check("mic_online", speaker.get("mic") is True,
              f"mic={speaker.get('mic')} why={speaker.get('mic_why') or '-'} muted={speaker.get('muted')}", feature="A.wake")
        check("mic_not_muted", speaker.get("muted") is False,
              f"muted={speaker.get('muted')} (микрофон выключен кнопкой — голосом колонку не разбудить)"
              if speaker.get("muted") else "muted=False", warn=True, feature="A.wake")
        snap["speaker"] = sanitize(pick(speaker, "mic", "mic_why", "muted", "talking", "busy", "volume",
                                        "volume_pct", "leds", "battery_percent", "mics", "wake_model",
                                        "music_lighting", "display_animation", "clock_display"), secrets)
        snap["standalone"] = sanitize(standalone, secrets)
        check("standalone_mode", isinstance(standalone, dict) and bool(standalone),
              f"vqe_socket={standalone.get('vqe_socket')} alice_running={standalone.get('alice_running')} "
              f"reboot_required={standalone.get('reboot_required')} vqe_fallback_raw={standalone.get('vqe_fallback_raw')}",
              warn=True, feature="A.wake")
        if standalone.get("reboot_required") is True:
            check("no_reboot_required", False, "standalone.reboot_required=true", warn=True)

        # Assistants / profiles
        profiles = state.get("profiles")
        active = state.get("active")
        plist = profiles if isinstance(profiles, list) else (
            list(profiles.values()) if isinstance(profiles, dict) else [])
        ids = [p.get("id") for p in plist if isinstance(p, dict)]
        names = [p.get("name") for p in plist if isinstance(p, dict)]
        snap["assistants"] = {"active": active, "last_profile": state.get("last_profile"),
                              "count": len(plist),
                              "profiles": [sanitize(pick(p, "id", "name", "engine", "backend", "live_model",
                                                         "llm_model", "backend_model", "voice"), secrets)
                                           for p in plist if isinstance(p, dict)]}
        check("assistants", len(plist) > 0 and (active in ids or active in names or bool(active)),
              f"active={active} profiles={len(plist)}: {', '.join(str(n) for n in names)}", feature="B.profiles")
        keys = state.get("keys")
        if isinstance(keys, dict):
            snap["keys_configured"] = {k: bool(v) for k, v in keys.items()}

        # VPN
        vless = state.get("vless") if isinstance(state.get("vless"), dict) else {}
        subs = state.get("vpn_subscriptions") if isinstance(state.get("vpn_subscriptions"), list) else []
        vpn_map = state.get("vpn") if isinstance(state.get("vpn"), dict) else {}
        snap["vpn"] = {
            "link": sanitize(pick(vless, "set", "name", "host", "port", "network", "security", "sni",
                                  "error", "plugin_removed", "tcp_tunnel_health", "handshake", "protocol"), secrets),
            "services_via_vpn": sorted(k for k, v in vpn_map.items() if v is True),
            "auto_switch": state.get("vpn_auto_switch"),
            "subscriptions": [sanitize(pick(s, "id", "name", "count", "nodes", "active", "manual", "error",
                                            "updated_at", "supported", "network", "security"), secrets)
                              for s in subs if isinstance(s, dict)],
            "vpn_plugins": sanitize(state.get("vpn_plugins"), secrets),
        }
        for s in snap["vpn"]["subscriptions"]:
            if isinstance(s.get("nodes"), list):
                s["nodes"] = [{k: v for k, v in n.items() if k in ("name", "active", "network", "security", "supported")}
                              if isinstance(n, dict) else "[node]" for n in s["nodes"]]
        vpn_err = vless.get("error")
        check("vpn_status", isinstance(state.get("vless"), dict),
              f"link_set={vless.get('set')} name={vless.get('name')} error={vpn_err or '-'} "
              f"subscriptions={len(subs)} auto_switch={state.get('vpn_auto_switch')} "
              f"via_vpn={','.join(snap['vpn']['services_via_vpn']) or '-'}",
              warn=bool(vpn_err), feature="G.vpn")
        if vpn_err:
            checks[-1]["status"] = "warn"

        # Plugins (state summary)
        plugs = state.get("plugins") if isinstance(state.get("plugins"), dict) else {}
        snap["plugins_state"] = sanitize(plugs, secrets)
        # Smart home summary from state
        ha = state.get("home_assistant") if isinstance(state.get("home_assistant"), dict) else {}
        snap["smart_home_state"] = {
            "home_assistant": {"configured": ha.get("configured"), "insecure_tls": ha.get("insecure_tls")},
            "home_plugin": sanitize(state.get("home_plugin"), secrets),
            "xiaomi_keys": sorted((state.get("xiaomi") or {}).keys()) if isinstance(state.get("xiaomi"), dict) else None,
            "smartlife_keys": sorted((state.get("smartlife") or {}).keys()) if isinstance(state.get("smartlife"), dict) else None,
            "home_via": settings.get("home_via") if isinstance(settings, dict) else None,
        }
        snap["security"] = sanitize(state.get("security"), secrets)
        snap["dns"] = sanitize(state.get("dns"), secrets)

    plugins = js("plugins")
    if isinstance(plugins, dict) and isinstance(plugins.get("installed"), list):
        items = [p for p in plugins["installed"] if isinstance(p, dict)]
        snap["plugins"] = [sanitize(pick(p, "id", "name", "version", "enabled", "kind", "community",
                                         "official", "builtin", "running", "error", "update_available",
                                         "latest_version", "auto_update"), secrets) for p in items]
        snap["plugins_modules"] = sanitize(plugins.get("modules"), secrets)
        enabled = [p.get("id") for p in items if p.get("enabled")]
        errored = [p.get("id") for p in items if p.get("error")]
        vers = ", ".join(f"{p.get('id')}@{p.get('version')}" for p in items)
        check("plugins", len(items) > 0, f"installed={len(items)} enabled={len(enabled)} errors={','.join(map(str, errored)) or '-'}; {vers}",
              warn=bool(errored), feature="I.plugins")
        if errored:
            checks[-1]["status"] = "warn"
    elif plugins is not None:
        check("plugins", False, "unexpected /api/plugins shape", warn=True, feature="I.plugins")

    music = js("music")
    if music is not None:
        if isinstance(music, dict):
            snap["music"] = sanitize({k: v for k, v in music.items()
                                      if not isinstance(v, (list, dict))}, secrets)
            snap["music"]["list_sizes"] = {k: len(v) for k, v in music.items() if isinstance(v, list)}
        else:
            snap["music"] = {"type": type(music).__name__}
        detail = ""
        if isinstance(music, dict):
            detail = " ".join(f"{k}={music.get(k)}" for k in ("playing", "paused", "source", "provider", "state") if k in music)
        check("player", True, detail or "music state read", feature="C.music")

    bt = js("bluetooth")
    if bt is not None:
        snap["bluetooth"] = sanitize(bt, secrets)
        check("bluetooth", True, " ".join(f"{k}={bt.get(k)}" for k in ("supported", "powered", "mode", "connected")
                                          if isinstance(bt, dict) and k in bt and not isinstance(bt.get(k), (list, dict))) or "bluetooth state read",
              feature="C.bluetooth")

    for name, feat in (("speaker_group", "C.multiroom"), ("speaker_house", "C.multiroom")):
        v = js(name)
        if v is not None:
            snap[name] = sanitize(v, secrets)
    grp = js("speaker_group")
    if isinstance(grp, dict):
        check("multiroom", True, " ".join(f"{k}={grp.get(k)}" for k in ("stereo_side", "is_follower", "role", "enabled")
                                         if k in grp) or "group state read", feature="C.multiroom")

    home = js("home")
    ha = js("home_assistant")
    if isinstance(home, dict) or isinstance(ha, dict):
        zb = home.get("zigbee") if isinstance(home, dict) and isinstance(home.get("zigbee"), dict) else {}
        devs = home.get("devices") if isinstance(home, dict) and isinstance(home.get("devices"), list) else []
        check("smart_home", True, f"zigbee available={zb.get('available')} running={zb.get('running')} devices={len(devs)} "
              f"home_assistant_configured={ha.get('configured') if isinstance(ha, dict) else '?'}", feature="F.home")

    timers = js("timers")
    if timers is not None:
        snap["timers"] = sanitize(timers, secrets)
        if isinstance(timers, dict):
            items = timers.get("items") if isinstance(timers.get("items"), list) else []
            delayed = timers.get("delayed") if isinstance(timers.get("delayed"), list) else []
            sw = timers.get("stopwatch") if isinstance(timers.get("stopwatch"), dict) else {}
            check("timers", isinstance(timers.get("items"), list),
                  f"timers={len(items)} delayed={len(delayed)} ringing={timers.get('ringing') is not None} "
                  f"stopwatch_running={sw.get('running')}", feature="D.timers")
        else:
            check("timers", False, "unexpected /api/timers shape", warn=True, feature="D.timers")

    for name in ("stats", "journal", "update", "wifi", "home", "home_assistant", "ha_status", "hw_vqe",
                 "train_wake_profiles", "people", "logs_hardware"):
        v = js(name)
        if v is None:
            r = results.get(name)
            if r and r.get("status") == 200:
                snap[name] = {"text_bytes": len(r["text"])}
            continue
        if name == "journal" and isinstance(v, dict):
            # conversation texts are personal; keep only structure and counters
            snap[name] = {k: (len(x) if isinstance(x, list) else sanitize(x, secrets))
                          for k, x in v.items() if not isinstance(x, str) or k in ("phase", "state")}
            snap[name]["_note"] = "lists replaced by their length; conversation text not stored"
        elif name == "people":
            snap[name] = {"count": len(v) if isinstance(v, list) else
                          (len(v.get("people", [])) if isinstance(v, dict) and isinstance(v.get("people"), list) else None)}
        else:
            snap[name] = sanitize(v, secrets)
    stats = js("stats")
    if isinstance(stats, dict) and isinstance(stats.get("points"), list) and stats["points"]:
        last = stats["points"][-1]
        snap["stats_last"] = sanitize(last, secrets)
        snap["stats"] = {"points": len(stats["points"])}
        check("system_metrics", True, " ".join(f"{k}={round(last[k], 1) if isinstance(last.get(k), float) else last.get(k)}"
                                              for k in ("cpu", "temp", "mem", "wifi", "disk", "load") if k in last),
              feature="I.logs")
    hw = js("logs_hardware")
    if isinstance(hw, dict):
        vqe = hw.get("vqe") if isinstance(hw.get("vqe"), dict) else {}
        if vqe:
            check("audio_pipeline", vqe.get("available") is True and not vqe.get("fallback_raw"),
                  f"vqe available={vqe.get('available')} preset={vqe.get('preset')} degraded={vqe.get('degraded')} "
                  f"fallback_raw={vqe.get('fallback_raw')} xruns={vqe.get('xruns')} mic_health={vqe.get('mic_health')}",
                  warn=True, feature="A.wake")
    upd = js("update")
    if isinstance(upd, dict):
        stable = upd.get("stable") if isinstance(upd.get("stable"), dict) else {}
        st = stable.get("state") if isinstance(stable.get("state"), dict) else {}
        tx = stable.get("transaction") if isinstance(stable.get("transaction"), dict) else {}
        detail = " ".join(f"{k}={upd.get(k)}" for k in ("version", "auto", "available") if k in upd)
        if stable:
            detail += (f" family_stable={stable.get('enabled')} release_id={st.get('installed_release_id')} "
                       f"phase={tx.get('phase')} crashes={tx.get('crashes')} can_rollback={stable.get('can_rollback')} "
                       f"supervisor_ready={stable.get('supervisor_ready')} quarantined={len(st.get('quarantined') or [])}")
        bad_stable = bool(stable) and (tx.get("phase") not in (None, "committed") or (tx.get("crashes") or 0) > 0
                                      or stable.get("supervisor_ready") is False)
        check("update_status", not bad_stable, detail, warn=True, feature="I.update")

    # Logs: store sanitized tails separately.
    for name in ("logs_jarvis", "logs_alice", "logs_media"):
        r = results.get(name)
        if r and r.get("status") == 200:
            text = r["text"]
            if r["json"] is not None:
                j = r["json"]
                if isinstance(j, dict):
                    for k in ("lines", "log", "text", "items"):
                        if k in j:
                            j = j[k]
                            break
                text = "\n".join(map(str, j)) if isinstance(j, list) else (j if isinstance(j, str) else json.dumps(j, ensure_ascii=False))
            (out / f"{name}.txt").write_text(redact_text(text, secrets), encoding="utf-8")
    rep = results.get("logs_report")
    if rep and rep.get("status") == 200:
        text = rep["text"]
        if rep["json"] is not None and isinstance(rep["json"], dict):
            text = rep["json"].get("report") or rep["json"].get("text") or json.dumps(rep["json"], ensure_ascii=False, indent=1)
        text = redact_text(text, secrets)
        (out / "logs_report.txt").write_text(text, encoding="utf-8")
        check("diagnostic_report", len(text) > 200, f"{len(text)} chars saved to logs_report.txt", feature="I.logs")

    # Re-read healthz: instance must not have changed during the check (no crash/restart).
    st, _, body = panel._open("/healthz", timeout=4)
    try:
        after = json.loads(body)
    except ValueError:
        after = {}
    snap["healthz_after"] = after
    check("no_restart_during_check", after.get("instance_id") == health.get("instance_id"),
          f"instance_id before={health.get('instance_id')} after={after.get('instance_id')}", feature="D.watchdog")

    failed = any(c["status"] == "fail" for c in checks)
    return finish(report, out, 1 if failed else 0, secrets)


def finish(report, out, code, secrets=()):
    report["finished_at"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    counts = {s: sum(1 for c in report["checks"] if c["status"] == s) for s in ("pass", "warn", "fail")}
    report["counts"] = counts
    report["result"] = "fail" if counts["fail"] else "pass"
    report = sanitize(report, secrets)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [f"YaJarvis smoke (read-only) {report['host']} {report['started_at']}: {report['result'].upper()} "
             f"pass={counts['pass']} warn={counts['warn']} fail={counts['fail']}"]
    for c in report["checks"]:
        lines.append(f"  [{c['status'].upper():4}] {c['id']}: {c['detail']}")
    (out / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"evidence: {out}")
    return code


if __name__ == "__main__":
    sys.exit(main())
