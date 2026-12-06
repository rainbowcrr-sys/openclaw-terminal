#!/usr/bin/env python3
"""Restart the PTY bridge using the CURRENT repo version of the script.

The autosave snapshot is untarred with -C / and overwrites the checkout,
so a fresh VM can end up running an old bridge. This forces a re-pull.
"""
import os, sys, signal, subprocess, time, urllib.request
REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
WS = os.environ.get('GITHUB_WORKSPACE') or os.path.expanduser(
    '~/work/openclaw-terminal/openclaw-terminal')
P = os.path.join(WS, 'scripts/pty_bridge.py')

if os.fork() > 0:
    print('RELOAD2_SPAWNED')
    sys.exit(0)
os.setsid()
if os.fork() > 0:
    os._exit(0)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
for fd in (0, 1, 2):
    try: os.close(fd)
    except Exception: pass
log = open('/tmp/reload2.log', 'a')
sys.stdout = sys.stderr = log
try:
    u = 'https://raw.githubusercontent.com/%s/main/scripts/pty_bridge.py?t=%d' % (REPO, time.time())
    data = urllib.request.urlopen(u, timeout=25).read()
    compile(data.decode('utf-8'), P, 'exec')
    open(P, 'wb').write(data)
    try:
        pids = [int(x) for x in subprocess.check_output(
            ['pgrep', '-f', '^python3 scripts/pty_bridge.py$']).decode().split()]
    except Exception:
        pids = []
    env = dict(os.environ)
    if pids:
        try:
            for kv in open('/proc/%d/environ' % pids[0], 'rb').read().split(b'\0'):
                if b'=' in kv:
                    k, v = kv.split(b'=', 1)
                    env[k.decode('utf8', 'replace')] = v.decode('utf8', 'replace')
        except Exception:
            pass
    for p in pids:
        try: os.kill(p, 9)
        except Exception: pass
    time.sleep(1.2)
    subprocess.Popen([sys.executable, 'scripts/pty_bridge.py'], cwd=WS, env=env,
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True)
    print('RELOAD2_OK killed=%s bridge_len=%d' % (pids, len(data)), flush=True)
except Exception as e:
    print('RELOAD2_FAIL', repr(e), flush=True)
os._exit(0)
