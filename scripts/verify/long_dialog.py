#!/usr/bin/env python3
"""Check: a normal long dialogue on the Mini stays open for a follow-up.

No background speech.
  hit-01 -> short request «Сколько будет два плюс два?» -> reply
  -> 10 s after that reply, a second request WITHOUT a wake word: «А три плюс три?»
  -> there must be a second reply.

FAIL if the conversation closed before the second request, or there is no second reply.
Mini only. Exit 0 PASS, 1 FAIL, 2 setup problem.

Command WAVs are local and live under scripts/verify/voice-set/, which is gitignored.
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
REPLY_MARKERS = ("отвечаю голосом", "отвечаю шёпотом", "первый голос")


def parse_ts(line):
    m = TS.match(line)
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S")


def fmt(t):
    return t.isoformat(sep=" ") if t else None


def annotated(raw, mark):
    out = []
    cur = None
    for l in raw:
        t = parse_ts(l)
        if t:
            cur = t
        if cur is not None and (mark is None or cur.strftime("%Y/%m/%d %H:%M:%S") >= mark):
            out.append((cur, l))
    return out


def reply_audio_end(ann, start):
    seen = False
    last_energy = None
    for t, l in ann:
        if t < start:
            continue
        m = REF_RMS.search(l)
        if not m:
            continue
        rms = int(m.group(1))
        if rms > 0:
            seen = True
            last_energy = t
        elif seen:
            break
    return last_energy or start


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=MINI)
    ap.add_argument("--flag-value", default="mix")
    ap.add_argument("--flag-path", default=f"{DATA}/debug_wav_inject")
    ap.add_argument("--spool", default=f"{DATA}/wav-inject")
    ap.add_argument("--wake", default=str(HERE / "voice-set/kws/hit/hit-01.wav"))
    ap.add_argument("--cmd1", default=str(HERE / "voice-set/commands/cmd-2plus2.wav"))
    ap.add_argument("--cmd2", default=str(HERE / "voice-set/commands/cmd-3plus3.wav"))
    ap.add_argument("--gap-s", type=float, default=None,
                    help="pause after the first reply before the second request; default follow_up_s - 2 read from /api/state (CEO criterion)")
    ap.add_argument("--volume", type=int, default=15)
    ap.add_argument("--out", default=None)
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

    if args.gap_s is None:
        fu = float(state().get("settings", {}).get("follow_up_s", 0) or 0)
        if fu <= 2:
            print(f"follow_up_s={fu} too small for the follow_up_s-2 criterion", file=sys.stderr)
            return 2
        args.gap_s = fu - 2
        print(f"gap_s = follow_up_s({fu}) - 2 = {args.gap_s}")

    def lines():
        st, _, b = panel._open("/api/logs?src=jarvis&n=2000", method="GET")
        return json.loads(b)["lines"]

    def journal():
        st, _, b = panel._open("/api/journal", method="GET")
        return json.loads(b).get("items", [])

    def talking():
        return bool((state().get("speaker") or {}).get("talking"))

    orig_vol = (state().get("speaker") or {}).get("volume_pct")
    mark = dt.datetime.now().strftime("%Y/%m/%d %H:%M:%S")
    print(f"version={health.get('version')} mark={mark} orig_volume={orig_vol}")
    woke = False
    notes = []
    second_sent_at = None
    closed_before_second = False
    forced_stop = False
    try:
        post("/api/speaker/volume", {"percent": args.volume})
        sh(f"mkdir -p {args.spool} && rm -f {args.spool}/* && printf '%s\\n' '{args.flag_value}' > {args.flag_path}")
        time.sleep(2.0)
        put(args.wake, "01-wake")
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
            # Wait until the greeting reply has finished, or until ready if there is no greeting.
            greeting_done = False
            wake_reply_on = bool(state().get("settings", {}).get("wake_reply_enabled"))
            ready_seen_wall = None
            t1 = time.time()
            while time.time() < t1 + 25:
                ann = annotated(lines(), mark)
                starts = [t for t, l in ann if any(k in l for k in REPLY_MARKERS)]
                if starts:
                    end = reply_audio_end(ann, starts[0])
                    later_zero = any(REF_RMS.search(l) and int(REF_RMS.search(l).group(1)) == 0 and t > end for t, l in ann)
                    if later_zero or (dt.datetime.now() - starts[0]).total_seconds() >= 4:
                        greeting_done = True
                        notes.append(f"greeting reply start {fmt(starts[0])} audio end {fmt(end)}")
                        break
                if any("разговор готов" in l for _, l in ann):
                    if ready_seen_wall is None:
                        ready_seen_wall = time.time()
                    wait_greet_s = 2.5 if wake_reply_on else 0.5
                    if (time.time() - ready_seen_wall) >= wait_greet_s and not starts:
                        notes.append(f"ready without model greeting ({wait_greet_s}s, wake_reply={wake_reply_on}); sending first request")
                        break
                time.sleep(0.3)
            time.sleep(0.6)
            put(args.cmd1, "02-cmd1")
            cmd1_at = dt.datetime.now()
            print("cmd1 uploaded", cmd1_at.strftime("%H:%M:%S"), "greeting_done", greeting_done)
            notes.append("cmd1 uploaded " + cmd1_at.strftime("%H:%M:%S"))

            # Wait for a reply that starts after cmd1.
            first_reply = None
            t2 = time.time()
            while time.time() < t2 + 25:
                ann = annotated(lines(), mark)
                starts = [t for t, l in ann if any(k in l for k in REPLY_MARKERS) and t >= cmd1_at.replace(microsecond=0)]
                if starts:
                    first_reply = starts[0]
                    break
                if not talking() and time.time() > t2 + 8:
                    break
                time.sleep(0.4)
            if first_reply is None:
                notes.append("no reply to the first request")
                print("no reply to first request")
            else:
                # Wait until reply audio ends.
                t3 = time.time()
                end = first_reply
                while time.time() < t3 + 20:
                    ann = annotated(lines(), mark)
                    end = reply_audio_end(ann, first_reply)
                    later_zero = any(REF_RMS.search(l) and int(REF_RMS.search(l).group(1)) == 0 and t > end for t, l in ann)
                    if later_zero:
                        break
                    time.sleep(0.4)
                notes.append(f"first request reply start {fmt(first_reply)} audio end {fmt(end)}")
                print("first reply", fmt(first_reply), "audio end", fmt(end))
                # 10 s after the end of that reply.
                target = end + dt.timedelta(seconds=args.gap_s)
                while dt.datetime.now() < target:
                    if not talking():
                        closed_before_second = True
                        notes.append("conversation closed before the second request")
                        print("closed before second request", dt.datetime.now().strftime("%H:%M:%S"))
                        break
                    time.sleep(0.3)
                if not closed_before_second:
                    if not talking():
                        closed_before_second = True
                        notes.append("conversation not talking at the second request")
                    else:
                        put(args.cmd2, "03-cmd2")
                        second_sent_at = dt.datetime.now()
                        print("cmd2 uploaded", second_sent_at.strftime("%H:%M:%S"))
                        notes.append("cmd2 uploaded " + second_sent_at.strftime("%H:%M:%S"))
                        t4 = time.time()
                        while time.time() < t4 + 25:
                            ann = annotated(lines(), mark)
                            starts = [t for t, l in ann if any(k in l for k in REPLY_MARKERS) and t >= second_sent_at.replace(microsecond=0)]
                            if starts:
                                break
                            time.sleep(0.5)
            if talking():
                post("/api/stop", {})
                forced_stop = True
                print("stopped with /api/stop")
                time.sleep(2.0)
    finally:
        sh(f"rm -rf {args.flag_path} {args.spool} {DATA}/wav-inject-dump-*.wav")
        time.sleep(1.5)
        if orig_vol is not None:
            post("/api/speaker/volume", {"percent": int(orig_vol)})

    raw = lines()
    ann = annotated(raw, mark)
    (out / "log-slice.txt").write_text(chr(10).join(l for _, l in ann) + chr(10), encoding="utf-8")
    items = journal()
    (out / "journal.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    since = dt.datetime.strptime(mark, "%Y/%m/%d %H:%M:%S").timestamp()
    turns = [it for it in items if float(it.get("ts") or 0) >= since - 2]

    replies = [(fmt(t), l.strip()) for t, l in ann if any(k in l for k in REPLY_MARKERS)]
    ends = [(fmt(t), l.strip()) for t, l in ann if any(k in l for k in END_MARKERS)]
    inject = [(fmt(t), l.strip()) for t, l in ann if "wav-inject" in l and ("НАЧАЛО" in l or "КОНЕЦ" in l)]

    second_reply = False
    if second_sent_at is not None:
        for t, l in ann:
            if any(k in l for k in REPLY_MARKERS) and t >= second_sent_at.replace(microsecond=0):
                second_reply = True
    # Journal answers after the greeting also count, if the log marker is missing.
    answers = [(it.get("text") or "", it.get("answer") or "") for it in turns]

    result = {
        "version": health.get("version"),
        "woke": woke,
        "notes": notes,
        "closed_before_second": closed_before_second,
        "second_request_sent": second_sent_at.strftime("%Y/%m/%d %H:%M:%S") if second_sent_at else None,
        "second_reply": second_reply,
        "forced_stop": forced_stop,
        "reply_lines": replies,
        "end_lines": ends,
        "inject_events": inject,
        "journal": answers,
        "gap_s": args.gap_s,
    }
    if not woke:
        result["verdict"] = "SETUP"
        code = 2
    elif closed_before_second or not second_reply:
        result["verdict"] = "FAIL"
        code = 1
    else:
        result["verdict"] = "PASS"
        code = 0
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    print(f"VERDICT {result['verdict']} exit={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
