#!/usr/bin/env python3
"""Read-only fetch of a YaJarvis speaker's live logs and diagnostic report.

Usage:
  scripts/verify/fetch-logs.sh <host[:port]> [--out DIR] [--lines N] [--src jarvis|alice|media|all]

Reads (GET only, after POST /api/login which opens a session and changes nothing):
  /healthz, /api/logs?src=...&n=N, /api/logs/hardware, /api/logs/report
The panel password comes from the macOS Keychain (service YaJarvis-Midi, account panel)
and is never printed. Output is additionally scrubbed for secret-looking strings.
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from smoke import find_panel, login_with_keychain, redact_text, sanitize  # noqa: E402


def body_text(r):
    if r["json"] is None:
        return r["text"]
    j = r["json"]
    if isinstance(j, dict):
        for k in ("report", "lines", "log", "text", "items"):
            if k in j:
                j = j[k]
                break
    if isinstance(j, list):
        return "\n".join(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False) for x in j)
    if isinstance(j, str):
        return j
    return json.dumps(sanitize(j), ensure_ascii=False, indent=1)


def main():
    ap = argparse.ArgumentParser(description="Read-only YaJarvis log fetch")
    ap.add_argument("host")
    ap.add_argument("--out")
    ap.add_argument("--lines", type=int, default=2000)
    ap.add_argument("--src", default="all", choices=["jarvis", "alice", "media", "all"])
    ap.add_argument("--keychain-service", default=None)
    args = ap.parse_args()
    n = max(1, min(args.lines, 2000))
    stamp = dt.datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    out = Path(args.out or f"verify-evidence/logs-{stamp}")
    out.mkdir(parents=True, exist_ok=True)

    panel, health = find_panel(args.host)
    if panel is None:
        print(f"Панель недоступна: {args.host}", file=sys.stderr)
        return 1
    ok, svc, secrets, attempts = login_with_keychain(panel, args.host, args.keychain_service)
    status = attempts[-1]["http"] if attempts else None
    if not ok:
        print(f"Вход не выполнен: HTTP {status}", file=sys.stderr)
        return 1

    import smoke
    meta = {"read_only": True, "host": args.host, "base_url": panel.base,
            "fetched_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "healthz": health, "login_service": svc, "files": {}}
    srcs = ["jarvis", "alice", "media"] if args.src == "all" else [args.src]
    failed = False
    for src in srcs:
        smoke.READ_ENDPOINTS["_logs"] = f"/api/logs?src={src}&n={n}"
        r = panel.get("_logs")
        text = redact_text(body_text(r), secrets)
        (out / f"logs_{src}.txt").write_text(text, encoding="utf-8")
        meta["files"][f"logs_{src}.txt"] = {"status": r["status"], "lines": text.count("\n") + 1}
        failed |= r["status"] != 200
    for name, fname in (("logs_hardware", "logs_hardware.json"), ("logs_report", "logs_report.txt")):
        r = panel.get(name)
        if name == "logs_hardware" and r["json"] is not None:
            text = json.dumps(sanitize(r["json"], secrets), ensure_ascii=False, indent=1)
        else:
            text = redact_text(body_text(r), secrets)
        (out / fname).write_text(text, encoding="utf-8")
        meta["files"][fname] = {"status": r["status"], "bytes": len(text.encode())}
        failed |= r["status"] != 200
    (out / "fetch-logs.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for f, m in meta["files"].items():
        print(f"{f}: HTTP {m['status']}")
    print(f"version={health.get('version')} evidence: {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
