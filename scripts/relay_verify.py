#!/usr/bin/env python3
"""换 VM 后自动自检：数据 / 服务 / 端口 / 入口，结果写回仓库。
不依赖任何站点业务组件。"""
import os, json, time, base64, subprocess, urllib.request, urllib.error

RUN = os.environ.get('GITHUB_RUN_ID', 'local')
REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
BRANCH = os.environ.get('BRANCH', 'main')
TERM = 'https://openclawterminal.rainbowcrrsys.de5.net'
TOKEN = os.environ.get('GH_TOKEN', '')
API = 'https://api.github.com/repos/' + REPO + '/contents/'

R = {'run': RUN, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'checks': []}

def add(name, ok, detail=''):
    R['checks'].append({'name': name, 'ok': bool(ok), 'detail': str(detail)[:220]})
    print(('PASS ' if ok else 'FAIL ') + name + '  ' + str(detail)[:160], flush=True)

def sh(cmd, timeout=60):
    try:
        r = subprocess.run(['bash','-c',cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 1, str(e)[:200]

def http(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers={'User-Agent':'relay-verify'})
        with urllib.request.urlopen(req, timeout=timeout) as f: return f.status
    except urllib.error.HTTPError as e: return e.code
    except Exception: return 0

def push(path, text, msg):
    h = {'Authorization':'Bearer '+TOKEN,'Accept':'application/vnd.github+json',
         'X-GitHub-Api-Version':'2022-11-28','User-Agent':'relay-verify',
         'Content-Type':'application/json'}
    body = {'message':msg,'content':base64.b64encode(text.encode()).decode(),'branch':BRANCH}
    try:
        u = API + path + '?t=' + str(time.time())
        with urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=25) as f:
            d = json.loads(f.read()); sha = (d.get('content') or {}).get('sha')
    except Exception: sha = None
    if sha:
        try:
            u = API + path
            with urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=25) as f:
                sha = json.loads(f.read()).get('sha')
        except Exception: pass
    if sha: body['sha'] = sha
    try:
        u = API + path
        with urllib.request.urlopen(urllib.request.Request(u, data=json.dumps(body).encode(),
              method='PUT', headers=h), timeout=30) as f: return f.status
    except Exception as e: print('push err', e, flush=True); return 0

def main():
    # 等隧道 / 服务拉齐
    for _ in range(24):
        if http(SITE + '/guide/', 8) in (200, 302): break
        time.sleep(5)

    # 服务与端口
    for name, pat in [('cloudflared','cloudflared'),('PTY 桥','pty_bridge.py'),
                      ('sshd','sshd')]:
        rc, out = sh("ps -eo args | grep -F '%s' | grep -v grep | head -1" % pat)
        add('服务.'+name, bool(out.strip()), out.strip()[:110] or '未运行')
    for port, label in [(22,'SSH'),(8088,'PTY 终端')]:
        c = http('http://127.0.0.1:%d/' % port, 8)
        add('端口.'+label, c in (200,302,401,404), 'HTTP %s' % c)

    c = http(TERM + '/?k=rb-sys&v=' + str(int(time.time())), 20)
    add('入口.终端', c == 200, 'HTTP %s' % c)

    R['pass'] = sum(1 for x in R['checks'] if x['ok'])
    R['total'] = len(R['checks'])
    R['ok'] = R['pass'] == R['total']
    push('state/relay_verify.json', json.dumps(R, ensure_ascii=False, indent=2), 'relay: 自检报告')
    text = 'relay verify %s  %d/%d\n' % (R['at'], R['pass'], R['total'])
    text += '\n'.join(('PASS ' if x['ok'] else 'FAIL ') + x['name'] + '  ' + x['detail'] for x in R['checks'])
    push('state/relay_verify.log', text, 'relay: 自检报告')
    print('DONE %d/%d' % (R['pass'], R['total']), flush=True)

if __name__ == '__main__':
    main()
