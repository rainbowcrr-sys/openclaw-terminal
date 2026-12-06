"""把 VM 上「真正需要持久化的一切」打成快照，分片提交进仓库。

不打包 /proc /sys /dev /run 等虚拟文件系统，也不打包 runner 镜像自带的
/usr（几 GB，接力后新镜像本来就有）。1Panel 版打的是：
  /opt/1panel（面板配置、网站、数据库）  /etc  /root  /srv
  dpkg 已装清单  crontab  docker/systemd 清单
宝塔 /www 及其 484MB 快照已整体删除，不再打包。
分片 4MB，用 Git Blob API（不受 Contents API 1MB 限制），最后一次性
tree+commit+ref 提交，避免几十次 PUT 互相 409。

用法（建议后台跑）：nohup python3 scripts/snapshot.py > /tmp/snap.log 2>&1 &
env: GITHUB_REPOSITORY / GH_TOKEN / GITHUB_RUN_ID
"""
import os, sys, json, base64, time, glob, subprocess, urllib.request, urllib.error

REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
TOKEN = os.environ.get('GH_TOKEN', '')
BRANCH = os.environ.get('BRANCH', 'main')
SID = os.environ.get('GITHUB_RUN_ID', str(int(time.time())))
PREFIX = 'state/snapshot'
CHUNK = 4 * 1024 * 1024
H = {'Authorization': 'Bearer ' + TOKEN, 'Accept': 'application/vnd.github+json',
     'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'openclaw-terminal-snapshot',
     'Content-Type': 'application/json'}
API = 'https://api.github.com/repos/' + REPO

def req(method, path, body=None, tries=6):
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for a in range(tries):
        try:
            r = urllib.request.Request(API + path, data=data, method=method, headers=H)
            with urllib.request.urlopen(r, timeout=120) as f:
                raw = f.read()
                return f.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            try: j = json.loads(raw)
            except Exception: j = {'message': raw[:200].decode(errors='replace')}
            if e.code in (409, 422) and a < tries - 1:
                time.sleep(2 + a * 2); continue
            return e.code, j
        except Exception as e:
            last = e; time.sleep(2 + a * 2)
    print('net err', last, flush=True)
    return 0, {}

def b64(raw):
    return base64.b64encode(raw).decode()

def collect_meta():
    """软件/服务清单：接力后用于核对与按需重放（不存镜像层，太大）"""
    out = {}
    cmds = {
        'dpkg': "dpkg --get-selections 2>/dev/null | grep -v deinstall",
        'pip': "python3 -m pip list --format=freeze 2>/dev/null | head -200",
        'docker_images': "docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}' 2>/dev/null | head -100",
        'crontab': "crontab -l 2>/dev/null",
        'systemd': "ls /etc/systemd/system/*.service 2>/dev/null",
        'ports': "ss -lntp 2>/dev/null | head -40",
        'kernel': "uname -a",
    }
    for k, c in cmds.items():
        try: out[k] = subprocess.check_output(['bash', '-c', c], timeout=25).decode(errors='replace')
        except Exception as e: out[k] = '(' + str(e)[:80] + ')'
    return out

def build_tar():
    # 1Panel 版：只打「你会改动、且接力会丢」的东西。
    # /opt/1panel = 面板配置/数据库/网站；宝塔 /www 已整体删除不再打包。
    # /usr /home/runner 是 runner 镜像自带（几 GB），接力后新镜像本来就有。
    paths = []
    for p in ['/opt/1panel', '/etc', '/root', '/srv']:
        if os.path.exists(p): paths.append(p)
    excl = [
        '/opt/1panel/log/*', '/opt/1panel/tmp/*', '/opt/1panel/cache/*',
        '/root/.cache/*', '/root/.npm/*', '/root/.rustup/*', '/root/.cargo/*',
        '/root/.local/share/*', '/root/go/*',
        '/etc/ssl/private', '/etc/ssl/private/*',
        '*.pyc', '__pycache__', '*.swap', '*.tmp', '*.log',
    ]
    # /etc/shadow、/root 等需要 root 才能读；runner 有免密 sudo
    cmd = ['sudo', '-n', 'tar', 'czf', '/tmp/vm_snapshot.tar.gz',
           '--warning=no-file-changed', '--warning=no-file-removed']
    for e in excl: cmd += ['--exclude=' + e]
    cmd += paths
    print('tar paths:', paths, flush=True)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
    if r.returncode not in (0, 1):   # tar 1 = 有文件变化，仍产出可用包
        print('tar rc', r.returncode, r.stderr[-600:], flush=True)
        return False
    subprocess.run(['sudo', '-n', 'chmod', '644', '/tmp/vm_snapshot.tar.gz'],
                   capture_output=True, timeout=30)
    size = os.path.getsize('/tmp/vm_snapshot.tar.gz')
    print('tar size: %.1f MB' % (size / 1048576), flush=True)
    return size > 0

def main():
    if not TOKEN:
        print('no GH_TOKEN', flush=True); return 1
    ts = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    snap_id = ts + '-' + str(SID)[-6:]
    print('snapshot id:', snap_id, flush=True)

    ok = build_tar()
    meta = collect_meta()
    if not ok: print('tar failed, abort', flush=True); return 1

    raw = open('/tmp/vm_snapshot.tar.gz', 'rb').read()
    parts = [raw[i:i + CHUNK] for i in range(0, len(raw), CHUNK)]
    print('parts:', len(parts), flush=True)

    # 1) 每个分片一个 blob
    tree = []
    for i, p in enumerate(parts):
        st, j = req('POST', '/git/blobs', {'content': b64(p), 'encoding': 'base64'})
        if st not in (200, 201) or 'sha' not in j:
            print('blob fail', i, st, str(j)[:150], flush=True); return 1
        tree.append({'path': '%s/%s/part_%03d' % (PREFIX, snap_id, i),
                     'mode': '100644', 'type': 'blob', 'sha': j['sha']})
        if i % 5 == 0: print('  blob', i + 1, '/', len(parts), flush=True)

    manifest = {
        'id': snap_id, 'session_id': SID, 'created_at': ts,
        'bytes': len(raw), 'parts': len(parts), 'chunk': CHUNK,
        'part_prefix': '%s/%s/part_' % (PREFIX, snap_id),
        'format': 'tar.gz split', 'restore_to': '/',
        'contains': ['/opt/1panel（1Panel 配置+网站+数据库）', '/etc', '/root', '/srv',
                     'dpkg / pip / docker / crontab / 端口清单'],
        'meta': meta,
    }
    mb = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
    st, j = req('POST', '/git/blobs', {'content': b64(mb), 'encoding': 'base64'})
    if st not in (200, 201): print('manifest blob fail', st, flush=True); return 1
    tree.append({'path': '%s/manifest.json' % PREFIX, 'mode': '100644',
                 'type': 'blob', 'sha': j['sha']})

    # 2) 只保留最近 2 份快照：删掉更早的 part 文件
    st, old = req('GET', '/contents/%s?ref=%s&t=%s' % (PREFIX, BRANCH, time.time()))
    if st == 200 and isinstance(old, list):
        dirs = sorted([x['name'] for x in old if x['type'] == 'dir'])
        # 一份全量快照几百 MB，只留最近 1 份，避免撑到仓库软上限
        for d in dirs[:-1]:
            st2, files = req('GET', '/contents/%s/%s?ref=%s' % (PREFIX, d, BRANCH))
            if st2 == 200 and isinstance(files, list):
                for f in files:
                    tree.append({'path': '%s/%s/%s' % (PREFIX, d, f['name']),
                                 'mode': '100644', 'type': 'blob', 'sha': None})
                print('  prune old', d, flush=True)

    # 3) 一次 tree + commit + ref（409 就重取 head 再来）
    for attempt in range(6):
        st, ref = req('GET', '/git/ref/heads/' + BRANCH)
        if st != 200: print('ref fail', st, flush=True); return 1
        head = ref['object']['sha']
        st, commit = req('GET', '/git/commits/' + head)
        base_tree = commit['tree']['sha'] if st == 200 else None
        body = {'tree': tree}
        if base_tree: body['base_tree'] = base_tree
        st, nt = req('POST', '/git/trees', body)
        if st not in (200, 201): print('tree fail', st, str(nt)[:200], flush=True); return 1
        st, nc = req('POST', '/git/commits', {
            'message': 'snapshot: VM 全量数据 %s (%d parts, %.1f MB)'
                       % (snap_id, len(parts), len(raw) / 1048576),
            'tree': nt['sha'], 'parents': [head]})
        if st not in (200, 201): print('commit fail', st, flush=True); return 1
        st, rr = req('PATCH', '/git/refs/heads/' + BRANCH, {'sha': nc['sha'], 'force': False})
        if st == 200:
            print('SNAPSHOT OK id=%s parts=%d bytes=%d commit=%s'
                  % (snap_id, len(parts), len(raw), nc['sha'][:7]), flush=True)
            return 0
        print('ref conflict, retry', attempt, st, flush=True)
        time.sleep(2 + attempt * 2)
    print('SNAPSHOT FAILED', flush=True)
    return 1

if __name__ == '__main__':
    sys.exit(main())
