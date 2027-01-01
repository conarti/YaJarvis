#!/usr/bin/env python3
"""Check: after a wake with no command, background speech must not hold the conversation open.

Scenario on the Mini only:
  wake word (hit-01), no command, then continuous background speech (TV/podcast)
  that is not addressed to the speaker. The conversation must close no later than
  --limit seconds after «разговор готов».

Exit codes:
  0  conversation closed within the limit
  1  conversation lasted longer than the limit (bug reproduced), or was still open
     at the end of the background plus --tail seconds and had to be stopped
  2  setup problem (wrong host, no wake, no ready line, login failed)

The background WAV is private and lives under scripts/verify/voice-set/, which is gitignored.
"""
import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import smoke  # noqa: E402

MINI = "192.168.1.47"
DATA = "/data/opt/jarvisd"
TS = re.compile(r"^(20[0-9]{2}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}) ")
END_MARKERS = (
    "разговор: тишина",
    "разговор прерван",
    "разговор: нет ответа",
    "разговор: остановлен",
    "разговор: команда выполнена",
    "разговор: один ответ",
    "люди говорят между собой",
    "— молчу",
    "- молчу",
    "ложное срабатывание",
)


def parse_ts(line):
    m = TS.match(line)
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=MINI)
    ap.add_argument("--flag-value", default="mix", help="content written to the injection flag file")
    ap.add_argument("--flag-path", default=f"{DATA}/debug_wav_inject")
    ap.add_argument("--spool", default=f"{DATA}/wav-inject")
    ap.add_argument("--wake", default=str(HERE / "voice-set/kws/hit/hit-01.wav"))
    ap.add_argument("--background", default=str(HERE / "voice-set/background/sherlock-60s.wav"))
    ap.add_argument("--background-s", type=float, default=60.0)
    ap.add_argument("--tail-s", type=float, default=10.0)
    ap.add_argument("--limit", type=float, default=35.0)
    ap.add_argument("--volume", type=int, default=15)
    ap.add_argument("--out", default=None, help="directory for the log slice and result json")
    ap.add_argument("--keychain-service", default="YaJarvis-Midi")
    args = ap.parse_args()

    if args.host != MINI:
        print(f"refusing host {args.host}: only the Mini {MINI} may be tested", file=sys.stderr)
        return 2
    if args.volume > 20:
        print("volume must be <= 20", file=sys.stderr)
        return 2

    out = Path(args.out) if args.out else Path.cwd()
    out.mkdir(parents=True, exist_ok=True)
    ssh = ["ssh", "-p", "2222", "-o", "BatchMode=yes", f"root@{args.host}"]

    def sh(cmd):
        return subprocess.run(ssh + [cmd], capture_output=True, text=True, timeout=30)

    def put(local, name):
        with open(local, "rb") as f:
            subprocess.run(ssh + [f"cat > {args.spool}/{name}.part"], stdin=f, check=True, timeout=60)
        sh(f"mv {args.spool}/{name}.part {args.spool}/{name}.wav")

    panel, health = smoke.find_panel(args.host)
    if panel is None:
        print("panel unavailable", file=sys.stderr)
        return 2
    ok, *_ = smoke.login_with_keychain(panel, args.host, args.keychain_service)
    if not ok:
        print("login failed", file=sys.stderr)
        return 2

    def post(path, body):
        return panel._open(path, data=json.dumps(body).encode(), method="POST")

    def state():
        st, _, b = panel._open("/api/state", method="GET")
        return json.loads(b)

    def lines():
        st, _, b = panel._open("/api/logs?src=jarvis&n=2000", method="GET")
        return json.loads(b)["lines"]

    def journal():
        st, _, b = panel._open("/api/journal", method="GET")
        return json.loads(b).get("items", [])

    orig_vol = (state().get("speaker") or {}).get("volume_pct")
    mark = dt.datetime.now().strftime("%Y/%m/%d %H:%M:%S")
    print(f"version={health.get('version')} mark={mark} orig_volume={orig_vol}")
    woke = False
    forced_stop = False
    try:
        post("/api/speaker/volume", {"percent": args.volume})
        sh(f"mkdir -p {args.spool} && rm -f {args.spool}/* && printf '%s\n' '{args.flag_value}' > {args.flag_path}")
        time.sleep(2.0)
        put(args.wake, "01-wake")
        t0 = time.time()
        while time.time() < t0 + 15:
            if any("активация (слово" in l and TS.match(l) and l[:19] >= mark for l in lines()):
                woke = True
                break
            time.sleep(0.3)
        if not woke:
            print("NO_WAKE within 15 s")
        else:
            print("wake", dt.datetime.now().strftime("%H:%M:%S"))
            put(args.background, "02-bg")
            print("background uploaded", dt.datetime.now().strftime("%H:%M:%S"))
            deadline = time.time() + args.background_s + args.tail_s
            while time.time() < deadline:
                time.sleep(2.0)
            talking = (state().get("speaker") or {}).get("talking")
            print("talking at end of observation:", talking)
            if talking:
                post("/api/stop", {})
                forced_stop = True
                print("still open: stopped with /api/stop")
                time.sleep(2.0)
    finally:
        sh(f"rm -rf {args.flag_path} {args.spool} {DATA}/wav-inject-dump-*.wav")
        time.sleep(1.5)
        if orig_vol is not None:
            post("/api/speaker/volume", {"percent": int(orig_vol)})

    raw = lines()
    sliced = []
    cur = None
    for l in raw:
        t = parse_ts(l)
        if t:
            cur = l[:19]
        if cur is not None and cur >= mark:
            sliced.append(l)
    (out / "log-slice.txt").write_text(chr(10).join(sliced) + chr(10), encoding="utf-8")

    ready_at = None
    end_at = None
    end_line = ""
    last = None
    voices = 0
    barges = 0
    bg_start = None
    bg_end = None
    for l in sliced:
        t = parse_ts(l)
        if t:
            last = t
        if ready_at is None and "разговор готов" in l:
            ready_at = last
            continue
        if ready_at is None:
            continue
        if "НАЧАЛО (mix) 02-bg" in l or "НАЧАЛО 02-bg" in l:
            bg_start = last
        if "КОНЕЦ (mix) 02-bg" in l or "КОНЕЦ 02-bg" in l:
            bg_end = last
        if "отвечаю голосом" in l or "отвечаю шёпотом" in l or "первый голос" in l:
            voices += 1
        if "голос поверх ответа" in l:
            barges += 1
        if end_at is None and any(m in l for m in END_MARKERS):
            end_at = last
            end_line = l
        if "активация (слово" in l and last and ready_at and last > ready_at:
            break

    items = journal()
    (out / "journal.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    since = dt.datetime.strptime(mark, "%Y/%m/%d %H:%M:%S").timestamp()
    turns = [it for it in items if float(it.get("ts") or 0) >= since - 2]
    transcripts = [it for it in turns if (it.get("text") or "").strip()]
    replies = [it for it in turns if (it.get("answer") or "").strip()]

    result = {
        "version": health.get("version"),
        "woke": woke,
        "ready": ready_at.isoformat(sep=" ") if ready_at else None,
        "end": end_at.isoformat(sep=" ") if end_at else None,
        "end_line": end_line,
        "forced_stop": forced_stop,
        "background_start": bg_start.isoformat(sep=" ") if bg_start else None,
        "background_end": bg_end.isoformat(sep=" ") if bg_end else None,
        "voice_log_lines": voices,
        "barge_lines": barges,
        "journal_turns": len(turns),
        "transcripts": len(transcripts),
        "replies": len(replies),
        "limit_s": args.limit,
    }
    if not woke or ready_at is None:
        result["verdict"] = "SETUP"
        code = 2
    else:
        if end_at is not None and not forced_stop:
            dur = (end_at - ready_at).total_seconds()
            result["duration_s"] = dur
            result["closed_by_itself"] = True
        else:
            # Still open, or closed only by our stop. Measure to the stop/end line if present,
            # otherwise to the last timestamp in the slice.
            stop_at = end_at or last
            dur = (stop_at - ready_at).total_seconds() if stop_at else None
            result["duration_s"] = dur
            result["closed_by_itself"] = False
        if result["closed_by_itself"] and dur is not None and dur <= args.limit:
            result["verdict"] = "PASS"
            code = 0
        else:
            result["verdict"] = "FAIL"
            code = 1
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    print(f"VERDICT {result['verdict']} exit={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
