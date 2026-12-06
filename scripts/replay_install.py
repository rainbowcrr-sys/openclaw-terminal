"""接力后把「装过的所有东西」自动重放回来。

读 state/autosave/manifest.json 的 install 段（由 autosave.py 每轮采集）：
  apt 包差集 / 全局 npm / 用户 pip / 各项目 node_modules / docker 镜像 /
  systemd 自启 unit / crontab
只补新 VM 上缺的，失败不阻塞后续启动。

用法: python3 replay_install.py [--manifest PATH] [--dry]
"""
import os, sys, json, subprocess, glob, shlex

HOME = '/home/runner' if os.path.isdir('/home/runner') else os.path.expanduser('~')
DEFAULT_MANIFEST = 'state/autosave/manifest.json'
DRY = '--dry' in sys.argv


def as_list(v):
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str):
        return [x.strip() for x in v.splitlines() if x.strip()
                and not x.startswith('(') and '|' not in x]
    return []


def run(cmd, timeout=600, quiet=False):
    if DRY:
        print('  [dry] ' + cmd[:220])
        return True
    print('  $ ' + cmd[:220], flush=True)
    try:
        r = subprocess.run(['bash', '-c', cmd], timeout=timeout,
                           capture_output=True, text=True)
        if r.returncode != 0 and not quiet:
            print('    ⚠ rc=%d %s' % (r.returncode, (r.stderr or '')[-180:]), flush=True)
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        print('    ⚠ 超时，跳过', flush=True)
        return False
    except Exception as e:
        print('    ⚠ ' + str(e)[:120], flush=True)
        return False


def installed_apt():
    try:
        o = subprocess.check_output(
            ['bash', '-c', "dpkg-query -W -f='${binary:Package} ${Status}\\n' 2>/dev/null"],
            timeout=60).decode(errors='replace')
        return {ln.split()[0] for ln in o.splitlines()
                if ' install ok installed' in ln}
    except Exception:
        return set()


def replay_apt(target):
    missing = [p for p in target
               if p not in installed_apt()
               and not p.startswith(('linux-', 'linux-image', 'linux-headers'))
               and 'firmware' not in p]
    print('\n[apt] 目标 %d 个，缺失 %d 个' % (len(target), len(missing)), flush=True)
    if not missing:
        return
    for i in range(0, len(missing), 60):
        batch = missing[i:i + 60]
        run('sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y -qq '
            '--no-install-recommends ' + ' '.join(shlex.quote(x) for x in batch),
            timeout=900)


def npm_base(p):
    """'@scope/name@1.2.3' -> '@scope/name'；'pm2@5.3.0' -> 'pm2'"""
    if p.startswith('@'):
        i = p.find('@', 1)
        return p[:i] if i > 0 else p
    return p.split('@')[0]


def installed_npm():
    try:
        o = subprocess.check_output(
            ['bash', '-c', 'npm ls -g --depth=0 --json 2>/dev/null'],
            timeout=45).decode(errors='replace')
        if '{' in o:
            o = o[o.index('{'):o.rindex('}') + 1]
        return set(json.loads(o).get('dependencies', {}).keys())
    except Exception:
        return set()


def replay_npm_global(target):
    skip = {'npm', 'corepack', ''}
    have = installed_npm()
    names = []
    for p in target:
        base = npm_base(p)
        if base in skip or base in have or ' ' in p:
            continue
        if '/' in p and not p.startswith('@'):
            continue
        names.append(p)
    print('\n[npm -g] 清单 %d 个，缺失 %d 个' % (len(target), len(names)), flush=True)
    if not names:
        return
    run('sudo -n npm install -g ' + ' '.join(shlex.quote(x) for x in names),
        timeout=600)


def replay_pip(text):
    lines = []
    for x in str(text or '').splitlines():
        x = x.strip()
        if not x or x.startswith('(') or x.startswith('#'):
            continue
        if '==' in x or ' @ ' in x or x.endswith(('.whl', '.tar.gz')):
            lines.append(x)
    print('\n[pip --user] %d 个' % len(lines), flush=True)
    if not lines:
        return
    if DRY:
        print('  [dry] pip install --user ' + ' '.join(lines[:5]))
        return
    try:
        open('/tmp/replay_pip.txt', 'w').write('\n'.join(lines) + '\n')
    except Exception:
        return
    run('sudo -n -u runner env HOME=%s python3 -m pip install --user '
        '-r /tmp/replay_pip.txt' % HOME, timeout=600)


def replay_npm_projects(projects):
    print('\n[npm 项目] %d 个' % len(projects), flush=True)
    for d in projects:
        if not os.path.isfile(os.path.join(d, 'package.json')):
            continue
        if os.path.isdir(os.path.join(d, 'node_modules')):
            print('  · %s 已有 node_modules，跳过' % d, flush=True)
            continue
        if os.path.isfile(os.path.join(d, 'package-lock.json')):
            cmd = 'cd %s && npm ci --no-audit --no-fund' % shlex.quote(d)
        else:
            cmd = 'cd %s && npm install --no-audit --no-fund' % shlex.quote(d)
        run(cmd, timeout=600)


def replay_docker(images):
    imgs = [x.strip() for x in as_list(images)
            if x.strip() and '<none>' not in x and not x.startswith('(')]
    print('\n[docker] %d 个镜像' % len(imgs), flush=True)
    for im in imgs[:30]:
        run('docker pull ' + shlex.quote(im), timeout=300, quiet=True)


# runner 镜像自带的 unit，不是用户装的，重放没意义
RUNNER_UNITS = {'hosted-compute-agent.service', 'primer.service',
                'runner-provisioner.service', 'actions.runner.service'}


def replay_units(units):
    units = [u for u in units if u.strip() not in RUNNER_UNITS]
    print('\n[systemd] %d 个自启 unit' % len(units), flush=True)
    if not units:
        return
    run('sudo -n systemctl daemon-reload', timeout=60)
    for u in units:
        u = u.strip()
        if not u.endswith(('.service', '.timer', '.socket', '.target')):
            continue
        p = '/etc/systemd/system/' + u
        # 只启用快照带回来的用户自建 unit；镜像自带 unit 一律不动
        if os.path.isfile(p) and not os.path.islink(p):
            run('sudo -n systemctl enable --now ' + shlex.quote(u), timeout=90, quiet=True)


def replay_crontab(text):
    s = str(text or '')
    if not s.strip() or s.startswith('(') or 'no crontab' in s:
        return
    print('\n[crontab] 恢复', flush=True)
    if DRY:
        print('  [dry] crontab restore (%d bytes)' % len(s))
        return
    try:
        open('/tmp/replay_cron.txt', 'w').write(s.rstrip() + '\n')
        run('sudo -n -u runner env HOME=%s crontab /tmp/replay_cron.txt' % HOME,
            timeout=60)
    except Exception:
        pass


def autostart():
    """~/autostart/*.sh 里的脚本，每次接力自动后台拉起。
    想让某个进程换 VM 后继续跑，把启动命令放这里就行。"""
    pats = sorted(glob.glob(os.path.join(HOME, 'autostart', '*.sh')))
    print('\n[autostart] %d 个脚本' % len(pats), flush=True)
    for f in pats:
        run('sudo -n -u runner env HOME=%s nohup setsid bash %s '
            '</dev/null >>/tmp/autostart.log 2>&1 &'
            % (HOME, shlex.quote(f)), timeout=30, quiet=True)


def main():
    path = DEFAULT_MANIFEST
    if '--manifest' in sys.argv:
        i = sys.argv.index('--manifest')
        if i + 1 < len(sys.argv): path = sys.argv[i + 1]
    if not os.path.isfile(path):
        print('没有快照清单，跳过安装重放（纯干净环境）', flush=True)
        autostart()
        return 0
    try:
        m = json.load(open(path))
    except Exception as e:
        print('清单解析失败，跳过:', e, flush=True)
        return 0
    inst = m.get('install') or {}
    print('=== 重放安装状态 · 快照 %s ===' % m.get('id', '?'), flush=True)
    replay_apt(as_list(inst.get('apt')))
    replay_npm_global(as_list(inst.get('npm_global')))
    replay_pip(inst.get('pip_user', ''))
    replay_npm_projects(as_list(inst.get('npm_projects')))
    replay_docker(inst.get('docker_images', ''))
    replay_units(as_list(inst.get('systemctl_enabled')))
    replay_crontab(inst.get('crontab', ''))
    autostart()
    print('=== 重放完成 ===', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
