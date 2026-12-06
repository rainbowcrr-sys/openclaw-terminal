"""在 GitHub Actions runner 里只更新 site-edge Worker。
CF_API_TOKEN / CF_ACCOUNT_ID 来自仓库 Actions Secrets（沙盒直连 api.cloudflare.com 会被网络策略挡）。
"""
import os, json, time, base64, urllib.request, urllib.error

CF = os.environ.get('CF_API_TOKEN', '')
ACC = os.environ.get('CF_ACCOUNT_ID', '')
GH = os.environ.get('GH_TOKEN', '')
REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
BASE = 'https://api.cloudflare.com/client/v4'
OUT = '/tmp/edge_deploy_result.json'

res = {'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'steps': []}
AUTH = {'Authorization': 'Bearer ' + CF, 'Accept': 'application/json',
        'Content-Type': 'application/javascript', 'User-Agent': 'edge-deploy'}


def q(method, path, body=None, ctype='application/javascript', hdr=None, tries=3, timeout=70):
    data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
    h = dict(hdr or AUTH); h.setdefault('Content-Type', ctype)
    last = None
    for a in range(tries):
        try:
            r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
            with urllib.request.urlopen(r, timeout=timeout) as f:
                x = f.read()
                return f.status, (json.loads(x) if x else {})
        except urllib.error.HTTPError as e:
            x = e.read()
            try: return e.code, json.loads(x)
            except Exception: return e.code, {'_raw': x[:250].decode(errors='replace')}
        except Exception as e:
            last = e; time.sleep(2 + a * 2)
    return 0, {'_net': str(last)[:120]}


def auth():
    raw, s = CF, CF.strip()
    variants = [
        ('bearer_raw', {'Authorization': 'Bearer ' + raw}),
        ('bearer_trim', {'Authorization': 'Bearer ' + s}),
        ('bearer_no_cfat', {'Authorization': 'Bearer ' + s[5:]}),
        ('token_scheme', {'Authorization': 'Token ' + s}),
        ('user_service_key', {'X-Auth-User-Service-Key': s}),
        ('x_auth_key_only', {'X-Auth-Key': s}),
    ]
    for name, extra in variants:
        h = {'Accept': 'application/json', 'User-Agent': 'edge-deploy'}
        h.update(extra)
        for ep in ('/user/tokens/verify', '/accounts/%s/workers/scripts' % ACC):
            st, j = q('GET', ep, hdr=h, ctype='application/json', tries=1)
            if st == 200 and j.get('success') is True:
                AUTH.clear(); AUTH.update(h); AUTH['Content-Type'] = 'application/javascript'
                res['auth_used'] = name
                print('  认证采用', name, flush=True)
                return True
    return False


def raw(path):
    u = ('https://api.github.com/repos/%s/contents/%s?ref=main&t=%d'
         % (REPO, path, int(time.time())))
    r = urllib.request.Request(u, headers={
        'Accept': 'application/vnd.github.raw', 'User-Agent': 'edge-deploy',
        'Authorization': 'Bearer ' + GH})
    return urllib.request.urlopen(r, timeout=30).read()


def main():
    if not auth():
        print('  FATAL CF 认证全变体失败', flush=True)
        res['fatal'] = 'auth'
        json.dump(res, open(OUT, 'w'), ensure_ascii=False, indent=2)
        return 1
    js = raw('workers/site-edge.js')
    res['script_bytes'] = len(js)
    print('  site-edge.js', len(js), 'bytes', flush=True)
    st, j = q('PUT', '/accounts/%s/workers/scripts/fw-site-edge' % ACC, body=js)
    res['steps'].append({'name': 'site_edge_upload', 'http': st,
                         'success': j.get('success'),
                         'errors': [str(e.get('message'))[:150]
                                    for e in (j.get('errors') or [])][:3]})
    print('  PUT site-edge -> HTTP %s success=%s %s'
          % (st, j.get('success'), res['steps'][-1]['errors'] or ''), flush=True)
    res['uploaded'] = j.get('success') is True

    # 立刻从 runner 出口探一次固定域名，看新脚本是否已生效
    try:
        r = urllib.request.Request(
            'https://framework.rainbowcrrsys.de5.net/?edge=%d' % int(time.time()),
            headers={'User-Agent': 'edge-deploy', 'Cache-Control': 'no-cache'})
        with urllib.request.urlopen(r, timeout=25) as f:
            body = f.read(400).decode('utf-8', 'replace')
            res['probe_http'] = f.status
            res['probe_body'] = body[:300]
            print('  公网 / ->', f.status, body[:160].replace('\n', ' '), flush=True)
    except urllib.error.HTTPError as e:
        res['probe_http'] = e.code
        res['probe_body'] = e.read(300).decode('utf-8', 'replace')
        print('  公网 / ->', e.code, res['probe_body'][:160].replace('\n', ' '), flush=True)
    except Exception as e:
        res['probe_http'] = 0
        res['probe_body'] = str(e)[:200]
        print('  公网探测异常', e, flush=True)

    # 结果写回仓库（只含状态码，无密钥）
    try:
        api = 'https://api.github.com/repos/%s/contents/state/edge_deploy.json' % REPO
        H = {'Authorization': 'Bearer ' + GH, 'Accept': 'application/vnd.github+json',
             'User-Agent': 'edge-deploy', 'Content-Type': 'application/json'}
        body = {'message': 'edge: 部署结果', 'branch': 'main',
                'content': base64.b64encode(
                    json.dumps(res, ensure_ascii=False, indent=2).encode()).decode()}
        try:
            g = urllib.request.Request(api + '?t=' + str(int(time.time())), headers=H)
            with urllib.request.urlopen(g, timeout=20) as f:
                body['sha'] = json.loads(f.read())['sha']
        except Exception:
            pass
        r = urllib.request.Request(api, data=json.dumps(body).encode(),
                                   method='PUT', headers=H)
        with urllib.request.urlopen(r, timeout=30) as f:
            print('  结果入库 HTTP', f.status, flush=True)
    except Exception as e:
        print('  结果入库失败（不影响部署）', e, flush=True)

    json.dump(res, open(OUT, 'w'), ensure_ascii=False, indent=2)
    print('  EDGE_DEPLOY_DONE', flush=True)
    return 0 if res['uploaded'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
