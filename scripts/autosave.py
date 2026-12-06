"""全自动持久化 watcher —— 用户什么都不用做。

- 每 INTERVAL 秒扫一遍「用户目录 + 软件会写入的目录」：~/, /opt（整个软件安装区，
  缓存目录排除）, /www, /var/www, /srv, /etc 下软件配置子目录, 数据库数据目录
- 不扫系统镜像层：/usr 主体、/usr/local（849MB 自带）、/proc /sys /dev /run、
  /opt/hostedtoolcache、work checkout
- 指纹没变 → 不提交；变了 → 确定性 tar.gz（gzip -n / --sort=name /
  --mtime=@0，内容不变时 blob 完全复用，仓库不涨）→ 4MB 分片 → Git
  Blob API → 一次 tree+commit+ref，同时把上一份分片删掉（仓库恒定 1 份）
- 顺手把 <512KB 的文本小文件按原路径写进 state/files/，页面可点开
- 软件清单（dpkg/pip/docker/crontab/端口）进 manifest，接力后自动重放
- state/autosave.off 存在时暂停本轮，不退出

用法: python3 scripts/autosave.py [--once] [--watch]
env: GITHUB_REPOSITORY / GH_TOKEN / AUTOSAVE_INTERVAL / AUTOSAVE_DELAY
"""
import os, sys, json, base64, time, hashlib, fnmatch, glob, fcntl, random, subprocess, signal, shutil, urllib.request, urllib.error

# 以 sudo -n -E 运行时环境变量可能丢失，boot 会把这几个写进 /tmp/autosave.env
try:
    for _ln in open('/tmp/autosave.env'):
        if '=' in _ln and not _ln.startswith('#'):
            _k, _v = _ln.rstrip('\n').split('=', 1)
            os.environ.setdefault(_k, _v)
except Exception:
    pass
REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
TOKEN = os.environ.get('GH_TOKEN', '')
BRANCH = os.environ.get('BRANCH', 'main')
SID = os.environ.get('GITHUB_RUN_ID', 'session')
SAVE_MIN = int(os.environ.get('AUTOSAVE_MIN', '180'))   # 3 分钟
SAVE_MAX = int(os.environ.get('AUTOSAVE_MAX', '600'))   # 10 分钟
INTERVAL = SAVE_MIN          # 兼容旧引用；实际每轮随机取
DELAY = int(os.environ.get('AUTOSAVE_DELAY', '25'))
LOCK = '/tmp/autosave.lock'   # 时间锁：上一轮没结束，后来的任务直接丢弃


def next_interval():
    return random.randint(SAVE_MIN, SAVE_MAX)
CHUNK = 4 * 1024 * 1024
# root 下 ~ 会变成 /root，用户数据其实在 /home/runner，这里固定住
HOME = '/home/runner' if os.path.isdir('/home/runner') else os.path.expanduser('~')
PREFIX = 'state/autosave'
FPREFIX = 'state/files'
# --once 与常驻 watcher 可能并发；临时文件按 PID 隔离，避免互相覆盖 tar
TAR = '/tmp/autosave_%d.tar.gz' % os.getpid()
FILELIST = '/tmp/autosave_filelist_%d' % os.getpid()
SEEN = '/tmp/autosave_seen.json'

# 覆盖「用户目录 + 软件装完会写数据的目录」，系统镜像层一概不扫：
# /usr 主体、/proc /sys /dev /run、/opt/hostedtoolcache、work checkout 都排除。
# /etc 不整盘扫（runner 自己会动 hosts/resolv.conf，整盘扫每轮误判），
# 只盯软件/面板实际会写配置的那些子目录。
WATCH = [
    HOME,                                            # 用户家目录
    '/opt',                                          # 手动安装的软件（整个 /opt，缓存目录靠 SKIP_DIR 排）
    '/www', '/var/www', '/srv',                      # 站点数据
    # /usr/local/{bin,sbin,etc} 是 runner 镜像自带（实测 849MB），接力后新 VM
    # 完全一样，不扫；用户自建脚本一般在 ~/ 或 /opt，已被上面覆盖。
    '/etc/web', '/etc/app',
    '/etc/mysql', '/etc/mariadb', '/etc/redis', '/etc/postgresql',
    '/etc/docker', '/etc/supervisor', '/etc/systemd/system',
    '/etc/cron.d', '/etc/profile.d', '/etc/apt/sources.list.d',
    '/etc/cloudflared', '/etc/v2ray',
    '/etc/systemd/system',                        # 软件写出的开机自启 unit
    '/var/lib/mysql', '/var/lib/redis', '/var/lib/postgresql',
    # 证书：Let's Encrypt / ACME 通用目录（不启用 443，只做持久化）
    '/etc/letsencrypt',
]
SKIP_DIR = {
    '.cache', '.npm', '.rustup', '.cargo', '.local', 'go', 'node_modules',
    '__pycache__', '.git', '.svn', '.terraform', '.venv', 'venv',
    'work', '_temp', '_actions', 'hostedtoolcache', 'logs', 'tmp', 'cache',
    'Recycle_bin', 'session', '.config', '.aws', '.ssh',
    # /opt 下 runner 镜像自带（实测合计 9GB+），接力后新 VM 完全一样，绝不入库
    'microsoft', 'actions', 'runner', 'pipx', 'pipx_bin', 'google', 'az',
    'runner-cache', 'actionarchivecache', 'pipelinesagent-cache', 'hca',
    'primer', 'post-generation', 'containerd', 'actions-runner',
    'ssl', 'ssh', 'alternatives', 'pam.d', 'security',     # /etc 下的系统关键/密钥
    # 镜像自带的大块（实测：.dotnet 139MB、MySQL 系统表 188MB、PG 系统库 39MB）
    # 接力后新 VM 完全一样，打进去只会触发总量熔断、把整轮快照拦掉。
    '.dotnet', '.nvm', '.gradle', '.m2',
}
# 数据库系统库目录：只在 /var/lib/mysql 下跳过，不误伤用户 ~/mysql 这类项目目录
DB_SYS_DIRS = {'mysql', 'performance_schema', 'sys', '#innodb_redo'}
# 数据库系统文件名（用户数据不会叫这些名字；用户自建库/表仍是正常目录名，照收）
# 证书目录：这些路径下的 .pem / .key / 名为 ssl 的目录一律放行，
# 其余位置仍按 SKIP_NAME_GLOBS / SKIP_DIR 排除（避免把系统 ssl 目录拖进快照）。
CERT_DIRS = {
    '/etc/letsencrypt',
    '/etc/web/ssl',
}


def is_cert_path(p):
    return any(p == d or p.startswith(d + '/') for d in CERT_DIRS)


# 敏感数据只以「加密包」形式进仓库（scripts/data_vault.py）。
# 明文扫描必须跳过这些目录：整棵家目录 + 站外数据目录，
# 只允许以密文形式进 git，绝不落到 public 仓库的明文快照里。
# 与 scripts/data_vault.py 里的 VAULT_DIRS 必须逐字一致。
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


def is_vault_path(p):
    return any(p == d or p.startswith(d + '/') for d in VAULT_DIRS)


SKIP_NAME_GLOBS = [
    '#ib_*', 'ibdata*', 'ib_logfile*', 'ib_*.dblwr', 'undo_*',
    '*.dblwr', '*.pem', '*.key', 'mysql.sock*', 'mysqld.sock*',
]
SKIP_PATH_GLOBS = [
    '/var/lib/postgresql/*/main/*',   # PG 镜像自带实例
    '/var/lib/mysql/mysql/*',
    '/var/lib/mysql/performance_schema/*',
    '/var/lib/mysql/sys/*',
    # 保险箱目录：明文一律不进快照、不进 state/files
    '/var/www/community-data/*',
    '/etc/letsencrypt/*',
    '/etc/Web 服务/ssl/*',
    '/opt/1panel/data/ssl/*',
    '/opt/1panel/ssl/*',
    '/opt/1panel/data/acme/*',
    '/etc/ssl/1panel/*',
]
MAX_SCAN_BYTES = 250 * 1024 * 1024   # 兜底：扫出来超过 250MB 说明混进镜像目录，拒绝打包
# /usr/local 整盘是镜像自带（849MB）不能扫，但手动装的软件可能留小工具脚本在这里，
# 逐个点名收进来即可，不把大目录拖进快照。
# 注意：这里点名的文件会出现在 tar 里（路径形如 usr/local/bin/xxx），
# restore.sh 的解包白名单必须放行 usr/local/bin，否则一个成员不匹配就会整包跳过。
# 基础软件由 restore.sh 每次接力自动装齐，不依赖快照。
# /usr/local/bin 里用户自己放的脚本/二进制（<2MB）逐个收进快照。
# 整盘 /usr/local 不扫（镜像自带 849MB），但这条 path 会被 restore.sh
# 的解包白名单放行，所以换 VM 后你 ln / cp 进去的命令还在。
EXTRA_FILES = ['/usr/local/bin/*']
SKIP_FILE_EXT = {'.pyc', '.pyo', '.so', '.o', '.a', '.log', '.tmp', '.swap',
                 '.swp', '.pid', '.lock', '.sock', '.tar', '.gz', '.zip'}
TEXT_EXT = {'.txt', '.md', '.sh', '.bash', '.py', '.js', '.ts', '.json',
            '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf', '.html',
            '.htm', '.css', '.sql', '.env', '.service', '.php', '.rb',
            '.pl', '.go', '.rs', '.java', '.c', '.h', '.cpp', '.vue',
            '.xml', '.csv', '.plist', '.properties', '.gitignore'}
SMALL_MAX = 512 * 1024
SMALL_LIMIT = 400

H = {'Authorization': 'Bearer ' + TOKEN, 'Accept': 'application/vnd.github+json',
     'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'openclaw-terminal-autosave',
     'Content-Type': 'application/json'}
API = 'https://api.github.com/repos/' + REPO


def gh(method, path, body=None, tries=4, timeout=45):
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for a in range(tries):
        try:
            r = urllib.request.Request(API + path, data=data, method=method, headers=H)
            with urllib.request.urlopen(r, timeout=timeout) as f:
                raw = f.read()
                return f.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            try: j = json.loads(raw)
            except Exception: j = {'message': raw[:200].decode(errors='replace')}
            if e.code in (409, 422) and a < tries - 1:
                time.sleep(1.5 + a * 2); continue
            return e.code, j
        except Exception as e:
            last = e; time.sleep(2 + a * 2)
    print('autosave: net err', last, flush=True)
    return 0, {}


def b64(raw):
    return base64.b64encode(raw).decode()


def scan():
    """[(绝对路径, size, mtime_ns)]，只看用户数据，跳过镜像自带与缓存。"""
    out = []
    seen_dirs = set()
    for base in WATCH:
        if not os.path.isdir(base):
            continue
        real = os.path.realpath(base)
        if real in seen_dirs:
            continue
        seen_dirs.add(real)
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs
                       if (d not in SKIP_DIR or os.path.join(root, d) in CERT_DIRS)
                       and not d.startswith('.cache')
                       and not is_vault_path(os.path.join(root, d))
                       and not (base == '/etc' and d in ('ssl', 'ssh', 'systemd',
                                                        'sudoers.d', 'netplan',
                                                        'network', 'apt'))
                       and not (root.startswith('/var/lib/mysql') and d in DB_SYS_DIRS)]
            for fn in files:
                if is_vault_path(os.path.join(root, fn)):
                    continue
                if fn.startswith('.') and fn not in ('.bashrc', '.profile',
                                                     '.bash_profile', '.env'):
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext in SKIP_FILE_EXT:
                    continue
                p = os.path.join(root, fn)
                if any(fnmatch.fnmatch(fn, g) for g in SKIP_NAME_GLOBS) \
                   and not is_cert_path(p):
                    continue
                if any(fnmatch.fnmatch(p, g) for g in SKIP_PATH_GLOBS):
                    continue
                try:
                    st = os.stat(p)
                    if not os.path.isfile(p) or st.st_size > 200 * 1024 * 1024:
                        continue
                    out.append((p, st.st_size, st.st_mtime_ns))
                except OSError:
                    continue
    # /usr/local 下点名的小工具（面板控制脚本等），不受整盘排除影响
    seen = {p for p, _, _ in out}
    for pat in EXTRA_FILES:
        for p in glob.glob(pat):
            if p in seen:
                continue
            try:
                st = os.stat(p)
                if os.path.isfile(p) and st.st_size <= 2 * 1024 * 1024:
                    out.append((p, st.st_size, st.st_mtime_ns))
                    seen.add(p)
            except OSError:
                continue
    # 去重（/etc 与多个 WATCH 根可能重叠）
    return sorted(set(out))


def guard_size(items, force=False):
    """熔断：镜像目录若被误扫进来，会瞬间变成几百 MB / 上万个文件。
    这里直接拒绝打包并打印 top 目录，避免卡在几百个分片上传、撑爆仓库。"""
    total = sum(x[1] for x in items)
    if total <= MAX_SCAN_BYTES and len(items) <= 3000:
        return True
    by_dir = {}
    for p, sz, _ in items:
        parts = p.split('/')
        key = '/'.join(parts[:4])
        by_dir[key] = by_dir.get(key, 0) + sz
    top = sorted(by_dir.items(), key=lambda kv: -kv[1])[:8]
    print('autosave: GUARD 拒绝打包：%d 文件 / %.1f MB' %
          (len(items), total / 1048576), flush=True)
    for k, v in top:
        print('   %.1f MB  %s' % (v / 1048576, k), flush=True)
    return False


def fingerprint(items):
    h = hashlib.sha256()
    for p, sz, mt in items:
        h.update(('%s|%d|%d\n' % (p, sz, mt)).encode('utf-8', 'replace'))
    return h.hexdigest()


def meta():
    cmds = {
        'dpkg': "dpkg --get-selections 2>/dev/null | grep -v deinstall | awk '{print $1}'",
        'pip': "python3 -m pip list --format=freeze 2>/dev/null | head -150",
        'docker_images': "docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | head -80",
        'docker_ps': "docker ps -a --format '{{.Names}}|{{.Image}}' 2>/dev/null | head -80",
        'crontab': "crontab -l 2>/dev/null",
        'ports': "ss -lntp 2>/dev/null | head -30",
        'kernel': "uname -a",
    }
    o = {}
    for k, c in cmds.items():
        try:
            o[k] = subprocess.check_output(['bash', '-c', c], timeout=20).decode(errors='replace')
        except Exception as e:
            o[k] = '(' + str(e)[:60] + ')'
    return o


def find_npm_projects():
    """找所有带 package.json 的项目目录（不进 node_modules 内部）。
    接力后对这些目录自动 npm ci / npm install，node_modules 不必塞进仓库。"""
    roots = [HOME, '/var/www', '/www', '/srv', '/opt']
    skip = set(SKIP_DIR) | {'node_modules', '.cache', '.npm', '.nvm', 'go',
                             'work', '_actions', '.git', '.svn', 'venv',
                             '.venv', 'runner', 'microsoft', 'actions',
                             'pipx', 'google', 'az', 'logs', 'tmp', 'cache',
                             'session'}
    out = []
    for base in roots:
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs if d not in skip]
            if 'package.json' in files:
                out.append(root)
            if len(out) >= 80:
                return sorted(set(out))
    return sorted(set(out))


def install_state(items=None):
    """把「装过的所有东西」记成结构化清单，接力时由 replay_install.py 重放。
    这份状态本身也进指纹：哪怕只 apt install 了一个包、没写任何用户文件，
    也会触发一次提交，不会漏记。"""
    def sh(cmd, timeout=30):
        try:
            return subprocess.check_output(['bash', '-c', cmd],
                                           timeout=timeout).decode(errors='replace').strip()
        except Exception:
            return ''

    apt = [x for x in sh("dpkg --get-selections 2>/dev/null | grep -v deinstall "
                         "| awk '{print $1}'", 45).splitlines() if x]

    npm_global = []
    raw = sh("npm ls -g --depth=0 --json 2>/dev/null", 45)
    try:
        if raw and '{' in raw:
            raw = raw[raw.index('{'):raw.rindex('}') + 1]
        deps = json.loads(raw).get('dependencies', {}) if raw else {}
        for name, info in deps.items():
            v = (info or {}).get('version')
            npm_global.append('%s@%s' % (name, v) if v else name)
    except Exception:
        npm_global = [x for x in sh("npm ls -g --depth=0 2>/dev/null "
                                   "| grep -E '^[├└]|^├──|^└──' ", 30).splitlines() if x]

    pip_user = sh("sudo -n -u runner env HOME=%s python3 -m pip list "
                  "--user --format=freeze 2>/dev/null" % HOME, 60)
    # 只记「会被快照保存」的 unit 文件：即 scan() 实际收进来的
    # /etc/systemd/system 下的真实文件（非 wants 软链）。
    # 镜像自带的 90+ 个 enabled unit 不在快照里，接力后一律不动。
    units = sorted({os.path.basename(p) for p, _, _ in (items or [])
                    if p.startswith('/etc/systemd/system/')
                    and p.endswith(('.service', '.timer', '.socket', '.target'))
                    and os.path.isfile(p) and not os.path.islink(p)})
    cron = sh("sudo -n -u runner env HOME=%s crontab -l 2>/dev/null" % HOME, 20)
    images = sh("docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | head -40", 20)

    return {
        'apt': apt,
        'npm_global': sorted(set(npm_global)),
        'pip_user': pip_user,
        'npm_projects': find_npm_projects(),
        'docker_images': images,
        'systemctl_enabled': sorted(set(units)),
        'crontab': cron,
        'extra_files': EXTRA_FILES,
    }


def build_tar(items):
    """确定性打包：只打 scan() 通过的文件（不是整个目录），
    同样内容 → 同样字节 → Git blob sha 相同 → 仓库不涨。
    NUL 分隔的 -T 列表，路径含空格/引号也安全。"""
    paths = [p for p, _, _ in items]
    if not paths:
        return False
    fl = FILELIST
    with open(fl, 'wb') as f:
        for p in paths:
            f.write(p.encode('utf-8', 'replace') + b'\0')
    ex = [
        '*/node_modules/*', '*/__pycache__/*', '*/.git/*', '*/logs/*',
        '*/log/*', '*/tmp/*', '*/cache/*', '*/session/*', '*.pyc',
        '*.log', '*.tmp', '*.swap', '*.swp', '*.pid', '*.lock',
        '/etc/ssl/private/*', '/etc/ssh/*',
        '/www/wwwlogs/*', '/www/Recycle_bin/*',
        '/opt/1panel/log/*', '/opt/1panel/tmp/*',
    ]
    flags = ' '.join("--exclude='%s'" % e for e in ex)
    cmd = ("set -o pipefail; sudo -n tar --mtime='@0' "
           "--owner=0 --group=0 --numeric-owner "
           "--warning=no-file-changed --warning=no-file-removed "
           "%s --null -T '%s' -cf - 2>/dev/null | gzip -n -6 > %s"
           % (flags, fl, TAR))
    r = subprocess.run(['bash', '-c', cmd], capture_output=True, text=True, timeout=300)
    if r.returncode not in (0, 1):
        print('autosave: tar rc', r.returncode, r.stderr[-300:], flush=True)
        return False
    return os.path.exists(TAR) and os.path.getsize(TAR) > 0


def small_files(items):
    """小文本按原路径单独存，页面能直接点开 raw。"""
    got = []
    # 用户目录 / 软件安装 / 网站 / 数据库优先；/etc 下镜像自带的配置靠后，
    # 否则几百个 apache2 默认配置会把展示名额占满，真正的新文件反而看不见。
    ordered = sorted(items, key=lambda x: (x[0].startswith('/etc/'), x[0]))
    for p, sz, _ in ordered:
        if sz > SMALL_MAX or sz == 0:
            continue
        ext = os.path.splitext(p)[1].lower()
        if ext and ext not in TEXT_EXT:
            continue
        rel = p.lstrip('/')
        try:
            raw = open(p, 'rb').read()
            if b'\x00' in raw[:4096]:
                continue
            got.append((rel, raw))
        except OSError:
            continue
        if len(got) >= SMALL_LIMIT:
            break
    return got


def paused():
    st, _ = gh('GET', '/contents/state/autosave.off?t=' + str(time.time()), tries=2)
    return st == 200


def old_parts(tree):
    return [e['path'] for e in tree.get('tree', [])
            if e['type'] == 'blob' and e['path'].startswith(PREFIX + '/snap_')
            and '/part_' in e['path']]


def commit(items, fp, force=False, inst=None):
    ts = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    snap = 'snap_%s_%s' % (ts, str(SID)[-6:])
    if not build_tar(items):
        return False
    raw = open(TAR, 'rb').read()
    for _tmp in (TAR, FILELIST):
        try: os.remove(_tmp)
        except OSError: pass
    if len(raw) > 500 * 1024 * 1024:
        print('autosave: 快照 >500MB，跳过提交以防撑爆仓库', flush=True)
        return False
    parts = [raw[i:i + CHUNK] for i in range(0, len(raw), CHUNK)]
    tree = []
    print('autosave: packing %d files -> %.1f MB / %d parts'
          % (len(items), len(raw) / 1048576, len(parts)), flush=True)

    for i, p in enumerate(parts):
        st, j = gh('POST', '/git/blobs', {'content': b64(p), 'encoding': 'base64'})
        if st not in (200, 201) or 'sha' not in j:
            print('autosave: blob fail', i, st, flush=True); return False
        tree.append({'path': '%s/%s/part_%03d' % (PREFIX, snap, i),
                     'mode': '100644', 'type': 'blob', 'sha': j['sha']})

    small = small_files(items)
    for rel, data in small:
        st, j = gh('POST', '/git/blobs', {'content': b64(data), 'encoding': 'base64'})
        if st in (200, 201):
            tree.append({'path': FPREFIX + '/' + rel, 'mode': '100644',
                         'type': 'blob', 'sha': j['sha']})

    # ---- 周榜增量：只有内容 id 与数字，无用户名无正文，明文进仓库给 Worker 读 ----
    try:
        wf = '/var/www/community-data/weekly-source.json'
        if os.path.isfile(wf):
            wr = open(wf, 'rb').read()
            st, j = gh('POST', '/git/blobs',
                       {'content': b64(wr), 'encoding': 'base64'})
            if st in (200, 201) and 'sha' in j:
                tree.append({'path': 'state/weekly-source.json', 'mode': '100644',
                             'type': 'blob', 'sha': j['sha']})
    except Exception as e:
        print('autosave: weekly skip %s' % e, flush=True)

    # ---- 加密保险箱：敏感目录只以密文进仓库，与本次快照同一次原子提交 ----
    vault_ok = False
    try:
        _here = os.path.dirname(os.path.abspath(__file__))
        # 守护实际跑的是 /tmp/autosave.py，同目录 /tmp/data_vault.py 才是最新版；
        # checkout 里那份是会话开始时拉的旧副本，不能让它排在 /tmp 前面。
        for cand in (os.path.join(os.environ.get('GITHUB_WORKSPACE', ''), 'scripts'),
                     '/home/runner/work/openclaw-terminal/openclaw-terminal/scripts'):
            if cand and cand not in sys.path:
                sys.path.append(cand)
        if _here in sys.path:
            sys.path.remove(_here)
        sys.path.insert(0, _here)
        import data_vault
        vdir = '/tmp/vault_commit_%d' % os.getpid()
        shutil.rmtree(vdir, ignore_errors=True)
        if data_vault.build_local(vdir):
            got = 0
            # data.mac / meta.json 很小，直接单 blob
            for vf in ('data.mac', 'meta.json'):
                vr = open(os.path.join(vdir, vf), 'rb').read()
                st, j = gh('POST', '/git/blobs',
                           {'content': b64(vr), 'encoding': 'base64'})
                if st in (200, 201) and 'sha' in j:
                    tree.append({'path': 'state/vault/' + vf, 'mode': '100644',
                                 'type': 'blob', 'sha': j['sha']})
                    got += 1
                else:
                    print('autosave: vault blob fail %s %s' % (vf, st), flush=True)
            # data.bin 切 4MB 分片：GitHub 单 blob ~100MB 上限，
            # 分片后「整棵家目录全留」再大也不会 422 写不进去。
            vraw = open(os.path.join(vdir, 'data.bin'), 'rb').read()
            vchunks = [vraw[i:i + CHUNK] for i in range(0, len(vraw), CHUNK)] or [b'']
            for i, vc in enumerate(vchunks):
                st, j = gh('POST', '/git/blobs',
                           {'content': b64(vc), 'encoding': 'base64'})
                if st in (200, 201) and 'sha' in j:
                    tree.append({'path': 'state/vault/data.bin.part_%03d' % i,
                                 'mode': '100644', 'type': 'blob', 'sha': j['sha']})
                    got += 1
                else:
                    print('autosave: vault part fail %d %s' % (i, st), flush=True)
            idx = json.dumps({'n': len(vchunks), 'bytes': len(vraw)}).encode()
            st, j = gh('POST', '/git/blobs',
                       {'content': b64(idx), 'encoding': 'base64'})
            if st in (200, 201) and 'sha' in j:
                tree.append({'path': 'state/vault/parts.json', 'mode': '100644',
                             'type': 'blob', 'sha': j['sha']})
            vault_ok = (got == 2 + len(vchunks))
        shutil.rmtree(vdir, ignore_errors=True)
    except Exception as e:
        print('autosave: vault skip %s' % e, flush=True)

    manifest = {
        'id': snap, 'session_id': SID, 'created_at': ts,
        'vault': 'ok' if vault_ok else 'missing_key',
        'interval_sec': 'random:%d-%d' % (SAVE_MIN, SAVE_MAX), 'fingerprint': fp,
        'bytes': len(raw), 'parts': len(parts), 'chunk': CHUNK,
        'part_prefix': '%s/%s/part_' % (PREFIX, snap),
        'file_count': len(items),
        'total_bytes': sum(x[1] for x in items),
        'small_files': [r for r, _ in small],
        'watch_dirs': WATCH,
        'cert_dirs': sorted(CERT_DIRS),
        'install': inst or {},
        'meta': meta(),
        'note': '全自动：内容变化才提交；接力后 restore.sh 自动解回',
    }
    index = {
        'updated_at': ts, 'count': len(small),
        'files': [{'name': r, 'size': len(d)} for r, d in small],
        'note': '小文本自动镜像，点开即 raw；大文件/数据库在快照里',
    }
    for path, obj in ((PREFIX + '/manifest.json', manifest),
                      (FPREFIX + '/index.json', index)):
        st, j = gh('POST', '/git/blobs', {
            'content': b64(json.dumps(obj, ensure_ascii=False, indent=2).encode()),
            'encoding': 'base64'})
        if st in (200, 201):
            tree.append({'path': path, 'mode': '100644', 'type': 'blob', 'sha': j['sha']})

    base_tree = list(tree)
    for attempt in range(7):
        st, ref = gh('GET', '/git/ref/heads/' + BRANCH)
        if st != 200: return False
        head = ref['object']['sha']
        st, cm = gh('GET', '/git/commits/' + head)
        if st != 200: return False
        full = gh('GET', '/git/trees/' + cm['tree']['sha'] + '?recursive=1')[1]
        keep_files = set(FPREFIX + '/' + r for r, _ in small) | {FPREFIX + '/index.json'}
        stale_files = [e['path'] for e in full.get('tree', [])
                       if e['type'] == 'blob' and e['path'].startswith(FPREFIX + '/')
                       and e['path'] not in keep_files]
        # 显式构造全量 tree，不依赖 base_tree 的同名覆盖（实测覆盖不稳定，
        # 会导致 state/vault/* 与 manifest 停留在旧值，新分片却写进去了）。
        keep = {}
        for e in full.get('tree', []):
            if e['type'] == 'blob':
                keep[e['path']] = {'path': e['path'],
                                   'mode': e.get('mode', '100644'),
                                   'type': 'blob', 'sha': e['sha']}
        for p in set(old_parts(full)) | set(stale_files):
            keep.pop(p, None)
        # 清掉上一轮的保险箱分片与单文件；本轮新分片在 base_tree 里随后覆盖回来
        for p in list(keep):
            if p.startswith('state/vault/data.bin.part_') \
               or p in ('state/vault/parts.json', 'state/vault/data.bin'):
                keep.pop(p, None)
        for ent in base_tree:
            keep[ent['path']] = ent
        body = {'tree': list(keep.values())}
        st, nt = gh('POST', '/git/trees', body)
        if st not in (200, 201):
            print('autosave: tree fail', st, str(nt)[:160], flush=True); return False
        st, nc = gh('POST', '/git/commits', {
            'message': 'autosave: 全自动持久化 %d 文件 / %.1f MB'
                       % (len(items), len(raw) / 1048576),
            'tree': nt['sha'], 'parents': [head]})
        if st not in (200, 201): return False
        st, _ = gh('PATCH', '/git/refs/heads/' + BRANCH,
                   {'sha': nc['sha'], 'force': False})
        if st == 200:
            print('AUTOSAVE OK %s files=%d bytes=%d parts=%d commit=%s'
                  % (snap, len(items), len(raw), len(parts), nc['sha'][:7]), flush=True)
            return True
        time.sleep(1.5 + attempt * 2)
    print('autosave: ref retries exhausted', flush=True)
    return False


def current_fp():
    st, j = gh('GET', '/contents/' + PREFIX + '/manifest.json?t=' + str(time.time()))
    if st == 200 and 'content' in j:
        try: return json.loads(base64.b64decode(j['content'])).get('fingerprint', '')
        except Exception: pass
    return ''


def run_once(force=False):
    if not TOKEN:
        print('autosave: no GH_TOKEN', flush=True); return False
    if paused():
        print('autosave: paused', flush=True); return False
    items = scan()
    inst = install_state(items)
    # 装包常常只写 /usr（镜像层，不扫）。把安装状态也纳入指纹，
    # 否则「apt install 了一个包但没动任何用户文件」会永远静默、漏记。
    ih = hashlib.sha256(json.dumps(inst, sort_keys=True,
                                   ensure_ascii=False).encode()).hexdigest()[:16]
    fp = fingerprint(items) + '|' + ih
    if fp == current_fp() and not force:
        return False                         # 没变化，静默
    if not guard_size(items, force):
        return False                         # 混进镜像大目录，拒绝提交
    ok = commit(items, fp, force, inst)
    if ok:
        try: json.dump({'fp': fp, 'at': time.time()}, open(SEEN, 'w'))
        except Exception: pass
    return ok


def run_locked():
    """时间锁：拿不到锁说明上一轮还在存 → 本轮直接丢弃，不排队不补跑。
    前一轮结束自动解锁 + 删锁文件；下一轮 45 秒周期自然把变化收进去。
    文件指纹没变（一个字节都没动）时 run_once 自己静默返回，不产生任何提交。"""
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        print('autosave: 时间锁占用，本轮直接丢弃（下一轮自然补）', flush=True)
        return
    try:
        run_once()
    finally:
        try: fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError: pass
        os.close(fd)
        try: os.remove(LOCK)               # 锁自动删掉
        except OSError: pass


def main():
    # 守护进程绝不被终端里的 Ctrl+C / 挂断信号带走
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if not TOKEN:
        print('autosave: no GH_TOKEN', flush=True); return 1
    if '--once' in sys.argv:
        # 接力前强制 flush：不受时间锁挡，必须成功
        run_once(force=True); return 0
    print('autosave: 全自动守护启动 interval=随机 %d~%ds delay=%ss（无变化不存 / 时间锁丢弃）'
          % (SAVE_MIN, SAVE_MAX, DELAY), flush=True)
    time.sleep(DELAY)                        # 让 restore.sh 先解完快照
    while True:
        n = next_interval()
        try: run_locked()
        except Exception as e:
            print('autosave: loop err', e, flush=True)
        print('autosave: 本轮间隔 %ds' % n, flush=True)
        time.sleep(n)


if __name__ == '__main__':
    sys.exit(main())
