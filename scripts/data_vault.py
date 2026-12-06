#!/usr/bin/env python3
"""全量数据「加密保险箱」。

公共仓库里只出现三个文件：
  state/vault/data.bin   AES-256-CBC(PBKDF2/200000/salt) 密文
  state/vault/data.mac   HMAC-SHA256 校验值
  state/vault/meta.json  明文元信息（时间 / 目录 / 大小 / 算法，无数据）

密钥只来自 GitHub Actions Secret：workflow 启动时由 restore.sh 写到
/run/community/key（tmpfs，VM 销毁即消失），不写进仓库任何文件、不注入
PTY 子进程。攻击者 clone 仓库只拿到密文，没有密钥解不开。

用法:
  python3 data_vault.py pack              # 打包+加密+推仓库（段末/段内每轮）
  python3 data_vault.py restore          # 下载+验签+解密+按原路径解回 /
  python3 data_vault.py build-local DIR  # 只生成本地三个文件（autosave 调用）
  python3 data_vault.py verify           # 只校验能否解开，不落盘
"""
import os, sys, json, base64, time, hashlib, hmac, subprocess, shutil
import urllib.request, urllib.error

REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
TOKEN = os.environ.get('GH_TOKEN', '')
BRANCH = os.environ.get('BRANCH', 'main')
SID = os.environ.get('GITHUB_RUN_ID', 'manual')
KEY_PATH = '/run/community/key'
REMOTE = 'state/vault'
ITER = 200000

# 只排除「换 VM 后由启动脚本自动重装/重拉」的大块，其余一律字节级保留：
#   runner 镜像自带工具链 .rustup/.cargo/.dotnet/.nvm（约 900MB，新机完全一样）
#   模型权重 5.2GB（GitHub 单文件装不下，由使用方自行安装/重拉）
#   npm 缓存 / 全局 node_modules（由 replay_install 的 npm 清单与 boot 重装）
# 这些都是可重建的，路径与内容换机后照样在；记忆/代码/配置/会话/插件全留。
EXCLUDES = [
    'home/runner/.rustup', 'home/runner/.cargo', 'home/runner/.dotnet',
    'home/runner/.nvm', 'home/runner/.gradle', 'home/runner/.m2',
    'home/runner/.ollama/models', 'home/runner/.npm/_cacache',
    'home/runner/.local/lib/node_modules',
    # runner 程序本体与 workflow 临时目录：换机后由平台重新下发，不是用户数据
    'home/runner/actions-runner', 'home/runner/.ghcup',
    'home/runner/work/_actions', 'home/runner/work/_temp',
    'home/runner/work/_PipelineMapping',
    '*.sock', '*.lock', '*.pid',
]

# 这些目录里的东西一律只以密文进仓库；明文扫描会跳过它们。
# 「全留」= 用户/程序写过的目录整棵收；只排除可重建的大块（见 EXCLUDES）。
VAULT_DIRS = [
    # 整棵家目录：应用的记忆 / 会话 / 配置 / 插件 / 它写的代码、
    # ~/work 工作区、~/.local 全局工具、~/.bashrc —— 一个不落，全部只以密文进仓库。
    '/home/runner',
    # 站外数据目录：应用若把项目写到这些地方，同样全收（不存在就跳过）。
    '/var/www', '/srv',
    '/opt/openclaw', '/opt/app', '/opt/data',
    # 证书 / 私钥类目录，也只走密文。
    '/etc/letsencrypt', '/etc/web/ssl', '/etc/ssl/1panel',
    '/opt/1panel/data/ssl', '/opt/1panel/ssl', '/opt/1panel/data/acme',
]

H = {'Authorization': 'Bearer ' + TOKEN,
     'Accept': 'application/vnd.github+json',
     'X-GitHub-Api-Version': '2022-11-28',
     'User-Agent': 'openclaw-terminal-vault',
     'Content-Type': 'application/json'}
API = 'https://api.github.com/repos/' + REPO


def load_key():
    k = os.environ.get('DATA_ENC_KEY', '').strip()
    if k:
        return k
    try:
        return open(KEY_PATH, 'r').read().strip()
    except Exception:
        pass
    try:
        return subprocess.check_output(['sudo', '-n', 'cat', KEY_PATH],
                                       timeout=10).decode().strip()
    except Exception:
        pass
    return ''


def gh(method, path, body=None, tries=4, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    for a in range(tries):
        try:
            r = urllib.request.Request(API + path, data=data, method=method, headers=H)
            with urllib.request.urlopen(r, timeout=timeout) as f:
                raw = f.read()
                return f.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {}
        except Exception:
            time.sleep(2 + a * 2)
    return 0, {}


def b64(raw):
    return base64.b64encode(raw).decode()


def build_local(outdir):
    """把 VAULT_DIRS 打成确定性 tar.gz → 加密 → 写 data.bin/data.mac/meta.json。"""
    key = load_key()
    if not key:
        print('vault: NO KEY —— 跳过本次加密（明文目录已被 autosave 排除，不会泄露）', flush=True)
        return False
    dirs = [d for d in VAULT_DIRS if os.path.isdir(d)]
    rels = [d.lstrip('/') for d in dirs]
    os.makedirs(outdir, exist_ok=True)
    tgz = os.path.join(outdir, '_plain.tar.gz')
    kf = os.path.join(outdir, '_key')
    with open(kf, 'w') as f:
        f.write(key)
    os.chmod(kf, 0o600)
    try:
        if rels:
            exc = ' '.join("--exclude='%s'" % e for e in EXCLUDES)
            cmd = ("set -o pipefail; sudo -n tar --sort=name --mtime='@0' "
                   "--owner=0 --group=0 --numeric-owner " + exc + " "
                   "-C / -cf - " + ' '.join("'%s'" % r for r in rels)
                   + " 2>/dev/null | gzip -n -6 > '%s'" % tgz)
            r = subprocess.run(['bash', '-c', cmd], capture_output=True,
                               text=True, timeout=300)
            if r.returncode not in (0, 1):
                print('vault: tar rc=%d %s' % (r.returncode, r.stderr[-200:]), flush=True)
                return False
        else:
            subprocess.run(['bash', '-c',
                            "tar -cf - --files-from /dev/null | gzip -n -6 > '%s'" % tgz],
                           check=True, timeout=60)
        enc = os.path.join(outdir, 'data.bin')
        r = subprocess.run(['openssl', 'enc', '-aes-256-cbc', '-md', 'sha256',
                            '-pbkdf2', '-iter', str(ITER), '-salt',
                            '-in', tgz, '-out', enc, '-pass', 'file:' + kf],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            print('vault: enc fail %s' % r.stderr[-200:], flush=True)
            return False
        data = open(enc, 'rb').read()
        open(os.path.join(outdir, 'data.mac'), 'wb').write(
            hmac.new(key.encode(), data, hashlib.sha256).digest())
        meta = {
            'v': 1,
            'alg': 'AES-256-CBC + PBKDF2-SHA256(200000) + random salt + HMAC-SHA256',
            'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'session_id': SID,
            'dirs': dirs,
            'plain_bytes': os.path.getsize(tgz),
            'enc_bytes': len(data),
            'key_source': 'GitHub Actions Secret DATA_ENC_KEY',
            'note': '本目录下只有密文；明文只存在于 VM 的 /run/community/key 与内存里',
        }
        with open(os.path.join(outdir, 'meta.json'), 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        print('vault: packed %d dirs / %d bytes plain -> %d bytes cipher'
              % (len(dirs), meta['plain_bytes'], len(data)), flush=True)
        return True
    finally:
        for p in (tgz, kf):
            try:
                os.remove(p)
            except OSError:
                pass


def push(outdir):
    if not TOKEN:
        print('vault: no GH_TOKEN', flush=True)
        return False
    # 手动 pack 写单文件；清掉分片索引，fetch 才会回退到单文件 data.bin
    st, j = gh('GET', '/contents/' + REMOTE + '/parts.json?t=' + str(time.time()), tries=2)
    if st == 200 and j.get('sha'):
        gh('DELETE', '/contents/' + REMOTE + '/parts.json',
           {'message': 'vault: drop parts index', 'sha': j['sha'], 'branch': BRANCH})
    ok = True
    for fn in ('data.bin', 'data.mac', 'meta.json'):
        raw = open(os.path.join(outdir, fn), 'rb').read()
        path = REMOTE + '/' + fn
        body = {'message': 'vault: 加密快照 ' + fn,
                'content': b64(raw), 'branch': BRANCH}
        for a in range(4):
            st, j = gh('GET', '/contents/' + path + '?t=' + str(time.time()), tries=2)
            if st == 200:
                body['sha'] = j['sha']
            else:
                body.pop('sha', None)
            st, j = gh('PUT', '/contents/' + path, body)
            if st in (200, 201):
                print('vault: pushed %s (%d bytes)' % (fn, len(raw)), flush=True)
                break
            time.sleep(2)
        else:
            ok = False
            print('vault: push FAILED %s' % fn, flush=True)
    return ok


def fetch():
    """必须走 Git Blob API：Contents API 会把二进制 data.mac 文本化，
    32 字节校验值会被读成 51 字节乱码，验签必然失败。"""
    st, ref = gh('GET', '/git/ref/heads/' + BRANCH)
    if st != 200:
        return None
    st, cm = gh('GET', '/git/commits/' + ref['object']['sha'])
    if st != 200:
        return None
    st, tr = gh('GET', '/git/trees/' + cm['tree']['sha'] + '?recursive=1')
    if st != 200:
        return None
    shas = {e['path']: e['sha'] for e in tr.get('tree', [])
            if e['type'] == 'blob' and e['path'].startswith(REMOTE + '/')}

    def blob(sha):
        st, b = gh('GET', '/git/blobs/' + sha)
        if st != 200:
            return None
        return (base64.b64decode(b['content']) if b.get('encoding') == 'base64'
                else b.get('content', '').encode())

    out = {}
    # 分片格式（autosave 产出的标准格式）：parts.json 记录片数，逐片合并成 data.bin。
    # GitHub 单 blob 上限 ~100MB，分片后「全留」目录再大也不会写不进仓库。
    if REMOTE + '/parts.json' in shas:
        idx_raw = blob(shas[REMOTE + '/parts.json'])
        if not idx_raw:
            return None
        n = int(json.loads(idx_raw.decode()).get('n', 0))
        buf = b''
        for i in range(n):
            sha = shas.get(REMOTE + '/data.bin.part_%03d' % i)
            part = blob(sha) if sha else None
            if part is None:
                return None
            buf += part
        out['data.bin'] = buf
    else:
        # 兼容旧的单文件格式
        sha = shas.get(REMOTE + '/data.bin')
        if not sha:
            return None
        out['data.bin'] = blob(sha)
    for fn in ('data.mac', 'meta.json'):
        sha = shas.get(REMOTE + '/' + fn)
        if not sha:
            return None
        v = blob(sha)
        if v is None:
            return None
        out[fn] = v
    return out


def decrypt_bytes(files, key):
    if not hmac.compare_digest(
            hmac.new(key.encode(), files['data.bin'], hashlib.sha256).digest(),
            files['data.mac']):
        print('vault: HMAC 校验失败 —— 密文被改过或密钥不对，拒绝解密', flush=True)
        return None
    kf = '/tmp/.vault_key_%d' % os.getpid()
    ef = '/tmp/.vault_bin_%d' % os.getpid()
    try:
        with open(kf, 'w') as f:
            f.write(key)
        os.chmod(kf, 0o600)
        with open(ef, 'wb') as f:
            f.write(files['data.bin'])
        r = subprocess.run(['openssl', 'enc', '-d', '-aes-256-cbc', '-md', 'sha256',
                            '-pbkdf2', '-iter', str(ITER), '-in', ef,
                            '-pass', 'file:' + kf],
                           capture_output=True, timeout=300)
        if r.returncode != 0 or not r.stdout:
            print('vault: 解密失败 %s' % r.stderr[-200:].decode(errors='replace'), flush=True)
            return None
        return r.stdout
    finally:
        for p in (kf, ef):
            try:
                os.remove(p)
            except OSError:
                pass


def restore():
    key = load_key()
    if not key:
        print('vault: NO KEY —— 跳过解密（首次空环境正常）', flush=True)
        return False
    files = fetch()
    if files is None:
        print('vault: 仓库里没有加密包，跳过解密', flush=True)
        return False
    plain = decrypt_bytes(files, key)
    if plain is None:
        return False
    p = subprocess.run(['sudo', '-n', 'tar', 'xzf', '-', '-C', '/'],
                       input=plain, capture_output=True, timeout=300)
    if p.returncode not in (0, 1):
        print('vault: 解包失败 %s' % p.stderr[-200:].decode(errors='replace'), flush=True)
        return False
    n = subprocess.run(['tar', 'tzf', '-'], input=plain,
                       capture_output=True).stdout.count(b'\n')
    meta = json.loads(files['meta.json'])
    print('vault: RESTORED %d members from %s (%s)'
          % (n, meta.get('created_at', '?'), meta.get('alg', '?')), flush=True)
    try:
        with open('/tmp/vault_result.json', 'w') as f:
            json.dump({'files': n, 'at': meta.get('created_at', ''),
                       'dirs': meta.get('dirs', []), 'restored_at': time.time()}, f)
    except Exception:
        pass
    return True


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'pack'
    if cmd == 'build-local':
        out = sys.argv[2] if len(sys.argv) > 2 else '/tmp/vault_out'
        return 0 if build_local(out) else 1
    if cmd == 'pack':
        out = '/tmp/vault_pack_%d' % os.getpid()
        try:
            if not build_local(out):
                return 1
            return 0 if push(out) else 1
        finally:
            shutil.rmtree(out, ignore_errors=True)
    if cmd == 'restore':
        return 0 if restore() else 1
    if cmd == 'verify':
        key = load_key()
        files = fetch()
        if not key or files is None:
            print('vault: verify 缺密钥或缺包', flush=True)
            return 1
        plain = decrypt_bytes(files, key)
        if plain is None:
            return 1
        n = subprocess.run(['tar', 'tzf', '-'], input=plain,
                           capture_output=True).stdout.count(b'\n')
        print('vault: VERIFY OK %d members' % n, flush=True)
        return 0
    print('usage: data_vault.py pack|restore|verify|build-local DIR', flush=True)
    return 2


if __name__ == '__main__':
    sys.exit(main())
