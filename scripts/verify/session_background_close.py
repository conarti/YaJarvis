#!/usr/bin/env python3
"""Check: background speech must not hold a conversation open.

Scenario on the Mini only:
  variant a: wake word (hit-01), then background speech uploaded after the wake.
  variant b: background speech already playing, with the wake word mixed into it
             (one WAV, no pause between background and wake).

Criterion (CEO): the conversation must close no later than --limit seconds
(default 35) after the LAST model reply. The reference point is the end of the
last reply audio when the log shows it (AEC ref_rms falling back to 0 after the
last «отвечаю голосом» / «первый голос»); otherwise the last reply-start line.
If there was no model reply at all, the reference point is «разговор готов».

Exit codes:
  0  conversation closed by itself within the limit
  1  conversation lasted longer than the limit, or was still open at the end of
     the observation and had to be stopped
  2  setup problem (wrong host, no wake, no ready line, login failed)

The background WAVs are private and live under scripts/verify/voice-set/, which is gitignored.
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
REF_RMS = re.compile(r"ref_rms=([0-9]+)")
END_MARKERS = (
    "разговор: тишина",
    "разговор прерван",
    "разговор: нет ответа",
    "без ответа модели",
    "разговор: остановлен",
    "разговор: команда выполнена",
    "разговор: один ответ",
    "люди говорят между собой",
    "— молчу",
    "- молчу",
    "ложное срабатывание",
)
REPLY_MARKERS = (
    "отвечаю голосом",
    "отвечаю шёпотом",
    "первый голос",
)


def parse_ts(line):
    m = TS.match(line)
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S")


def fmt(t):
    return t.isoformat(sep=" ") if t else None


def slice_from(raw, mark):
    sliced = []
    cur = None
    for l in raw:
        t = parse_ts(l)
        if t:
            cur = l[:19]
        if cur is not None and (mark is None or cur >= mark):
            sliced.append(l)
    return sliced


def analyze(sliced, journal_items, limit, forced_stop, variant, version, woke):
    ready_at = None
    end_at = None
    end_line = ""
    last = None
    reply_starts = []
    aec = []  # (time, ref_rms)
    bg_events = []
    for l in sliced:
        t = parse_ts(l)
        if t:
            last = t
        if "НАЧАЛО" in l and "wav-inject" in l:
            bg_events.append(("start", fmt(last), l.strip()))
        if "КОНЕЦ" in l and "wav-inject" in l:
            bg_events.append(("end", fmt(last), l.strip()))
        m = REF_RMS.search(l)
        if m and last:
            aec.append((last, int(m.group(1))))
        if ready_at is None and "разговор готов" in l:
            ready_at = last
            continue
        if ready_at is None:
            continue
        if any(k in l for k in REPLY_MARKERS):
            reply_starts.append(last)
        if end_at is None and any(k in l for k in END_MARKERS):
            end_at = last
            end_line = l
        if "активация (слово" in l and last and ready_at and last > ready_at:
            break

    journal_replies = []
    journal_texts = []
    for it in journal_items or []:
        text = (it.get("text") or "").strip()
        answer = (it.get("answer") or "").strip()
        if text:
            journal_texts.append(text)
        if answer:
            journal_replies.append(answer)

    had_reply = bool(reply_starts) or bool(journal_replies)
    ref_at = None
    ref_kind = None
    reply_start = reply_starts[-1] if reply_starts else None
    reply_end = None
    if had_reply and reply_start is not None:
        # End of reply audio: last AEC second with playback energy after the reply started,
        # before the reference stays at 0. If the next AEC line is 0, that second is the end.
        seen_energy = False
        last_energy = None
        for t, rms in aec:
            if t < reply_start:
                continue
            if end_at is not None and t > end_at:
                break
            if rms > 0:
                seen_energy = True
                last_energy = t
            elif seen_energy:
                break
        if last_energy is not None:
            reply_end = last_energy
            ref_at = reply_end
            ref_kind = "end of last reply audio (last AEC second with ref_rms>0 after the reply)"
        else:
            ref_at = reply_start
            ref_kind = "last model reply start («отвечаю голосом» / «первый голос»)"
    elif had_reply:
        ref_at = ready_at
        ref_kind = "journal has a reply but the log has no reply line; fell back to «разговор готов»"
    else:
        ref_at = ready_at
        ref_kind = "«разговор готов» (no model reply)"

    closed_by_itself = end_at is not None and not forced_stop
    stop_at = end_at or last
    duration = None
    if ref_at is not None and stop_at is not None:
        duration = (stop_at - ref_at).total_seconds()

    no_reply_to_wake = (not had_reply) and ready_at is not None
    result = {
        "version": version,
        "variant": variant,
        "woke": woke,
        "ready": fmt(ready_at),
        "reply_starts": [fmt(t) for t in reply_starts],
        "last_reply_start": fmt(reply_start),
        "last_reply_audio_end": fmt(reply_end),
        "reference": fmt(ref_at),
        "reference_kind": ref_kind,
        "end": fmt(end_at),
        "end_line": end_line,
        "forced_stop": forced_stop,
        "closed_by_itself": closed_by_itself,
        "duration_from_reference_s": duration,
        "limit_s": limit,
        "had_model_reply": had_reply,
        "no_reply_to_wake": no_reply_to_wake,
        "journal_texts": journal_texts,
        "journal_answers": journal_replies,
        "inject_events": bg_events,
    }
    if not woke or ready_at is None or ref_at is None:
        result["verdict"] = "SETUP"
        code = 2
    elif closed_by_itself and duration is not None and duration <= limit:
        result["verdict"] = "PASS"
        code = 0
    else:
        result["verdict"] = "FAIL"
        code = 1
    return result, code


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=MINI)
    ap.add_argument("--variant", choices=("a", "b"), default="a",
                    help="a: background after the wake; b: background already playing, wake mixed in, no pause")
    ap.add_argument("--flag-value", default="mix", help="content written to the injection flag file")
    ap.add_argument("--flag-path", default=f"{DATA}/debug_wav_inject")
    ap.add_argument("--spool", default=f"{DATA}/wav-inject")
    ap.add_argument("--wake", default=str(HERE / "voice-set/kws/hit/hit-01.wav"))
    ap.add_argument("--background", default=str(HERE / "voice-set/background/sherlock-60s.wav"))
    ap.add_argument("--mixed", default=str(HERE / "voice-set/background/wake-then-sherlock.wav"),
                    help="variant b: background with the wake word mixed in")
    ap.add_argument("--background-s", type=float, default=60.0)
    ap.add_argument("--tail-s", type=float, default=10.0)
    ap.add_argument("--limit", type=float, default=35.0,
                    help="seconds after the reference point within which the conversation must close")
    ap.add_argument("--volume", type=int, default=15)
    ap.add_argument("--out", default=None, help="directory for the log slice and result json")
    ap.add_argument("--keychain-service", default="YaJarvis-Midi")
    ap.add_argument("--analyze-log", default=None, help="offline: judge a saved log slice, do not touch the speaker")
    ap.add_argument("--analyze-journal", default=None, help="offline: journal json saved with the log")
    ap.add_argument("--forced-stop", action="store_true", help="offline: the saved run was stopped by /api/stop")
    args = ap.parse_args()

    out = Path(args.out) if args.out else Path.cwd()
    out.mkdir(parents=True, exist_ok=True)

    if args.analyze_log:
        raw = Path(args.analyze_log).read_text(encoding="utf-8").splitlines()
        items = []
        if args.analyze_journal:
            items = json.loads(Path(args.analyze_journal).read_text(encoding="utf-8"))
            if isinstance(items, dict):
                items = items.get("items", [])
        woke = any("активация (слово" in l for l in raw)
        version = None
        result, code = analyze(raw, items, args.limit, args.forced_stop, args.variant, version, woke)
        result["source_log"] = str(args.analyze_log)
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        print(f"reference: {result['reference']} ({result['reference_kind']})")
        print(f"VERDICT {result['verdict']} exit={code}")
        return code

    if args.host != MINI:
        print(f"refusing host {args.host}: only the Mini {MINI} may be tested", file=sys.stderr)
        return 2
    if args.volume > 20:
        print("volume must be <= 20", file=sys.stderr)
        return 2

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
    print(f"version={health.get('version')} variant={args.variant} mark={mark} orig_volume={orig_vol} limit={args.limit}")
    woke = False
    forced_stop = False
    try:
        post("/api/speaker/volume", {"percent": args.volume})
        sh(f"mkdir -p {args.spool} && rm -f {args.spool}/* && printf '%s\\n' '{args.flag_value}' > {args.flag_path}")
        time.sleep(2.0)
        if args.variant == "a":
            put(args.wake, "01-wake")
        else:
            put(args.mixed, "01-mixed")
            print("mixed background+wake uploaded", dt.datetime.now().strftime("%H:%M:%S"))
        t0 = time.time()
        while time.time() < t0 + 20:
            if any("активация (слово" in l and TS.match(l) and l[:19] >= mark for l in lines()):
                woke = True
                break
            time.sleep(0.3)
        if not woke:
            print("NO_WAKE within 20 s")
        else:
            print("wake", dt.datetime.now().strftime("%H:%M:%S"))
            if args.variant == "a":
                put(args.background, "02-bg")
                print("background uploaded", dt.datetime.now().strftime("%H:%M:%S"))
                deadline = time.time() + args.background_s + args.tail_s
            else:
                # The mixed file is already playing. Wait out the rest of it plus the tail.
                deadline = t0 + args.background_s + args.tail_s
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

    sliced = slice_from(lines(), mark)
    (out / "log-slice.txt").write_text(chr(10).join(sliced) + chr(10), encoding="utf-8")
    items = journal()
    (out / "journal.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    since = dt.datetime.strptime(mark, "%Y/%m/%d %H:%M:%S").timestamp()
    turns = [it for it in items if float(it.get("ts") or 0) >= since - 2]
    result, code = analyze(sliced, turns, args.limit, forced_stop, args.variant, health.get("version"), woke)
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    print(f"reference: {result['reference']} ({result['reference_kind']})")
    print(f"VERDICT {result['verdict']} exit={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
