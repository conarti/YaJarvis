#!/usr/bin/env python3
"""Active checks on the TEST speaker (Mini only): change state through the panel API,
check the answer, restore the original state. Volume never goes above VOLUME_CAP.

Usage: scripts/verify/active.sh <host> [--out DIR] [--label NAME] [--skip vpn,ai,music,timer,volume]
Refuses any host other than the Mini."""
import argparse, json, os, sys, time, datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import smoke

MINI = {"192.168.1.47", "yajarvis-mini.local"}
VOLUME_CAP = 20
TEST_VOLUME = 15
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

    def post(path, body, method="POST", timeout=15):
        status, _, raw = panel._open(path, data=json.dumps(body).encode(), method=method, timeout=timeout)
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {"raw": raw.decode("utf-8", "replace")[:300]}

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

    orig_volume = volume_pct()
    orig_node = active_node()
    orig_playing = music().get("playing")
    instance_before = health.get("instance_id")
    created_timer = None
    print(f"original: volume={orig_volume}% vpn={orig_node and orig_node[2]} playing={orig_playing}")

    try:
        # Volume goes down to the test level first, so everything audible stays quiet.
        s, r = post("/api/speaker/volume", {"percent": TEST_VOLUME})
        time.sleep(1)
        got = volume_pct()
        check("volume_set", s == 200 and got == TEST_VOLUME,
              f"POST percent={TEST_VOLUME}: HTTP {s}, state volume_pct={got}", "A.volume")
        if got is None or got > VOLUME_CAP:
            raise RuntimeError(f"volume {got} above cap {VOLUME_CAP}, aborting audible checks")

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
            reply = str((r or {}).get("reply", ""))
            good = s == 200 and ("4" in reply or "четыр" in reply.lower())
            check("ai_text_reply", good, f"HTTP {s} in {time.time()-t0:.1f}s, reply={reply[:80]!r}", "B.assistant")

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
            alt = next((n for n in nodes if n["id"] != node_id and n.get("supported")
                        and n.get("network") == next(x for x in nodes if x["id"] == node_id).get("network")), None)
            if not alt:
                check("vpn_switch", False, "no alternative node with the same transport", "F.vpn")
            else:
                s, r = post(f"/api/vpn/subscriptions/{sub_id}/select", {"node_id": alt["id"]}, timeout=30)
                time.sleep(3)
                now = active_node()
                check("vpn_switch", s == 200 and now and now[1] == alt["id"],
                      f"select {alt['name']}: HTTP {s}, active={now and now[2]}", "F.vpn")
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
        rv, rn, rp = volume_pct(), active_node(), music().get("playing")
        h2 = smoke.find_panel(a.host)[1] or {}
        restored = rv == orig_volume and (rn and rn[1]) == (orig_node and orig_node[1]) and rp == orig_playing
        check("state_restored", restored,
              f"volume {rv}/{orig_volume}, vpn {rn and rn[2]}, playing {rp}/{orig_playing}", "-")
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
