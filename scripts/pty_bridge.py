"""常驻 Ubuntu PTY。
输出：lines + 未换行的 tail 全量推到 state/live/session.json（半行提示也能显示）
输入：页面写 state/in/<seq>_<rnd>.json，本桥按序喂进 PTY（含 \\x03 = Ctrl+C）
"""
import os, pty, select, termios, fcntl, struct, time, json, base64, subprocess, random
import urllib.request, urllib.error, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# 低延迟快通道：VM 本地 HTTP 服务（127.0.0.1:8088），由 cloudflared 隧道 + Worker 同域反代。
# 页面长轮询 /io/out、POST /io/in，直接读写同一个 PTY fd，不经过仓库 commit。
IO_PORT = 8088
io_fd = [None]
out_version = 0

# 本轮随机时长 60~180 分钟（1~3 小时）；预热窗口固定 15 分钟且完全含在段内。
# 60 分钟 -> 第 45 分钟开影子机；180 分钟 -> 第 165 分钟开影子机。
DUR_MIN = random.randint(60, 180)
PREP_MIN = 15
PREP_AT = DUR_MIN - PREP_MIN          # 派发影子机（段内）
FINAL_AT = DUR_MIN - 5                # 强制最后一次同步（段内）
HOLD_MIN = 8                          # 段外保温，等新机 ready（"超时一点"）

REPO = os.environ['GITHUB_REPOSITORY']
TOKEN = os.environ['GH_TOKEN']
BRANCH = os.environ.get('BRANCH', 'main')
SID = os.environ.get('GITHUB_RUN_ID', 'session')
LIVE = 'state/live/session.json'
INDIR = 'state/in'
API = 'https://api.github.com/repos/' + REPO + '/contents/'
H = {
    'Authorization': 'Bearer ' + TOKEN,
    'Accept': 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
    'User-Agent': 'openclaw-terminal-pty',
    'Content-Type': 'application/json',
}

def req(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers=H)
    last = None
    for a in range(4):
        try:
            with urllib.request.urlopen(r, timeout=25) as f:
                raw = f.read()
                return f.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            try: j = json.loads(raw)
            except Exception: j = {}
            return e.code, j
        except Exception as e:
            last = e; time.sleep(2 + a * 2)
    print('net err', last, flush=True)
    return 0, {}

def get(path):
    st, j = req('GET', API + path + '?t=' + str(time.time()))
    if st == 200 and 'content' in j:
        try: return j['sha'], json.loads(base64.b64decode(j['content']))
        except Exception: pass
    return None, {}

def put(path, obj, sha=None):
    body = {'message': 'pty: live',
            'content': base64.b64encode(json.dumps(obj, ensure_ascii=False).encode()).decode(),
            'branch': BRANCH}
    if not sha: sha = get(path)[0]
    if sha: body['sha'] = sha
    for attempt in range(3):
        st, j = req('PUT', API + path, body)
        if st in (200, 201): return (j.get('content') or {}).get('sha') or sha
        sha = get(path)[0]
        if sha: body['sha'] = sha
        time.sleep(1)
    print('put failed', st, str(j)[:200], flush=True)
    return sha

alive = True
lines = []          # 兼容旧页面/仓库兜底：按行切好的文本
tail = b''          # 当前行未换行部分
chunks = []         # 原始字节增量 (seq, bytes)，新前端按 since 取，TUI 序列不丢
STREAM_MAX = 262144
dirty = True        # 启动即推一帧，确保页面马上能看到新会话
live_sha = None
lock = threading.Lock()

def writer():
    """仓库通道只作兜底/历史：10 秒一次。低延迟走 io_server，不依赖这里。"""
    global dirty, live_sha
    while alive:
        time.sleep(10)
        try:
            with lock:
                if not dirty: continue
                snap = lines[-1999:]
                cur_tail = tail.decode('utf-8', 'replace')
                inc = b''.join(c[1] for c in chunks[-64:])
                dirty = False
            payload = {'session_id': SID, 'lines': snap, 'tail': cur_tail,
                       'data': base64.b64encode(inc).decode(),
                       'at': time.time(), 'dur_min': DUR_MIN}
            live_sha = put(LIVE, payload, live_sha)
        except Exception as e:
            dirty = True
            print('writer err', e, flush=True)

def norm_input(raw):
    # Real terminal Enter = CR. raw-mode TUIs reject LF.
    # Canonical shell converts CR->NL via ICRNL below.
    # Single-key LF/CRLF from old pages is normalized to CR;
    # multi-line paste is left untouched.
    return b'\r' if raw in (b'\n', b'\r\n') else raw


def append(data):
    global tail, dirty, out_version
    with lock:
        # 原始字节增量先留一份：按行切会破坏 TUI 的光标重绘序列
        chunks.append((out_version + 1, bytes(data)))
        while len(chunks) > 512 or sum(len(c[1]) for c in chunks) > STREAM_MAX:
            chunks.pop(0)
        tail += data
        while b'\n' in tail:
            ln, tail = tail.split(b'\n', 1)
            lines.append(ln.decode('utf-8', 'replace'))
        if len(tail) > 16384:
            lines.append(tail.decode('utf-8', 'replace')); tail = b''
        out_version += 1
        dirty = True

def reader(fd):
    while alive:
        try:
            r, _, _ = select.select([fd], [], [], 0.3)
            if not r: continue
            try:
                d = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not d: break
            append(d)
        except OSError as e:
            print('reader err', e, flush=True)
            time.sleep(0.3)

def seq_of(name):
    try: return int(name.split('_', 1)[0])
    except Exception: return -1

def poller(fd):
    """按 seq 顺序处理页面写的独立输入文件，不丢、不冲突。"""
    global last_seq
    while alive:
        time.sleep(1.5)
        try:
            st, j = req('GET', API + INDIR + '?t=' + str(time.time()))
            if st != 200 or not isinstance(j, list): continue
            todo = sorted([x for x in j
                           if x.get('name','').endswith('.json') and seq_of(x['name']) > last_seq],
                          key=lambda x: seq_of(x['name']))
            for it in todo:
                s = seq_of(it['name'])
                st2, f = req('GET', API + INDIR + '/' + it['name'] + '?t=' + str(time.time()))
                if st2 != 200 or 'content' not in f: continue
                try:
                    obj = json.loads(base64.b64decode(f['content']))
                    raw = base64.b64decode(obj.get('data', ''))
                except Exception:
                    raw = b''
                if raw:
                    # 非交互 bash 以 LF 结束命令行；把键盘发来的 CR 统一成 LF
                    raw = norm_input(raw)
                    try: os.write(fd, raw)
                    except BlockingIOError:
                        time.sleep(0.1); os.write(fd, raw)
                    except OSError: pass
                last_seq = s
        except Exception as e:
            print('poll err', e, flush=True)
        time.sleep(0.2)

def gc_inputs():
    """定期把已消费的 stdin 文件批量删掉，避免 state/in/ 堆到 GitHub 目录 1000 文件上限。
    只删 seq <= last_seq（已喂进 PTY）的，用 Git Tree API 一次提交，不与逐条 PUT 抢 sha。"""
    GIT = 'https://api.github.com/repos/' + REPO + '/git/'
    while alive:
        time.sleep(180)
        try:
            st, j = req('GET', API + INDIR + '?t=' + str(time.time()))
            if st != 200 or not isinstance(j, list):
                continue
            old = [x['name'] for x in j
                   if isinstance(x, dict) and x.get('name', '').endswith('.json')
                   and seq_of(x['name']) <= last_seq][:300]
            if len(old) < 20:
                continue
            for attempt in range(4):
                st, ref = req('GET', GIT + 'ref/heads/' + BRANCH)
                if st != 200:
                    break
                head = ref['object']['sha']
                st, cm = req('GET', GIT + 'commits/' + head)
                tree = [{'path': INDIR + '/' + n, 'mode': '100644',
                         'type': 'blob', 'sha': None} for n in old]
                st, nt = req('POST', GIT + 'trees',
                             {'base_tree': cm['tree']['sha'], 'tree': tree})
                if st not in (200, 201):
                    break
                st, nc = req('POST', GIT + 'commits', {
                    'message': 'pty: gc %d consumed stdin files' % len(old),
                    'tree': nt['sha'], 'parents': [head]})
                if st not in (200, 201):
                    break
                st, _ = req('PATCH', GIT + 'refs/heads/' + BRANCH,
                            {'sha': nc['sha'], 'force': False})
                if st == 200:
                    print('gc inputs: removed %d' % len(old), flush=True)
                    break
                time.sleep(2)
        except Exception as e:
            print('gc err', e, flush=True)


class IOHandler(BaseHTTPRequestHandler):
    """同域经 Worker 反代过来的终端 I/O。

    GET  /io/out?since=N  长轮询：有输出立刻返回全量屏幕（最多挂 3 秒）
    POST /io/in           直接把字节写进 PTY fd，不落仓库
    GET  /io/ping         健康检查
    """
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        try:
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store, no-cache')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_OPTIONS(self):
        self._send(200, {'ok': True})

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == '/io/ping':
            return self._send(200, {'ok': True, 'session_id': SID,
                                    'dur_min': DUR_MIN, 'seq': out_version})
        if u.path != '/io/out':
            return self._send(404, {'ok': False})
        try:
            since = int(parse_qs(u.query).get('since', ['0'])[0])
        except Exception:
            since = 0
        deadline = time.time() + 3.0
        payload = None
        while time.time() < deadline:
            with lock:
                if out_version > since:
                    inc = b''.join(c[1] for c in chunks if c[0] > since)
                    payload = {
                        'seq': out_version,
                        'data': base64.b64encode(inc).decode(),
                        'lines': lines[-1999:],
                        'tail': tail.decode('utf-8', 'replace'),
                        'session_id': SID,
                        'dur_min': DUR_MIN,
                        'at': time.time(),
                    }
                    break
            time.sleep(0.02)
        if payload is None:
            payload = {'seq': out_version, 'keep': True,
                       'session_id': SID, 'dur_min': DUR_MIN}
        self._send(200, payload)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == '/io/resize':
            try:
                n = int(self.headers.get('Content-Length', '0'))
                obj = json.loads(self.rfile.read(n) or b'{}')
                cols = max(20, min(400, int(obj.get('cols', 80))))
                rows = max(5, min(200, int(obj.get('rows', 24))))
                if io_fd[0] is not None:
                    fcntl.ioctl(io_fd[0], termios.TIOCSWINSZ,
                                struct.pack('HHHH', rows, cols, 0, 0))
                return self._send(200, {'ok': True, 'cols': cols, 'rows': rows})
            except Exception as e:
                return self._send(200, {'ok': False, 'err': str(e)})
        if u.path != '/io/in':
            return self._send(404, {'ok': False})
        raw = b''
        try:
            n = int(self.headers.get('Content-Length', '0'))
            obj = json.loads(self.rfile.read(n) or b'{}')
            raw = base64.b64decode(obj.get('data', ''))
        except Exception:
            pass
        if raw and io_fd[0] is not None:
            raw = norm_input(raw)
            try:
                os.write(io_fd[0], raw)
            except BlockingIOError:
                time.sleep(0.05)
                try: os.write(io_fd[0], raw)
                except OSError: pass
            except OSError:
                pass
        self._send(200, {'ok': True})


def io_server():
    srv = ThreadingHTTPServer(('127.0.0.1', IO_PORT), IOHandler)
    srv.daemon_threads = True
    print('io_server listening 127.0.0.1:%d' % IO_PORT, flush=True)
    try:
        srv.serve_forever(poll_interval=0.2)
    except Exception as e:
        print('io_server err', e, flush=True)


def dispatch_standby():
    """本轮 DUR-15 分钟：拉起影子机预热，和旧机并存到段末。"""
    time.sleep(PREP_AT * 60)
    try:
        sha, _ = get('state/standby_dispatch.json')
        put('state/standby_dispatch.json',
            {'by': str(SID), 'at': time.time(), 'prev_run_id': str(SID)}, sha)
    except Exception as e:
        print('standby mark err', e, flush=True)
    try:
        url = ('https://api.github.com/repos/%s/actions/workflows/standby.yml/dispatches'
               % REPO)
        body = json.dumps({'ref': BRANCH,
                           'inputs': {'prev_run_id': str(SID)}}).encode()
        r = urllib.request.Request(url, data=body, method='POST', headers=H)
        with urllib.request.urlopen(r, timeout=30) as f:
            print('standby dispatched HTTP %s' % f.status, flush=True)
    except Exception as e:
        print('standby dispatch err', e, flush=True)


def finalize():
    """DUR-5 分钟：强制落盘 + 最后一次全量快照（不受时间锁挡），然后换新 VM。
    status 交给影子机写：它起隧道时标 switching、健康检查绿后写 ready。"""
    print('finalize: sync + 最后一次全量同步', flush=True)
    try:
        subprocess.run(['bash', '-c', 'sync'], timeout=30)
    except Exception:
        pass
    try:
        subprocess.run(['bash', '-c',
                        'sudo -n -E python3 /tmp/autosave.py --once 2>&1 | tail -n 3'],
                       timeout=300)
    except Exception as e:
        print('finalize snapshot err', e, flush=True)


def finalize_thread():
    time.sleep(FINAL_AT * 60)
    finalize()


# 基线：接力后的新会话不重放历史输入
st0, listing = req('GET', API + INDIR + '?t=' + str(time.time()))
last_seq = max([seq_of(x['name']) for x in listing], default=0) if isinstance(listing, list) else 0
print('bridge start sid=%s baseline_seq=%s dur=%dmin prep_at=%dmin final_at=%dmin hold=%dmin'
      % (SID, last_seq, DUR_MIN, PREP_AT, FINAL_AT, HOLD_MIN), flush=True)
threading.Thread(target=dispatch_standby, daemon=True).start()
threading.Thread(target=finalize_thread, daemon=True).start()

UBUNTU_PS1 = (
    r'\[\e]0;\u@\h: \w\a\]${debian_chroot:+($debian_chroot)}'
    r'\[\033[01;32m\]\u@\h\[\033[00m\]:\[\033[01;34m\]\w\[\033[00m\]\$ '
)

def start_autosave():
    """自动保存守护在 PTY 之外启动。
    终端开机就是干净的 Ubuntu 彩色提示符，不回显任何启动命令、不打印任何横幅。
    这里只由主会话调用（standby 不经过此分支），避免两台 VM 并发写快照。"""
    hdr = {'Authorization': 'Bearer ' + TOKEN,
           'Accept': 'application/vnd.github.raw',
           'User-Agent': 'openclaw-terminal-pty'}
    for name, dest in (('scripts/autosave.py', '/tmp/autosave.py'),
                       ('scripts/data_vault.py', '/tmp/data_vault.py')):
        try:
            u = API + name + '?ref=' + BRANCH + '&t=' + str(time.time())
            with urllib.request.urlopen(urllib.request.Request(u, headers=hdr), timeout=30) as f:
                open(dest, 'wb').write(f.read())
        except Exception as e:
            print('autosave download err', name, e, flush=True)
    try:
        with open('/tmp/autosave.env', 'w') as f:
            f.write('GH_TOKEN=%s\nGITHUB_REPOSITORY=%s\nBRANCH=%s\nGITHUB_RUN_ID=%s\n'
                    % (TOKEN, REPO, BRANCH, SID))
    except Exception as e:
        print('autosave env err', e, flush=True)
    try:
        if os.path.getsize('/tmp/autosave.py') > 0:
            logf = open('/tmp/autosave.log', 'ab')
            subprocess.Popen(
                ['setsid', 'bash', '-c',
                 'while true; do sudo -n -E python3 /tmp/autosave.py --watch; sleep 10; done'],
                stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True)
            print('autosave daemon started outside PTY', flush=True)
    except Exception as e:
        print('autosave daemon err', e, flush=True)
    # 双保险：restore.sh 已拉起自愈守护；万一被 step 清理，这里再拉一次
    # （守护内部用 /tmp 锁自检，重复调用直接退出，不会产生第二个实例）
    try:
        a = '/home/runner/autostart/rb_openclaw_boot.sh'
        if os.path.isfile(a):
            subprocess.Popen(['setsid', 'bash', a], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            print('openclaw boot watchdog ensured', flush=True)
    except Exception as e:
        print('boot watchdog err', e, flush=True)

pid, fd = pty.fork()
if pid == 0:
    # 真 Ubuntu 交互终端：256 色、彩色 PS1、标准作业控制。零启动横幅。
    os.environ['PS1'] = UBUNTU_PS1
    os.environ['TERM'] = 'xterm-256color'
    os.environ['COLORTERM'] = 'truecolor'
    os.environ['DEBIAN_FRONTEND'] = 'noninteractive'
    os.environ['LS_COLORS'] = ('di=01;34:ln=01;36:ex=01;32:*.tar=01;31:*.gz=01;31:'
                               '*.py=01;33:*.js=01;33:*.md=01;36:*.html=01;35')
    try:
        os.chdir(os.environ.get('GITHUB_WORKSPACE') or os.path.expanduser('~'))
    except OSError:
        pass
    os.execv('/bin/bash', ['bash', '--noprofile', '--norc', '-i'])

try:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
except Exception:
    pass
os.set_blocking(fd, False)
try:
    _a = termios.tcgetattr(fd)
    _a[0] |= termios.ICRNL
    termios.tcsetattr(fd, termios.TCSANOW, _a)
except Exception:
    pass
io_fd[0] = fd
threading.Thread(target=io_server, daemon=True).start()
threading.Thread(target=reader, args=(fd,), daemon=True).start()
threading.Thread(target=writer, daemon=True).start()
threading.Thread(target=poller, args=(fd,), daemon=True).start()
threading.Thread(target=gc_inputs, daemon=True).start()
start_autosave()

end = time.time() + DUR_MIN * 60
while alive and time.time() < end:
    time.sleep(5)
# 段末保温：给影子机写完 ready 的余量，旧机晚一点退场
print('bridge holding %d min for standby takeover' % HOLD_MIN, flush=True)
time.sleep(HOLD_MIN * 60)
alive = False
time.sleep(2)
print('bridge end', flush=True)
