"""Exercise station tunnel hooks with fake paths/process metadata. No devices or network."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]


def main():
    with tempfile.TemporaryDirectory(prefix="neon-autostart-") as temporary:
        d = Path(temporary)
        data, run, proc, bins = (d / n for n in ("data", "run", "proc", "bin"))
        for path in (data, run, proc, bins):
            path.mkdir()
        access = data / "neon-access"
        access.mkdir()
        tunnel = access / "tunnel.sh"
        fake = bins / "start-stop-daemon"
        fake.write_text('''#!/usr/bin/env python3
import os,subprocess,sys,json
from pathlib import Path
a=sys.argv[1:]; p=Path(a[a.index('-p')+1]); x=a[a.index('-x')+1]; rest=a[a.index('--')+1:]
with open(os.environ['SSD_LOG'],'a') as f:f.write(json.dumps(rest)+'\\n')
c=subprocess.Popen([x,*rest],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
p.write_text(str(c.pid))
q=Path(os.environ['JARVIS_PROC_DIR'])/str(c.pid);q.mkdir(exist_ok=True)
(q/'cmdline').write_bytes(('\\0'.join([x,*rest])+'\\0').encode())
''')
        fake.chmod(0o700)
        source = (ROOT / 'station/jarvisd.sh').read_text().split('case "$1" in\nboot)', 1)[0]
        prefix = source.replace('D=/data/opt/jarvisd', 'D=' + str(data)).replace('RUN=/tmp/jarvisd', 'RUN=' + str(run))
        env = {**os.environ, 'PATH':str(bins)+':'+os.environ['PATH'], 'JARVIS_PROC_DIR':str(proc), 'SSD_LOG':str(d/'ssd.log')}
        def hook(name):
            return subprocess.run(['sh','-c',prefix+'\n'+name],env=env,capture_output=True,text=True,timeout=5)
        def calls():return (d/'ssd.log').read_text().splitlines() if (d/'ssd.log').exists() else []
        assert hook('start_access').returncode == 0
        assert not calls(), 'Absent tunnel changed station startup'
        tunnel.write_text('#!/bin/sh\ntrap "exit 0" TERM INT\nwhile :; do sleep 0.1; done\n')
        tunnel.chmod(0o700)
        owned = []
        stranger = subprocess.Popen(['sleep','60'])
        try:
            (run/'neon-access.pid').write_text(str(stranger.pid))
            q=proc/str(stranger.pid);q.mkdir();(q/'cmdline').write_bytes(b'/bin/sleep\0' + b'60\0')
            assert hook('stop_access').returncode == 0
            assert stranger.poll() is None, 'Foreign PID was killed'
            assert hook('start_access').returncode == 0
            pid=int((run/'neon-access.pid').read_text());owned.append(pid)
            assert len(calls()) == 1
            assert hook('start_access').returncode == 0
            assert len(calls()) == 1, 'Second start duplicated the tunnel'
            # Core restart must not stop the independent tunnel process.
            assert hook('stop').returncode == 0
            os.kill(pid,0)
            assert hook('stop_access').returncode == 0
            time.sleep(.25)
            assert hook('start_access').returncode == 0
            pid2=int((run/'neon-access.pid').read_text());owned.append(pid2)
            assert pid2 != pid and len(calls()) == 2
            os.kill(pid2,signal.SIGKILL)
            time.sleep(.2)
            assert hook('start_access').returncode == 0
            owned.append(int((run/'neon-access.pid').read_text()))
            assert len(calls()) == 3, 'Dead process was not replaced'
            assert hook('stop_access').returncode == 0
            assert stranger.poll() is None
        finally:
            stranger.terminate();stranger.wait()
            for pid in owned:
                try:os.kill(pid,signal.SIGTERM)
                except ProcessLookupError:pass
        print('PASS: optional start, ownership, idempotency, independent core stop, recovery, explicit stop')


if __name__ == '__main__':main()
