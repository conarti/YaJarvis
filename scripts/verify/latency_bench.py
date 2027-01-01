#!/usr/bin/env python3
"""Reproducible voice-reply latency benchmark on the Mini test speaker (192.168.1.47).

Drives synthetic WAV stimuli (wake word «Джарвис» + short question «Сколько будет два плюс два?»)
through wav-inject (mix mode) and extracts monotonic millisecond/centisecond stage timings logged
by jarvisd + jarvis-chatgpt:
  1. Wake KWS detection (`⏱ +N мс активация (KWS)`)
  2. WebRTC open breakdown (`peer`, `http` SDP signaling, `dtls` ICE+DTLS, `oai-events`, `session.started`)
  3. Queued mic audio at ready (`разговор готов за X.XX с, в очереди микрофона Y.YY с`) and silence skipped
  4. End-of-speech -> server transcript/VAD (`D.DD - A.AA`), transcript -> first bot text (`A.AA - B.BB`),
     first bot text -> first RTP audio (`B.BB`), player queue (`очередь перед динамиком N мс`),
     and wall-clock end-of-user-utterance -> first voice when speaking immediately after wake vs after ready.

Safety:
  - Refuses any host other than Mini (192.168.1.47).
  - Caps speaker volume at <= 20% (default 15%) and restores original volume, VPN node, and inject cleanup.
  - Scrubs secrets, VPN links/hosts, emails, and tokens from all saved outputs.
"""
import argparse
import datetime as dt
import json
import re
import statistics
import subprocess
import sys
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import smoke  # noqa: E402

MINI = "192.168.1.47"
DATA = "/data/opt/jarvisd"
TS_RE = re.compile(r"^(20[0-9]{2}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}) ")
VPN_HOST_RE = re.compile(r"\b[a-z0-9.-]*conarti\.dev\b", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

RE_KWS = re.compile(r"⏱ \+(\d+) мс активация \(KWS\)")
RE_WAKE = re.compile(r"активация \(слово «([^»]+)».*уверенность ([0-9.]+)\)")
RE_SIG = re.compile(r"chatgpt_voice_connect stage=signaling outcome=ok proxy=(\w+) tcp_only=(\w+) tcp_candidates=(\d+) udp_candidates=(\d+)")
RE_ICE = re.compile(r"chatgpt_voice_connect stage=ice_dtls outcome=(\w+) proxy=(\w+) tcp_only=(\w+) socks_attempts=(\d+) socks_successes=(\d+)")
RE_OPEN = re.compile(r"ChatGPT: open breakdown: peer=(\d+)ms \(([^)]+)\) http=(\d+)ms dtls=(\d+)ms total=(\d+)ms")
RE_REQ_MODEL = re.compile(r"ChatGPT: запрошена модель (\S+)")
RE_SRV_MODEL = re.compile(r"ChatGPT: сервер сообщил модель (\S+)")
RE_READY = re.compile(r"ChatGPT: разговор готов за ([0-9.]+) с, в очереди микрофона ([0-9.]+) с")
RE_OAI = re.compile(r"ChatGPT: oai-events открыт через (\d+)ms после DTLS \((\d+)ms всего\)")
RE_SESS = re.compile(r"ChatGPT: сессия готова \(([^)]+)\) через (\d+)ms")
RE_CATCHUP = re.compile(r"ChatGPT: очередь микрофона догнана, выброшено (\d+) мс тишины")
RE_TURN = re.compile(r"ChatGPT: реплика — голос через ([0-9.]+|—)(?: с)? после расшифровки хозяина, через ([0-9.]+|—)(?: с)? после первого текста ответа")
RE_FIRST_VOICE = re.compile(r"ChatGPT: первый голос через ([0-9.]+) с от открытия сессии")
RE_LAST_SPEECH = re.compile(r"ChatGPT: от последнего речевого кадра до первого голоса ([0-9.]+) с")
RE_SPK_QUEUE = re.compile(r"ChatGPT: очередь перед динамиком (\d+) мс, сокращено пауз (\d+) мс")
RE_TRANSPORT = re.compile(r"ChatGPT: WebRTC audio transport=(\S+) received=(\d+) lost=(-?\d+) discarded=(\d+)")


def wav_duration_s(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return round(w.getnframes() / float(w.getframerate()), 3)


def scrub(text: str, secrets=()) -> str:
    text = smoke.redact_text(text, secrets)
    text = VPN_HOST_RE.sub("[REDACTED_VPN_HOST]", text)
    text = EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    return text


def parse_trial_logs(lines: list[str], mode: str, wake_dur_s: float, cmd_dur_s: float,
                     wall_wake_upload: float, wall_cmd_upload: float, wall_first_voice_seen: float | None) -> dict:
    d = {
        "mode": mode,
        "wake_wav_s": wake_dur_s,
        "cmd_wav_s": cmd_dur_s,
        "kws_ms": None,
        "wake_confidence": None,
        "requested_model": None,
        "server_model": None,
        "proxy": None,
        "tcp_only": None,
        "socks_attempts": None,
        "peer_ms": None,
        "peer_source": None,
        "http_ms": None,
        "dtls_ms": None,
        "rtc_open_total_ms": None,
        "ready_s": None,
        "queued_mic_at_ready_s": None,
        "oai_events_after_dtls_ms": None,
        "oai_events_total_ms": None,
        "session_started_ms": None,
        "skipped_silence_ms": 0,
        "open_to_first_voice_s": None,
        "last_speech_frame_to_first_voice_s": None,
        "user_transcript_to_first_voice_s": None,
        "bot_text_to_first_voice_s": None,
        "derived_speech_end_to_transcript_s": None,
        "derived_transcript_to_bot_text_s": None,
        "speaker_queue_ms": None,
        "webrtc_audio_transport": None,
        "bio_timed_out": False,
    }
    for l in lines:
        if "биометрия: имя не успело к началу разговора" in l:
            d["bio_timed_out"] = True
        if m := RE_KWS.search(l):
            d["kws_ms"] = int(m.group(1))
        if m := RE_WAKE.search(l):
            d["wake_confidence"] = float(m.group(2))
        if m := RE_SIG.search(l):
            d["proxy"] = m.group(1) == "true"
            d["tcp_only"] = m.group(2) == "true"
        if m := RE_ICE.search(l):
            d["socks_attempts"] = int(m.group(4))
        if m := RE_OPEN.search(l):
            d["peer_ms"] = int(m.group(1))
            d["peer_source"] = m.group(2)
            d["http_ms"] = int(m.group(3))
            d["dtls_ms"] = int(m.group(4))
            d["rtc_open_total_ms"] = int(m.group(5))
        if m := RE_REQ_MODEL.search(l):
            d["requested_model"] = m.group(1)
        if m := RE_SRV_MODEL.search(l):
            d["server_model"] = m.group(1)
        if m := RE_READY.search(l):
            d["ready_s"] = float(m.group(1))
            d["queued_mic_at_ready_s"] = float(m.group(2))
        if m := RE_OAI.search(l):
            d["oai_events_after_dtls_ms"] = int(m.group(1))
            d["oai_events_total_ms"] = int(m.group(2))
        if m := RE_SESS.search(l):
            d["session_started_ms"] = int(m.group(2))
        if m := RE_CATCHUP.search(l):
            d["skipped_silence_ms"] = int(m.group(1))
        if m := RE_TURN.search(l):
            if d["user_transcript_to_first_voice_s"] is None and m.group(1) != "—":
                d["user_transcript_to_first_voice_s"] = float(m.group(1))
            if d["bot_text_to_first_voice_s"] is None and m.group(2) != "—":
                d["bot_text_to_first_voice_s"] = float(m.group(2))
        if m := RE_FIRST_VOICE.search(l):
            d["open_to_first_voice_s"] = float(m.group(1))
        if m := RE_LAST_SPEECH.search(l):
            d["last_speech_frame_to_first_voice_s"] = float(m.group(1))
        if m := RE_SPK_QUEUE.search(l):
            if d["speaker_queue_ms"] is None:
                d["speaker_queue_ms"] = int(m.group(1))
        if m := RE_TRANSPORT.search(l):
            d["webrtc_audio_transport"] = m.group(1)

    ls = d["last_speech_frame_to_first_voice_s"]
    ut = d["user_transcript_to_first_voice_s"]
    bt = d["bot_text_to_first_voice_s"]
    if ls is not None and ut is not None:
        d["derived_speech_end_to_transcript_s"] = round(ls - ut, 3)
    if ut is not None and bt is not None:
        d["derived_transcript_to_bot_text_s"] = round(ut - bt, 3)
    if wall_first_voice_seen is not None:
        real_cmd_finish = wall_cmd_upload + cmd_dur_s
        d["wall_user_speech_end_to_first_voice_poll_s"] = round(wall_first_voice_seen - real_cmd_finish, 2)
        d["wall_wake_upload_to_first_voice_poll_s"] = round(wall_first_voice_seen - wall_wake_upload, 2)
    return d


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=MINI)
    ap.add_argument("--wake", default=str(HERE / "voice-set/kws/hit/hit-01.wav"))
    ap.add_argument("--cmd", default=str(HERE / "voice-set/commands/cmd-2plus2.wav"))
    ap.add_argument("--volume", type=int, default=15)
    ap.add_argument("--modes", default="immediate,post_ready",
                    help="Comma-separated trial modes: immediate (cmd 0.3s after wake), post_ready (cmd 0.4s after ready), hysteria_immediate (switch to hysteria VPN node for 1 trial then restore)")
    ap.add_argument("--post-wake-gap-s", type=float, default=0.3)
    ap.add_argument("--out", required=True)
    ap.add_argument("--keychain-service", default="YaJarvis-Midi")
    args = ap.parse_args()

    if args.host != MINI:
        print(f"Refusing host {args.host}: latency_bench.py runs only on Mini ({MINI})", file=sys.stderr)
        return 2
    if not (1 <= args.volume <= 20):
        print("Volume must be between 1 and 20", file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    wake_wav = Path(args.wake)
    cmd_wav = Path(args.cmd)
    wake_dur_s = wav_duration_s(wake_wav)
    cmd_dur_s = wav_duration_s(cmd_wav)

    ssh = ["ssh", "-p", "2222", "-o", "BatchMode=yes", f"root@{args.host}"]
    def sh(c: str):
        return subprocess.run(ssh + [c], capture_output=True, text=True, timeout=30)

    def put(local: Path, name: str):
        with open(local, "rb") as f:
            subprocess.run(ssh + [f"cat > {DATA}/wav-inject/{name}.part"], stdin=f, check=True, timeout=30)
        sh(f"mv {DATA}/wav-inject/{name}.part {DATA}/wav-inject/{name}.wav")

    panel, health = smoke.find_panel(args.host)
    if panel is None:
        print("Mini panel unreachable", file=sys.stderr)
        return 2
    ok, _, secrets, _ = smoke.login_with_keychain(panel, args.host, args.keychain_service)
    if not ok:
        print("Mini login failed", file=sys.stderr)
        return 2

    def post(p: str, body: dict, timeout: int = 20):
        s, _, raw = panel._open(p, data=json.dumps(body).encode(), method="POST", timeout=timeout)
        try:
            return s, json.loads(raw)
        except Exception:
            return s, None

    def get_state() -> dict:
        return panel.get("state")["json"] or {}

    def get_lines() -> list[str]:
        _, _, raw = panel._open("/api/logs?src=jarvis&n=2000", method="GET")
        return json.loads(raw)["lines"]

    st0 = get_state()
    orig_vol = (st0.get("speaker") or {}).get("volume_pct")
    orig_vpn = None
    hysteria_vpn = None
    for sub in (st0.get("vpn_subscriptions") or []):
        for n in (sub.get("nodes") or []):
            if n.get("active"):
                orig_vpn = (sub["id"], n["id"], n.get("name"), n.get("network"))
            if hysteria_vpn is None and n.get("supported") and n.get("network") == "hysteria":
                hysteria_vpn = (sub["id"], n["id"], n.get("name"), n.get("network"))

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    trials = []

    try:
        post("/api/speaker/volume", {"percent": args.volume})
        for idx, mode in enumerate(modes, 1):
            switched_vpn = False
            active_vpn_label = orig_vpn[2] if orig_vpn else "direct"
            active_vpn_net = orig_vpn[3] if orig_vpn else "direct"
            if mode == "hysteria_immediate":
                if not hysteria_vpn:
                    print(f"[trial {idx}] skipping hysteria_immediate: no hysteria node in subscription")
                    continue
                s_sel, _ = post(f"/api/vpn/subscriptions/{hysteria_vpn[0]}/select", {"node_id": hysteria_vpn[1]}, timeout=30)
                if s_sel != 200:
                    print(f"[trial {idx}] hysteria select returned HTTP {s_sel}; skipping")
                    continue
                switched_vpn = True
                active_vpn_label = hysteria_vpn[2]
                active_vpn_net = hysteria_vpn[3]
                # Allow standby peer to rebuild on the new VPN route
                time.sleep(4.0)

            mark = dt.datetime.now().strftime("%Y/%m/%d %H:%M:%S")
            start_len = len(get_lines())
            Anchor = get_lines()[-1] if start_len else ""
            sh(f"mkdir -p {DATA}/wav-inject && rm -f {DATA}/wav-inject/* && printf 'mix\\n' > {DATA}/debug_wav_inject")
            time.sleep(2.0)

            def recent_lines():
                cur = get_lines()
                if Anchor and Anchor in cur:
                    pos = len(cur) - 1 - cur[::-1].index(Anchor)
                    return cur[pos + 1:]
                out_l = []
                cur_ts = None
                for l in cur:
                    if TS_RE.match(l):
                        cur_ts = l[:19]
                    if cur_ts is not None and cur_ts >= mark:
                        out_l.append(l)
                return out_l

            wall_wake = time.time()
            put(wake_wav, "01-wake")
            woke = False
            t0 = time.time()
            while time.time() - t0 < 15:
                if any("активация (слово" in l for l in recent_lines()):
                    woke = True
                    break
                time.sleep(0.15)
            if not woke:
                raise RuntimeError(f"trial {idx} ({mode}): wake word did not trigger")

            wall_cmd = None
            if mode in ("immediate", "hysteria_immediate"):
                time.sleep(args.post_wake_gap_s)
                wall_cmd = time.time()
                put(cmd_wav, "02-cmd")
            else:
                t_r = time.time()
                while time.time() - t_r < 20:
                    if any("разговор готов за" in l for l in recent_lines()):
                        break
                    time.sleep(0.15)
                time.sleep(0.4)
                wall_cmd = time.time()
                put(cmd_wav, "02-cmd")

            wall_fv = None
            t_wait = time.time()
            while time.time() - t_wait < 30:
                rl = recent_lines()
                if any("первый голос через" in l for l in rl):
                    wall_fv = time.time()
                    break
                time.sleep(0.15)

            # Wait briefly for reply audio to finish, then stop session cleanly so close() logs WebRTC transport stats
            time.sleep(3.0)
            if (get_state().get("speaker") or {}).get("talking"):
                post("/api/stop", {})
                time.sleep(2.0)

            sh(f"rm -rf {DATA}/debug_wav_inject {DATA}/wav-inject {DATA}/wav-inject-dump-*.wav")
            time.sleep(1.5)

            rl = [scrub(l, secrets) for l in recent_lines()]
            tdir = out / f"trial-{idx:02d}-{mode}"
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "log-slice.txt").write_text("\n".join(rl) + "\n", encoding="utf-8")

            parsed = parse_trial_logs(rl, mode, wake_dur_s, cmd_dur_s, wall_wake, wall_cmd, wall_fv)
            parsed["trial"] = idx
            parsed["version"] = health.get("version")
            parsed["vpn_node"] = active_vpn_label
            parsed["vpn_network"] = active_vpn_net
            (tdir / "result.json").write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(parsed, ensure_ascii=False), flush=True)
            trials.append(parsed)

            if switched_vpn and orig_vpn:
                post(f"/api/vpn/subscriptions/{orig_vpn[0]}/select", {"node_id": orig_vpn[1]}, timeout=30)
                time.sleep(3.5)
            else:
                # Let voice.warm finish rebuilding standby peer before next trial
                time.sleep(3.5)
    finally:
        sh(f"rm -rf {DATA}/debug_wav_inject {DATA}/wav-inject {DATA}/wav-inject-dump-*.wav")
        if orig_vpn:
            cur_st = get_state()
            cur_active = next(
                (n["id"] for s in (cur_st.get("vpn_subscriptions") or []) for n in (s.get("nodes") or []) if n.get("active")),
                None,
            )
            if cur_active != orig_vpn[1]:
                post(f"/api/vpn/subscriptions/{orig_vpn[0]}/select", {"node_id": orig_vpn[1]}, timeout=30)
                time.sleep(2.0)
        if orig_vol is not None:
            post("/api/speaker/volume", {"percent": int(orig_vol)})

    report = {
        "schema": "yajarvis-latency-bench/1",
        "host": args.host,
        "version": health.get("version"),
        "finished_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "trials": trials,
    }
    (out / "benchmark.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
