"""真 SSH 接入守护：把 VM 的 sshd(22) 通过免费 TCP 隧道暴露到公网。

手机用 Termius / JuiceSSH 等 SSH 客户端连，走的是标准 SSH 协议到真实 sshd，
不是网页终端、不经过 GitHub 仓库中转。

- 用 Pinggy 免费 TCP 隧道，无需账号、无需安装、出站 443 端口
  命令：ssh -p 443 -R0:localhost:22 tcp@free.pinggy.io
- 免费隧道 60 分钟过期且地址每次变 → 本守护每 50 分钟主动重连，
  新地址写进 state/services.json 的 ssh 字段（页面/Worker 实时读）
- 密码不进仓库：由 restore.sh 用 GitHub Secret PANEL_KEY 设置到 sshd

env: GITHUB_REPOSITORY / GH_TOKEN / BRANCH
"""
import os, re, json, base64, time, socket, subprocess, signal, urllib.request, urllib.error

REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
BRANCH = os.environ.get('BRANCH', 'main')
TOKEN = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN', '')
LOG = '/tmp/ssh_tunnel.log'
RENEW = 50 * 60          # 50 分钟主动重连（免费层 60 分钟到期）
API = 'https://api.github.com/repos/%s/contents/state/services.json' % REPO
H = {'Authorization': 'Bearer ' + TOKEN,
     'Accept': 'application/vnd.github+json',
     'X-GitHub-Api-Version': '2022-11-28',
     'User-Agent': 'openclaw-terminal-ssh-tunnel',
     'Content-Type': 'application/json'}
PROC = None


def req(m, body=None):
    u = API + ('?t=' + str(time.time()) if m == 'GET' else '')
    r = urllib.request.Request(u,
        data=json.dumps(body).encode() if body is not None else None,
        method=m, headers=H)
    try:
        with urllib.request.urlopen(r, timeout=40) as f:
            raw = f.read(); return f.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')
    except Exception:
        return 0, {}


def publish(host, port):
    """合并式写 ssh 字段，不覆盖别人写的 site/io/status。"""
    for a in range(7):
        st, j = req('GET')
        cur, sha = {}, None
        if st == 200:
            sha = j.get('sha')
            try: cur = json.loads(base64.b64decode(j['content']))
            except Exception: cur = {}
        cur['ssh'] = {
            'host': host, 'port': int(port), 'user': 'runner',
            'note': '真 SSH · 密码=你的访问口令 · 免费隧道约 60 分钟换一次地址',
            'expires_min': 60,
            'updated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        cur['version'] = int(time.time() * 1000)
        body = {'message': 'ssh: 隧道地址更新',
                'content': base64.b64encode(
                    json.dumps(cur, ensure_ascii=False, indent=2).encode()).decode(),
                'branch': BRANCH}
        if sha: body['sha'] = sha
        st2, _ = req('PUT', body)
        if st2 in (200, 201):
            print('ssh: published %s:%s' % (host, port), flush=True)
            return True
        time.sleep(2 + a)
    print('ssh: publish failed', flush=True)
    return False


def clear():
    """隧道断了：清空 ssh 字段，页面不再显示失效地址。"""
    for a in range(4):
        st, j = req('GET')
        if st != 200: return
        try: cur = json.loads(base64.b64decode(j['content']))
        except Exception: return
        cur.pop('ssh', None)
        cur['version'] = int(time.time() * 1000)
        body = {'message': 'ssh: 隧道断开',
                'content': base64.b64encode(
                    json.dumps(cur, ensure_ascii=False, indent=2).encode()).decode(),
                'branch': BRANCH, 'sha': j['sha']}
        st2, _ = req('PUT', body)
        if st2 in (200, 201): return
        time.sleep(2)
    return


def stop_proc():
    global PROC
    if PROC and PROC.poll() is None:
        try:
            os.killpg(os.getpgid(PROC.pid), signal.SIGTERM)
        except Exception:
            try: PROC.terminate()
            except Exception: pass
        try: PROC.wait(timeout=8)
        except Exception:
            try: os.killpg(os.getpgid(PROC.pid), signal.SIGKILL)
            except Exception: pass
    PROC = None


def ensure_key():
    """Pinggy 在无 SSH key 时会要密码；造一个空的避免交互卡住。"""
    d = os.path.expanduser('~/.ssh')
    k = os.path.join(d, 'id_ed25519')
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        if not os.path.isfile(k):
            subprocess.run(['ssh-keygen', '-t', 'ed25519', '-N', '', '-f', k],
                           timeout=30, capture_output=True)
    except Exception:
        pass


def resolvable(host, port):
    """免费隧道刚生成时 DNS 可能还没铺开；只发布真正解析得了的地址。"""
    for _ in range(4):
        try:
            socket.getaddrinfo(host, int(port))
            return True
        except Exception:
            time.sleep(8)
    return False


def one_round():
    """起一条隧道，抓到地址就发布；返回 (host, port, proc)。"""
    global PROC
    stop_proc()
    ensure_key()
    try:
        open(LOG, 'w').close()
    except Exception:
        pass
    cmd = ['ssh', '-p', '443', '-R0:localhost:22', '-T',
           '-o', 'StrictHostKeyChecking=no',
           '-o', 'UserKnownHostsFile=/dev/null',
           '-o', 'ServerAliveInterval=30',
           '-o', 'ServerAliveCountMax=3',
           '-o', 'ExitOnForwardFailure=yes',
           '-o', 'ConnectTimeout=20',
           'tcp@free.pinggy.io']
    lf = open(LOG, 'ab', buffering=0)
    PROC = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                            stdout=lf, stderr=subprocess.STDOUT,
                            start_new_session=True)
    host = port = None
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            txt = open(LOG, 'rb').read().decode('utf-8', 'replace')
        except Exception:
            txt = ''
        m = re.search(r'tcp://([a-zA-Z0-9.\-]+):(\d+)', txt)
        if m:
            host, port = m.group(1), m.group(2)
            break
        if PROC.poll() is not None:
            print('ssh: 隧道进程提前退出 rc=%s' % PROC.returncode, flush=True)
            break
        time.sleep(2)
    if not host:
        print('ssh: 没拿到地址，日志尾部: %s' % txt[-300:], flush=True)
        return None
    if not resolvable(host, port):
        print('ssh: 地址 %s:%s DNS 未生效，丢弃这一轮重连' % (host, port), flush=True)
        stop_proc()
        return None
    publish(host, port)
    return host, port, PROC


def main():
    if not TOKEN:
        print('ssh_tunnel: 缺 GH_TOKEN，退出', flush=True)
        return 1
    print('ssh_tunnel: 守护启动（真 SSH → VM:22）', flush=True)
    while True:
        r = one_round()
        if not r:
            clear()
            time.sleep(25)
            continue
        host, port, proc = r
        t0 = time.time()
        # 每 30 秒检查隧道是否还活着；50 分钟主动换一条（免费层 60 分钟到期）
        while time.time() - t0 < RENEW and proc.poll() is None:
            time.sleep(30)
        print('ssh: 续期重连（已跑 %d 分钟）' % int((time.time()-t0)/60), flush=True)
        clear()
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        stop_proc(); clear()
