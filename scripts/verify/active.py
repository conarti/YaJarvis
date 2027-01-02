#!/usr/bin/env python3
"""Active checks on the TEST speaker (Mini only): change state through the panel API,
check the answer, restore the original state. Volume never goes above VOLUME_CAP.

Usage: scripts/verify/active.sh <host> [--out DIR] [--label NAME] [--skip vpn,ai,music,timer,volume,session,barge]
Refuses any host other than the Mini."""
import argparse, json, os, sys, time, datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import smoke

MINI = {"192.168.1.47", "yajarvis-mini.local"}
VOLUME_CAP = 20
TEST_VOLUME = 15
AI_LATENCY_CAP_S = 15.0
AI_PROMPT = "Ответь одним словом, только числом: сколько будет два плюс два?"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("host")
    ap.add_argument("--out")
    ap.add_argument("--label", default="active")
    ap.add_argument("--skip", default="")
    a = ap.parse_args()
    if a.host.split(":")[0] not in MINI:
        print("refused: active checks run only on the Mini (192.168.1.47)")
        return 2
    skip = set(filter(None, a.skip.split(",")))
    panel, health = smoke.find_panel(a.host)
    if not panel:
        print("FAIL reachable: no /healthz")
        return 1
    ok, _svc, secrets, _att = smoke.login_with_keychain(panel, a.host.split(":")[0])
    if not ok:
        print("FAIL login")
        return 1

    checks = []
    def check(cid, good, detail, feature):
        checks.append({"id": cid, "ok": bool(good), "detail": detail, "feature": feature,
                       "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")})
        print(f"  [{'PASS' if good else 'FAIL'}] {cid}: {detail}")

    def req_json(path, body=None, method="GET", timeout=15):
        data = json.dumps(body).encode() if body is not None else None
        status, _, raw = panel._open(path, data=data, method=method, timeout=timeout)
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {"raw": raw.decode("utf-8", "replace")[:300]}

    def post(path, body, method="POST", timeout=15):
        return req_json(path, body=body, method=method, timeout=timeout)

    def put_settings(patch, timeout=15):
        return post("/api/settings", patch, method="PUT", timeout=timeout)

    def wake_diag():
        s, j = req_json("/api/train/wake/diagnostics", method="GET")
        return s, (j if isinstance(j, dict) else {})

    def put_wake_diag(music_val, reply_val):
        return post("/api/train/wake/diagnostics", {"music": int(music_val), "reply": int(reply_val)}, method="PUT")

    def delete(path):
        status, _, _ = panel._open(path, method="DELETE")
        return status

    def state():
        return panel.get("state")["json"] or {}

    def volume_pct():
        return (state().get("speaker") or {}).get("volume_pct")

    def active_node():
        for sub in state().get("vpn_subscriptions") or []:
            for n in sub.get("nodes") or []:
                if n.get("active"):
                    return sub["id"], n["id"], n["name"]
        return None

    def music():
        return panel.get("music")["json"] or {}

    st0 = state()
    s0 = st0.get("settings") or {}
    orig_volume = (st0.get("speaker") or {}).get("volume_pct")
    orig_node = active_node()
    orig_playing = music().get("playing")
    orig_transport = st0.get("chatgpt_voice_transport")
    orig_limits = s0.get("limits") or {}
    orig_noreply_on = orig_limits.get("limit_no_model_reply")
    orig_noreply_s = orig_limits.get("no_model_reply_s")
    orig_voice_barge = s0.get("voice_barge_in")
    orig_wake_int = s0.get("wake_interrupt")
    orig_wake_sens = s0.get("wake_sensitivity")
    _, wd0 = wake_diag()
    orig_wake_music = wd0.get("music", 0)
    orig_wake_reply = wd0.get("reply", 0)
    instance_before = health.get("instance_id")
    created_timer = None
    print(f"original: volume={orig_volume}% vpn={orig_node and orig_node[2]} transport={orig_transport} playing={orig_playing}")

    try:
        # Volume goes down to the test level first, so everything audible stays quiet.
        s, r = post("/api/speaker/volume", {"percent": TEST_VOLUME})
        time.sleep(1)
        got = volume_pct()
        check("volume_set", s == 200 and got == TEST_VOLUME,
              f"POST percent={TEST_VOLUME}: HTTP {s}, state volume_pct={got}", "A.volume")
        if got is None or got > VOLUME_CAP:
            raise RuntimeError(f"volume {got} above cap {VOLUME_CAP}, aborting audible checks")

        ps, plugins = req_json("/api/plugins")
        cs, catalog = req_json("/api/plugins/catalog?scope=official")
        us, update = req_json("/api/update")
        stable = (update.get("stable") or {}).get("enabled", False)
        items = catalog.get("items") or []
        good = (ps == cs == us == 200 and isinstance(plugins.get("installed"), list)
                and isinstance(items, list) and bool(items) and isinstance(stable, bool))
        detail = f"plugins={ps} catalog={cs} items={len(items)} stable={stable}"
        if stable is True:
            upload = panel._open("/api/plugins/upload", data=b"", method="POST")[0]
            pc, _ = post("/api/plugins/install", {"id": "pc-control", "ask": True})
            after, current = req_json("/api/plugins")
            def inventory(data):
                return {p["id"]: p.get("version") for p in data["installed"]}
            good = good and upload == pc == 400 and after == 200 and inventory(plugins) == inventory(current)
            detail += f" upload={upload} pc-control={pc}"
        check("plugins_catalog_policy", good, detail, "I.plugins")

        if "session" not in skip:
            cur_settings = state().get("settings") or {}
            follow_up_s = float(cur_settings.get("follow_up_s") or 0)
            cap_valid = (orig_noreply_on is True
                         and isinstance(orig_noreply_s, (int, float))
                         and 10 <= int(orig_noreply_s) <= 60
                         and follow_up_s >= 4.0)
            probe_s = 35 if int(orig_noreply_s or 30) != 35 else 30
            s_put, _ = put_settings({"limits": {"no_model_reply_s": probe_s}})
            got_probe = (((state().get("settings") or {}).get("limits") or {}).get("no_model_reply_s"))
            s_rest, _ = put_settings({"limits": {"no_model_reply_s": int(orig_noreply_s or 30),
                                                 "limit_no_model_reply": bool(orig_noreply_on if orig_noreply_on is not None else True)}})
            got_rest = (((state().get("settings") or {}).get("limits") or {}).get("no_model_reply_s"))
            check("session_noreply_cap",
                  cap_valid and s_put == 200 and got_probe == probe_s and s_rest == 200 and got_rest == orig_noreply_s,
                  f"on={orig_noreply_on} cap={orig_noreply_s}s probe={got_probe}->{got_rest} follow_up={follow_up_s}s",
                  "B.session")

        if "barge" not in skip:
            barge_flags_ok = (orig_voice_barge is True and orig_wake_int is True
                              and isinstance(orig_wake_sens, (int, float)) and 1 <= int(orig_wake_sens) <= 10)
            probe_ws = 8 if int(orig_wake_sens or 7) != 8 else 7
            probe_wr = 9 if int(orig_wake_reply or 0) != 9 else 6
            s_ws1, _ = put_settings({"wake_sensitivity": probe_ws})
            s_wr1, wd1 = put_wake_diag(orig_wake_music, probe_wr)
            s_ws2, _ = put_settings({"wake_sensitivity": int(orig_wake_sens or 7)})
            s_wr2, wd2 = put_wake_diag(orig_wake_music, orig_wake_reply)
            ok_barge = (barge_flags_ok
                        and s_ws1 == 200 and wd1.get("base") == probe_ws
                        and s_wr1 == 200 and wd1.get("reply") == probe_wr
                        and s_ws2 == 200 and wd2.get("base") == orig_wake_sens
                        and s_wr2 == 200 and wd2.get("reply") == orig_wake_reply)
            check("barge_in_settings", ok_barge,
                  f"voice_barge={orig_voice_barge} wake_int={orig_wake_int} sens={orig_wake_sens}->{wd1.get('base')}->{wd2.get('base')} reply_sens={orig_wake_reply}->{wd1.get('reply')}->{wd2.get('reply')}",
                  "B.barge_in")

        if "vpn" not in skip and orig_transport in ("auto", "tcp", "udp"):
            alt_t = "auto" if orig_transport != "auto" else "tcp"
            s_t1, _ = put_settings({"chatgpt_voice_transport": alt_t})
            got_t1 = state().get("chatgpt_voice_transport")
            s_t2, _ = put_settings({"chatgpt_voice_transport": orig_transport})
            got_t2 = state().get("chatgpt_voice_transport")
            check("voice_transport_toggle",
                  s_t1 == 200 and got_t1 == alt_t and s_t2 == 200 and got_t2 == orig_transport,
                  f"{orig_transport}->{got_t1}->{got_t2} (HTTP {s_t1}/{s_t2})",
                  "F.vpn")

        if "timer" not in skip:
            s, r = post("/api/timers", {"seconds": 600, "label": "qa-check"})
            item = (r or {}).get("item") or {}
            created_timer = item.get("id")
            listed = any(i.get("id") == created_timer for i in (panel.get("timers")["json"] or {}).get("items", []))
            check("timer_add", s == 200 and created_timer and listed,
                  f"POST 600s: HTTP {s}, id={created_timer}, listed={listed}", "D.timers")
            if created_timer:
                ds = delete(f"/api/timers/{created_timer}")
                left = any(i.get("id") == created_timer for i in (panel.get("timers")["json"] or {}).get("items", []))
                check("timer_delete", ds == 200 and not left, f"DELETE: HTTP {ds}, still listed={left}", "D.timers")
                if ds == 200 and not left:
                    created_timer = None

        if "ai" not in skip:
            t0 = time.time()
            s, r = post("/api/say", {"text": AI_PROMPT, "speak": False, "wait": True}, timeout=60)
            dt_ai = time.time() - t0
            reply = str((r or {}).get("reply", ""))
            good = s == 200 and ("4" in reply or "четыр" in reply.lower())
            check("ai_text_reply", good, f"HTTP {s} in {dt_ai:.1f}s, reply={reply[:80]!r}", "B.assistant")
            check("ai_reply_latency", good and dt_ai <= AI_LATENCY_CAP_S,
                  f"{dt_ai:.2f}s <= {AI_LATENCY_CAP_S:.0f}s cap", "B.assistant")

        if "music" not in skip:
            s, r = post("/api/music", {"action": "play", "query": "спокойная музыка"}, timeout=30)
            playing = False
            for _ in range(15):
                time.sleep(1)
                m = music()
                if m.get("playing"):
                    playing = True
                    break
            check("music_play", s == 200 and playing,
                  f"play: HTTP {s}, playing={playing}, title={str(m.get('title',''))[:50]!r}", "C.music")
            s2, _ = post("/api/music", {"action": "stop"})
            time.sleep(2)
            stopped = not music().get("playing")
            check("music_stop", s2 == 200 and stopped, f"stop: HTTP {s2}, playing={not stopped}", "C.music")

        if "vpn" not in skip and orig_node:
            sub_id, node_id, node_name = orig_node
            nodes = next(s["nodes"] for s in state()["vpn_subscriptions"] if s["id"] == sub_id)
            orig_net = next(x for x in nodes if x["id"] == node_id).get("network")
            same_net = [n for n in nodes if n["id"] != node_id and n.get("supported") and n.get("network") == orig_net]
            other_net = [n for n in nodes if n["id"] != node_id and n.get("supported") and n.get("network") != orig_net]
            alts = same_net + other_net
            if not alts:
                check("vpn_switch", False, "no alternative supported node in subscription", "F.vpn")
            else:
                picked = None
                last_s = None
                for alt in alts[:4]:
                    last_s, _ = post(f"/api/vpn/subscriptions/{sub_id}/select", {"node_id": alt["id"]}, timeout=30)
                    time.sleep(3)
                    now = active_node()
                    if last_s == 200 and now and now[1] == alt["id"]:
                        picked = (alt, now)
                        break
                if picked:
                    alt, now = picked
                    check("vpn_switch", True, f"select {alt['name']} ({alt.get('network')}): HTTP {last_s}, active={now[2]}", "F.vpn")
                else:
                    now = active_node()
                    check("vpn_switch", False, f"select {alts[0]['name']}: HTTP {last_s}, active={now and now[2]}", "F.vpn")
                if "ai" not in skip:
                    s, r = post("/api/say", {"text": AI_PROMPT, "speak": False, "wait": True}, timeout=60)
                    reply = str((r or {}).get("reply", ""))
                    check("ai_via_switched_vpn", s == 200 and ("4" in reply or "четыр" in reply.lower()),
                          f"HTTP {s}, reply={reply[:80]!r}", "F.vpn")
    except Exception as e:  # noqa: BLE001 — any abort still goes through restore
        check("aborted", False, f"{type(e).__name__}: {e}", "-")
    finally:
        if created_timer:
            delete(f"/api/timers/{created_timer}")
        if music().get("playing") and not orig_playing:
            post("/api/music", {"action": "stop"})
        if orig_transport in ("auto", "tcp", "udp") and state().get("chatgpt_voice_transport") != orig_transport:
            put_settings({"chatgpt_voice_transport": orig_transport})
        cur_s = state().get("settings") or {}
        if orig_wake_sens is not None and cur_s.get("wake_sensitivity") != orig_wake_sens:
            put_settings({"wake_sensitivity": int(orig_wake_sens)})
        _, wd_cur = wake_diag()
        if wd_cur.get("music") != orig_wake_music or wd_cur.get("reply") != orig_wake_reply:
            put_wake_diag(orig_wake_music, orig_wake_reply)
        if orig_noreply_s is not None:
            cur_lim = (cur_s.get("limits") or {})
            if cur_lim.get("no_model_reply_s") != orig_noreply_s or cur_lim.get("limit_no_model_reply") != orig_noreply_on:
                put_settings({"limits": {"no_model_reply_s": int(orig_noreply_s),
                                         "limit_no_model_reply": bool(orig_noreply_on)}})
        for attempt in range(3):
            cur = active_node()
            if not orig_node or (cur and cur[1] == orig_node[1]):
                break
            rs, rr = post(f"/api/vpn/subscriptions/{orig_node[0]}/select", {"node_id": orig_node[1]}, timeout=30)
            print(f"  restore vpn attempt {attempt+1}: HTTP {rs} {str(rr)[:120]}")
            time.sleep(3 + 3 * attempt)
        if orig_volume is not None:
            post("/api/speaker/volume", {"percent": orig_volume})
            time.sleep(1)
        st_end = state()
        s_end = st_end.get("settings") or {}
        _, wd_end = wake_diag()
        rv = (st_end.get("speaker") or {}).get("volume_pct")
        rn = active_node()
        rp = music().get("playing")
        rt = st_end.get("chatgpt_voice_transport")
        r_cap = ((s_end.get("limits") or {}).get("no_model_reply_s"))
        r_ws = s_end.get("wake_sensitivity")
        r_wr = wd_end.get("reply")
        h2 = smoke.find_panel(a.host)[1] or {}
        restored = (rv == orig_volume
                    and (rn and rn[1]) == (orig_node and orig_node[1])
                    and rp == orig_playing
                    and rt == orig_transport
                    and r_cap == orig_noreply_s
                    and r_ws == orig_wake_sens
                    and r_wr == orig_wake_reply)
        check("state_restored", restored,
              f"volume {rv}/{orig_volume}, vpn {rn and rn[2]}, transport {rt}/{orig_transport}, cap {r_cap}/{orig_noreply_s}, sens {r_ws}/{orig_wake_sens} reply_sens {r_wr}/{orig_wake_reply}, playing {rp}/{orig_playing}",
              "-")
        check("no_restart_during_active", h2.get("instance_id") == instance_before,
              f"instance_id before={instance_before} after={h2.get('instance_id')}", "-")

    fails = [c for c in checks if not c["ok"]]
    line = f"YaJarvis active {a.host} {datetime.datetime.now().astimezone().isoformat(timespec='seconds')}: " \
           f"{'PASS' if not fails else 'FAIL'} pass={len(checks)-len(fails)} fail={len(fails)}"
    print(line)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "active.json"), "w") as f:
            f.write(smoke.redact_text(json.dumps({"label": a.label, "checks": checks}, ensure_ascii=False, indent=1), secrets))
        with open(os.path.join(a.out, "active-summary.txt"), "w") as f:
            f.write(line + "\n" + "\n".join(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['id']}: {c['detail']}" for c in checks) + "\n")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
