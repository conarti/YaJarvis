"""Exercise the reconnect loop with a fake ssh executable. Never opens a socket."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import signal

ROOT = Path(__file__).resolve().parents[1]


def wait_for(predicate, seconds=14):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("fake tunnel state did not converge")


def main():
    with tempfile.TemporaryDirectory(prefix="neon-ssh-fixture-") as temporary:
        d = Path(temporary)
        port = d / "port"
        log = d / "calls.jsonl"
        fake = d / "ssh"
        fake.write_text("""#!/usr/bin/env python3
import json,os,signal,sys,time
with open(os.environ['FIXTURE_LOG'],'a') as f:
    f.write(json.dumps(sys.argv[1:])+'\\n')
with open(os.environ['FIXTURE_PID'],'w') as f:
    f.write(str(os.getpid()))
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True: time.sleep(.1)
""")
        fake.chmod(0o700)
        def calls():
            return [json.loads(s) for s in log.read_text().splitlines()] if log.exists() else []
        core = subprocess.Popen(["sleep", "120"])
        proc = d / "proc"
        (proc / str(core.pid)).mkdir(parents=True)
        (proc / str(core.pid) / "exe").symlink_to(d / "jarvisd")
        pid_file, ready_file = d / "jarvisd.pid", d / "rust.ready"
        pid_file.write_text(str(core.pid))
        ready_file.write_text(f"{core.pid} 0.11.7-neon.25")
        listener = d / "listener"
        listener.write_text(f"tcp 0 0 127.0.0.1:8087 0.0.0.0:* LISTEN {core.pid}/jarvisd\n")
        netstat = d / "netstat"
        netstat.write_text('#!/bin/sh\ncat "$FIXTURE_LISTENER"\n')
        netstat.chmod(0o700)
        env = {**os.environ, "PATH":str(d)+":"+os.environ["PATH"],
               "FIXTURE_LISTENER":str(listener), "NEON_PROC_DIR":str(proc),
               "NEON_PID_FILE":str(pid_file), "NEON_READY_FILE":str(ready_file),
               "NEON_CORE_BIN":str(d / "jarvisd"), "NEON_POLL_SECONDS":"0.05", "NEON_ACCESS_DIR": str(d), "NEON_PORT_FILE": str(port),
               "NEON_LOCK_DIR": str(d / "lock"), "NEON_SSH_BIN": str(fake),
               "NEON_SSH_KIT": "", "FIXTURE_LOG": str(log), "FIXTURE_PID": str(d / "fake.pid")}
        port.write_text("8080;bad")
        process = subprocess.Popen(["sh", str(ROOT / "speaker/tunnel.sh")], env=env)
        try:
            time.sleep(0.3)
            assert not calls(), "invalid supervisor port accepted"
            port.write_text("8087\n")
            ready_file.write_text("1 stale")
            time.sleep(.2)
            assert not calls(), "Stale readiness was accepted"
            ready_file.write_text(f"{core.pid} 0.11.7-neon.25")
            listener.write_text("tcp 0 0 127.0.0.1:8087 0.0.0.0:* LISTEN 1/foreign\n")
            time.sleep(.2)
            assert not calls(), "Foreign listener was accepted"
            listener.write_text(f"tcp 0 0 127.0.0.1:8087 0.0.0.0:* LISTEN {core.pid}/jarvisd\n")
            wait_for(lambda: len(calls()) == 1)
            expected = ["-F", str(d / "ssh_config"), "-N", "-T", "-R",
                        "127.0.0.1:18081:127.0.0.1:8087", "neon-midi-tunnel"]
            assert calls()[0] == expected, calls()
            wait_for(lambda: (d / "fake.pid").exists())
            first_pid = (d / "fake.pid").read_text()
            listener.write_text(f"tcp 0 0 127.0.0.1:9091 0.0.0.0:* LISTEN {core.pid}/jarvisd\n")
            port.write_text("9091")
            wait_for(lambda: len(calls()) >= 2)
            assert calls()[1][-2] == "127.0.0.1:18081:127.0.0.1:9091"
            wait_for(lambda: (d / "fake.pid").read_text() not in ("", first_pid))
            os.kill(int((d / "fake.pid").read_text()), signal.SIGTERM)
            wait_for(lambda: len(calls()) >= 3)
            assert calls()[2][-2] == "127.0.0.1:18081:127.0.0.1:9091"
            # A different process taking the SAME port must close, not inherit, access.
            listener.write_text("tcp 0 0 127.0.0.1:9091 0.0.0.0:* LISTEN 1/foreign\n")
            time.sleep(.25)
            count = len(calls())
            time.sleep(.25)
            assert len(calls()) == count, "Foreign process inherited the tunnel"
            # BusyBox builds without usable netstat -p still prove socket ownership through /proc.
            (proc / "net").mkdir()
            (proc / str(core.pid) / "fd").mkdir()
            (proc / "net/tcp").write_text("0: 0100007F:2383 00000000:0000 0A 0:0 00:0 0 0 0 7777\n")
            (proc / str(core.pid) / "fd/8").symlink_to("socket:[7777]")
            listener.write_text("")
            wait_for(lambda: len(calls()) > count)
            port.unlink()
            time.sleep(.25)
            count = len(calls())
            time.sleep(.25)
            assert len(calls()) == count, "missing port reopened a tunnel"
            port.write_text("65536")
            time.sleep(.25)
            assert len(calls()) == count, "out of range port accepted"
        finally:
            process.terminate()
            process.wait(timeout=7)
        assert not (d / "lock").exists(), "lock leaked after shutdown"
        kit = d / "runtime"
        (kit / "lib").mkdir(parents=True)
        loader = kit / "lib/ld-musl-aarch64.so.1"
        loader.write_text(fake.read_text())
        loader.chmod(0o700)
        log.unlink()
        port.write_text("8081")
        listener.write_text(f"tcp 0 0 127.0.0.1:8081 0.0.0.0:* LISTEN {core.pid}/jarvisd\n")
        process = subprocess.Popen(["sh", str(ROOT / "speaker/tunnel.sh")],
                                   env={**env, "NEON_SSH_KIT": ""})
        try:
            wait_for(lambda: len(calls()) == 1)
            assert calls()[0] == ["--library-path", str(kit / "lib"), str(kit / "bin/ssh"),
                                  "-F", str(d / "ssh_config"), "-N", "-T", "-R",
                                  "127.0.0.1:18081:127.0.0.1:8081", "neon-midi-tunnel"]
            wait_for(lambda: (d / "fake.pid").exists())
            watched = int((d / "fake.pid").read_text())
            process.kill()
            process.wait(timeout=3)
            def child_gone():
                try: os.kill(watched, 0); return False
                except ProcessLookupError: return True
            wait_for(child_gone, seconds=4)

        finally:
            process.terminate()
            process.wait(timeout=7)
        process = subprocess.Popen(["sh", str(ROOT / "speaker/tunnel.sh")], env=env)
        try:
            time.sleep(.2)
        finally:
            process.terminate()
            process.wait(timeout=7)
        assert not (d / "lock").exists(), "stale lock was not recovered"
        core.terminate()
        core.wait()
        print("PASS: invalid/missing/out-of-range port rejected; one loopback -R; port-change/disconnect reconnect; cleanup")
        print("PASS: optional portable loader, local library path and identical constrained forward")


if __name__ == "__main__":
    main()
