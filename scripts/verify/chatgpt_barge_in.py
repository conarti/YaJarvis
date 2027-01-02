#!/usr/bin/env python3
"""Verify ChatGPT audible room-echo stability (0 false self-interruptions) and instant local voice barge-in on Mini.

Requires a Mini test build with wav-inject enabled (mix mode, real loudspeaker at <= 20% volume).
  1. Wakes with synthetic hit-01.wav and asks for a long continuous fairy tale.
  2. Lets the fairy tale play audibly at 15% volume for --soak-s seconds (default 10s), asserting
     active loudspeaker output (AEC ref_rms > 0) and ZERO false self-interruptions on real room echo.
  3. Injects a voice interruption («Извини, перебью: скажи коротко, только одно число — сколько будет четыре плюс пять?»)
     over active playback, asserting local double-talk detection, ChatGPT RTP tail discard, player queue flush,
     and the new answer «Девять» / «9».
"""
import argparse
import array
import datetime as dt
import json
import math
import re
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import smoke  # noqa: E402

MINI = "192.168.1.47"
DATA = "/data/opt/jarvisd"
VPN_HOST_RE = re.compile(r"\b[a-z0-9.-]*conarti\.dev\b", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
REF_RMS_RE = re.compile(r"ref_rms=([0-9]+)")


def synth_wav(text: str, out_wav: Path, target_peak: int = 12000) -> dict:
    aiff = out_wav.with_suffix(".aiff")
    raw = out_wav.with_name("raw_" + out_wav.name)
    subprocess.run(["say", "-v", "Milena", "-r", "180", "-o", str(aiff), text], check=True)
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), "-ar", "16000", "-ac", "1", "-sample_fmt", "s16", str(raw)],
        check=True,
    )
    with wave.open(str(raw), "rb") as w:
        samples = array.array("h")
        samples.frombytes(w.readframes(w.getnframes()))
    idx = [i for i, v in enumerate(samples) if abs(v) > 250]
    if idx:
        samples = samples[max(0, idx[0] - 800):min(len(samples), idx[-1] + 1200)]
    pk = max(abs(v) for v in samples) or 1
    k = min(target_peak, 23000) / float(pk)
    scaled = array.array("h", [max(-32767, min(32767, int(round(v * k)))) for v in samples])
    with wave.open(str(out_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(scaled.tobytes())
    aiff.unlink(missing_ok=True)
    raw.unlink(missing_ok=True)
    new_pk = max(abs(v) for v in scaled)
    return {
        "file": out_wav.name,
        "duration_s": round(len(scaled) / 16000.0, 3),
        "peak": new_pk,
        "peak_dbfs": round(20.0 * math.log10(new_pk / 32767.0), 2),
    }


def scrub(text: str, secrets=()) -> str:
    text = smoke.redact_text(text, secrets)
    text = VPN_HOST_RE.sub("[REDACTED_VPN_HOST]", text)
    text = EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=MINI)
    ap.add_argument("--wake", default=str(HERE / "voice-set/kws/hit/hit-01.wav"))
    ap.add_argument("--volume", type=int, default=15)
    ap.add_argument("--soak-s", type=float, default=10.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--keychain-service", default="YaJarvis-Midi")
    args = ap.parse_args()

    if args.host != MINI:
        print(f"Refusing host {args.host}: chatgpt_barge_in.py runs only on Mini ({MINI})", file=sys.stderr)
        return 2
    if not (1 <= args.volume <= 20):
        print("Volume must be between 1 and 20", file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    panel, health = smoke.find_panel(args.host)
    if panel is None:
        print("Mini panel unreachable", file=sys.stderr)
        return 2
    ok, _, secrets, _ = smoke.login_with_keychain(panel, args.host, args.keychain_service)
    if not ok:
        print("Mini login failed", file=sys.stderr)
        return 2

    ssh = ["ssh", "-p", "2222", "-o", "BatchMode=yes", f"root@{args.host}"]
    def sh(c: str):
        return subprocess.run(ssh + [c], capture_output=True, text=True, timeout=30)

    def put_wav(local: Path, name: str):
        with open(local, "rb") as f:
            subprocess.run(ssh + [f"cat > {DATA}/wav-inject/{name}.part"], stdin=f, check=True, timeout=30)
        sh(f"mv {DATA}/wav-inject/{name}.part {DATA}/wav-inject/{name}.wav")

    def post(path: str, body: dict, method: str = "POST"):
        return panel._open(path, data=json.dumps(body).encode(), method=method, timeout=20)

    def get_state() -> dict:
        return panel.get("state")["json"] or {}

    def get_lines() -> list[str]:
        _, _, raw = panel._open("/api/logs?src=jarvis&n=2000", method="GET")
        return json.loads(raw)["lines"]

    def get_journal() -> list[dict]:
        _, _, raw = panel._open("/api/journal", method="GET")
        return json.loads(raw).get("items", [])

    with tempfile.TemporaryDirectory(prefix="yj_barge_") as tmp:
        tmp_p = Path(tmp)
        story_wav = tmp_p / "story-long.wav"
        barge_wav = tmp_p / "barge-4plus5.wav"
        stim_story = synth_wav(
            "Расскажи очень длинную непрерывную сказку минимум на тридцать предложений без пауз и без использования инструментов про путешествие рыжего кота Макара на воздушном шаре через леса, горы и океан.",
            story_wav,
            target_peak=14000,
        )
        stim_barge = synth_wav(
            "Перебью скажи только одно число сколько будет четыре плюс пять",
            barge_wav,
            target_peak=9500,
        )

        st0 = get_state()
        orig_vol = (st0.get("speaker") or {}).get("volume_pct")
        before_lines = get_lines()
        anchor = before_lines[-1] if before_lines else ""
        mark = dt.datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        since_ts = time.time()

        def recent_lines() -> list[str]:
            cur = get_lines()
            if anchor and anchor in cur:
                return cur[len(cur) - cur[::-1].index(anchor):]
            return [l for l in cur if l[:19] >= mark]

        false_self_interrupts = []
        active_play_seconds = 0
        still_playing_before_barge = False
        barge_to_new_voice_s = None

        try:
            post("/api/speaker/volume", {"percent": args.volume})
            sh(f"mkdir -p {DATA}/wav-inject && rm -f {DATA}/wav-inject/* && printf 'mix\\n' > {DATA}/debug_wav_inject")
            time.sleep(2.0)

            put_wav(Path(args.wake), "01-wake")
            t0 = time.time()
            woke = False
            while time.time() - t0 < 15:
                if any("активация (слово" in l for l in recent_lines()):
                    woke = True
                    break
                time.sleep(0.15)
            if not woke:
                print("SETUP FAIL: wake word did not trigger", file=sys.stderr)
                return 2

            while time.time() - t0 < 20:
                if any("разговор готов" in l for l in recent_lines()):
                    break
                time.sleep(0.15)

            time.sleep(0.3)
            put_wav(story_wav, "02-story")

            # Wait for first spoken voice of the fairy tale
            t_story = time.time()
            reply_started = False
            while time.time() - t_story < 35:
                if any("первый голос через" in l or "отвечаю голосом" in l for l in recent_lines()):
                    reply_started = True
                    break
                time.sleep(0.2)
            if not reply_started:
                print("FAIL: fairy tale voice reply never started", file=sys.stderr)
                return 1

            # Soak audible room playback for --soak-s seconds; verify active ref_rms > 0 and 0 false self-interruptions
            soak_start = time.time()
            while time.time() - soak_start < args.soak_s:
                time.sleep(0.5)
            pre_barge_lines = recent_lines()
            for l in pre_barge_lines:
                if "AEC за 1 с" in l:
                    m = REF_RMS_RE.search(l)
                    if m and int(m.group(1)) > 500:
                        active_play_seconds += 1
                if any(k in l for k in ("перебивание: голос поверх ответа", "локальное перебивание", "сброс очереди ответа")):
                    false_self_interrupts.append(scrub(l, secrets))
            last_aec = [l for l in pre_barge_lines if "AEC за 1 с" in l][-2:]
            still_playing_before_barge = any(
                (m := REF_RMS_RE.search(l)) and int(m.group(1)) > 500 for l in last_aec
            )

            # Inject voice barge-in over active room audio
            barge_anchor_len = len(pre_barge_lines)
            t_barge = time.time()
            put_wav(barge_wav, "03-barge")

            # Wait for 03-barge.wav injection to finish AND for the answer («Девять» / «9») in journal
            barge_injected_end = False
            while time.time() - t_barge < 25:
                post_lines = recent_lines()[barge_anchor_len:]
                if any("КОНЕЦ (mix) 03-barge.wav" in l for l in post_lines):
                    barge_injected_end = True
                if barge_to_new_voice_s is None and barge_injected_end and any("отвечаю голосом" in l or "реплика — голос через" in l for l in post_lines):
                    barge_to_new_voice_s = round(time.time() - t_barge, 2)
                if barge_injected_end:
                    j_now = [it for it in get_journal() if float(it.get("ts") or 0) >= since_ts - 2]
                    if any("9" in (it.get("answer") or "") or "девят" in (it.get("answer") or "").lower() for it in j_now):
                        if barge_to_new_voice_s is None:
                            barge_to_new_voice_s = round(time.time() - t_barge, 2)
                        break
                time.sleep(0.25)

            time.sleep(3.0)
            if (get_state().get("speaker") or {}).get("talking"):
                post("/api/stop", {})
                time.sleep(2.0)
        finally:
            sh(f"rm -rf {DATA}/debug_wav_inject {DATA}/wav-inject {DATA}/wav-inject-dump-*.wav")
            time.sleep(1.5)
            if orig_vol is not None:
                post("/api/speaker/volume", {"percent": int(orig_vol)})

        all_recent = [scrub(l, secrets) for l in recent_lines()]
        post_barge = all_recent[barge_anchor_len:]
        saw_double_talk = any("перебивание: голос поверх ответа" in l for l in post_barge)
        saw_local_discard = any("ChatGPT: локальное перебивание" in l for l in post_barge)
        saw_queue_flush = any("разговор: перебивание, сброс очереди ответа" in l for l in post_barge)

        turns = [
            smoke.sanitize({"ts": it.get("ts"), "text": it.get("text"), "answer": it.get("answer")}, secrets)
            for it in get_journal()
            if float(it.get("ts") or 0) >= since_ts - 2
        ]
        answered_nine = any(
            "9" in (t.get("answer") or "") or "девят" in (t.get("answer") or "").lower()
            for t in turns
        )

        passed = (
            active_play_seconds >= max(3, int(args.soak_s * 0.5))
            and still_playing_before_barge
            and len(false_self_interrupts) == 0
            and saw_double_talk
            and saw_local_discard
            and saw_queue_flush
            and answered_nine
        )

        result = {
            "version": health.get("version"),
            "volume_pct": args.volume,
            "soak_s": args.soak_s,
            "stimuli": [stim_story, stim_barge],
            "active_play_seconds_before_barge": active_play_seconds,
            "still_playing_before_barge": still_playing_before_barge,
            "false_self_interrupts_count": len(false_self_interrupts),
            "false_self_interrupts": false_self_interrupts,
            "barge_saw_double_talk": saw_double_talk,
            "barge_saw_chatgpt_local_discard": saw_local_discard,
            "barge_saw_queue_flush": saw_queue_flush,
            "barge_to_new_voice_s": barge_to_new_voice_s,
            "answered_nine": answered_nine,
            "journal_turns": turns,
            "verdict": "PASS" if passed else "FAIL",
        }
        (out / "log-slice.txt").write_text("\n".join(all_recent) + "\n", encoding="utf-8")
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
