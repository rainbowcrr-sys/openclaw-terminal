"""在 GitHub runner 里调 Cloudflare API：把管理入口从 1Panel 换成纯终端。

- 删掉 administrator1panel.framework.rainbowcrrsys.de5.net 的域名绑定 / route / DNS
- 上传 site-edge（主站）与 panel-edge（终端页 Worker，注入口令）
- 绑定 openclawterminal.rainbowcrrsys.de5.net
- 实测三个固定入口

密钥只从环境变量读，绝不打印、绝不写进仓库文件。
"""
import os, sys, json, time, urllib.request, urllib.error, socket

CF = os.environ.get('CF_API_TOKEN', '')
ACC = os.environ.get('CF_ACCOUNT_ID', '')
KEY = os.environ.get('PANEL_KEY', '')
BASE = 'https://api.cloudflare.com/client/v4'
SITE_HOST = 'framework.rainbowcrrsys.de5.net'
TERM_HOST = 'openclawterminal.rainbowcrrsys.de5.net'
OLD_HOST = 'administrator1panel.framework.rainbowcrrsys.de5.net'
OUT = '/tmp/cf_setup_result.json'

out = {'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
       'steps': [], 'verify': []}
AUTH = {'Authorization': 'Bearer ' + CF, 'Accept': 'application/json',
        'Content-Type': 'application/json', 'User-Agent': 'cf-edge-bridge'}


def save():
    # 只落 runner 本地，不写进仓库（仓库只保留框架）
    json.dump(out, open(OUT, 'w'), ensure_ascii=False, indent=2)


def q(method, path, body=None, ctype='application/json', hdr=None, tries=3):
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
    h = dict(hdr or AUTH)
    h.setdefault('Content-Type', ctype)
    last = None
    for a in range(tries):
        try:
            r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
            with urllib.request.urlopen(r, timeout=45) as f:
                x = f.read()
                return f.status, (json.loads(x) if x else {})
        except urllib.error.HTTPError as e:
            x = e.read()
            try: j = json.loads(x)
            except Exception: j = {'_raw': x[:200].decode(errors='replace')}
            return e.code, j
        except Exception as e:
            last = e; time.sleep(2 + a * 2)
    return 0, {'_net': str(last)[:100]}


def step(name, st, j, extra=None):
    d = {'name': name, 'http': st, 'success': j.get('success'),
         'errors': [{'code': e.get('code'), 'message': e.get('message')}
                    for e in (j.get('errors') or [])][:2]}
    if extra: d.update(extra)
    out['steps'].append(d); save()
    print('  [%-26s] HTTP %s success=%s %s'
          % (name, st, j.get('success'), d['errors'] or ''), flush=True)
    return j.get('success') is True


def find_auth():
    """常见认证方式全试一遍，找到能通的那套头。"""
    raw, s = CF, CF.strip()
    variants = [
        ('bearer_raw', {'Authorization': 'Bearer ' + raw}),
        ('bearer_trim', {'Authorization': 'Bearer ' + s}),
        ('bearer_no_cfat', {'Authorization': 'Bearer ' + s[5:]}),
        ('token_scheme', {'Authorization': 'Token ' + s}),
        ('user_service_key', {'X-Auth-User-Service-Key': s}),
        ('x_auth_key_only', {'X-Auth-Key': s}),
    ]
    endpoints = [('verify', '/user/tokens/verify'),
                 ('account', '/accounts/%s/workers/scripts' % ACC)]
    for name, extra in variants:
        h = {'Accept': 'application/json', 'User-Agent': 'cf-edge-bridge'}
        h.update(extra)
        for ep_name, ep in endpoints:
            st, j = q('GET', ep, hdr=h, tries=1)
            ok = st == 200 and j.get('success') is True
            out.setdefault('probes', []).append(
                {'name': name + '/' + ep_name, 'http': st, 'ok': ok})
            save()
            if ok:
                AUTH.clear(); AUTH.update(h)
                out['auth_used'] = name + '/' + ep_name
                save()
                print('  认证采用', name + '/' + ep_name, flush=True)
                return True
    return False


def raw(path):
    u = ('https://api.github.com/repos/rainbowcrr-sys/openclaw-terminal/contents/'
         + path + '?ref=main&t=' + str(time.time()))
    req = urllib.request.Request(u, headers={
        'Accept': 'application/vnd.github.raw', 'User-Agent': 'cf-edge-bridge',
        'Authorization': 'Bearer ' + os.environ.get('GH_TOKEN', '')})
    return urllib.request.urlopen(req, timeout=30).read()


KNOWN_ZONE = 'a982eb1e2711eac5e01dbad248abaf9e'   # de5.net，历史部署实测有效

def zone_id():
    for nm in (SITE_HOST, 'de5.net'):
        st, j = q('GET', '/zones?name=' + nm + '&per_page=50')
        for z in (j.get('result') or []):
            if z.get('name') in (nm, 'de5.net'):
                return z['id']
    st, j = q('GET', '/zones?per_page=50')
    for z in (j.get('result') or []):
        if z.get('name') == 'de5.net':
            return z['id']
    # 令牌没有「列 zone」权限时，用已知 zone id 直接校验后兜底
    st, j = q('GET', '/zones/' + KNOWN_ZONE)
    r = j.get('result') or {}
    if st == 200 and r.get('id'):
        print('  zone_id 用已知值兜底:', r.get('id'), flush=True)
        return r['id']
    return ''


def bind(host, svc, zid, doms):
    """绑定自定义域名；POST workers/domains 被拒就回退 zone 级 route + DNS。"""
    exist = [d for d in doms if d.get('hostname') == host]
    if exist and all(d.get('service') == svc for d in exist):
        step('bind_' + host, 200, {'success': True}, {'note': '已存在'})
        return
    for d in exist:
        q('DELETE', '/accounts/%s/workers/domains/%s' % (ACC, d.get('id')))
    st, r = q('POST', '/accounts/%s/workers/domains' % ACC,
              {'zone_id': zid, 'hostname': host,
               'service': svc, 'environment': 'production'})
    if step('bind_' + host, st, r):
        return
    print('  POST workers/domains 被拒，回退 zone route + DNS', flush=True)
    pattern = host + '/*'
    st1, j1 = q('GET', '/zones/%s/workers/routes' % zid)
    routes = j1.get('result') or []
    same = [x for x in routes if x.get('pattern') == pattern]
    if same and all(x.get('script') == svc for x in same):
        step('route_' + host, 200, {'success': True}, {'note': '已存在'})
    else:
        for x in same:
            q('DELETE', '/zones/%s/workers/routes/%s' % (zid, x.get('id')))
        st2, r2 = q('POST', '/zones/%s/workers/routes' % zid,
                    {'pattern': pattern, 'script': svc})
        step('route_' + host, st2, r2)
    st3, j3 = q('GET', '/zones/%s/dns_records?name=%s' % (zid, host))
    recs = [x for x in (j3.get('result') or []) if x.get('type') in ('A', 'AAAA', 'CNAME')]
    if recs:
        step('dns_' + host, 200, {'success': True}, {'note': '已存在'})
    else:
        st4, r4 = q('POST', '/zones/%s/dns_records' % zid,
                    {'type': 'A', 'name': host, 'content': '192.0.2.1',
                     'proxied': True, 'ttl': 1})
        step('dns_' + host, st4, r4)


def unbind_old(zid, doms):
    """彻底摘掉旧 1Panel 入口：域名绑定 / route / DNS。"""
    for d in doms:
        if d.get('hostname') == OLD_HOST:
            st, r = q('DELETE', '/accounts/%s/workers/domains/%s' % (ACC, d.get('id')))
            step('unbind_domain_old', st, r)
    st, j = q('GET', '/zones/%s/workers/routes' % zid)
    for x in (j.get('result') or []):
        if str(x.get('pattern', '')).startswith(OLD_HOST):
            st2, r2 = q('DELETE', '/zones/%s/workers/routes/%s' % (zid, x.get('id')))
            step('del_route_old', st2, r2)
    st, j = q('GET', '/zones/%s/dns_records?name=%s' % (zid, OLD_HOST))
    for x in (j.get('result') or []):
        st2, r2 = q('DELETE', '/zones/%s/dns_records/%s' % (zid, x.get('id')))
        step('del_dns_old', st2, r2)


def verify():
    time.sleep(10)
    checks = []
    for host, extra in ((SITE_HOST, ''), (TERM_HOST, ''),
                        (TERM_HOST, '?k=' + KEY)):
        item = {'url': 'https://' + host + '/' + ('?k=***' if extra else '')}
        try:
            item['ips'] = sorted({x[4][0]
                                  for x in socket.getaddrinfo(host, 443)})[:3]
        except Exception as e:
            item['ips'] = []; item['dns_err'] = str(e)[:80]
        try:
            req = urllib.request.Request('https://' + host + '/' + extra,
                                         headers={'User-Agent': 'cf-edge-bridge'})
            with urllib.request.urlopen(req, timeout=20) as f:
                item['http'] = f.status
                item['body'] = f.read(120).decode(errors='replace')
        except urllib.error.HTTPError as e:
            item['http'] = e.code
            try: item['body'] = e.read(120).decode(errors='replace')
            except Exception: item['body'] = ''
        except Exception as e:
            item['http'] = 0; item['err'] = str(e)[:100]
        checks.append(item)
        print('  %-62s ips=%s http=%s'
              % (item['url'][:60], item.get('ips'), item.get('http')), flush=True)
    out['verify'] = checks; save()


def main():
    print('=== 0. 认证探测 ===', flush=True)
    if not find_auth():
        out['ok'] = False; out['hint'] = 'Cloudflare 令牌认证失败'
        save(); return 1
    print('\n=== 1. zone / 现有绑定 ===', flush=True)
    zid = zone_id()
    out['zone_id'] = zid; save()
    print('  zone_id =', zid or '（无）', flush=True)
    if not zid:
        out['ok'] = False; save(); return 1
    st, j = q('GET', '/accounts/%s/workers/domains' % ACC)
    doms = j.get('result') or []
    out['domains_before'] = [d.get('hostname') for d in doms]
    print('  现有域名:', out['domains_before'], flush=True)

    print('\n=== 2. 摘掉旧 1Panel 入口 ===', flush=True)
    unbind_old(zid, doms)

    print('\n=== 3. 上传两个 Worker ===', flush=True)
    try:
        site = raw('workers/site-edge.js')
        panel = raw('workers/panel-edge.js').replace(b'__PANEL_KEY__', KEY.encode())
        for name, js in (('fw-site-edge', site), ('fw-panel-edge', panel)):
            st, r = q('PUT', '/accounts/%s/workers/scripts/%s' % (ACC, name),
                      body=js, ctype='application/javascript')
            step('put_' + name, st, r, {'bytes': len(js)})
    except Exception as e:
        out['steps'].append({'name': 'worker_source', 'success': False,
                             'error': str(e)[:150]}); save()

    print('\n=== 4. 绑定新入口 ===', flush=True)
    st, j = q('GET', '/accounts/%s/workers/domains' % ACC)
    doms2 = j.get('result') or []
    bind(SITE_HOST, 'fw-site-edge', zid, doms2)
    bind(TERM_HOST, 'fw-panel-edge', zid, doms2)

    print('\n=== 5. 实测固定入口 ===', flush=True)
    verify()
    st, fin = q('GET', '/accounts/%s/workers/domains' % ACC)
    out['domains_final'] = [d.get('hostname') for d in (fin.get('result') or [])]
    out['site_url'] = 'https://' + SITE_HOST
    out['terminal_url'] = 'https://' + TERM_HOST
    out['ok'] = True
    save()
    print('=== 完成 ===', flush=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        out['exception'] = str(e)[:300]; out['ok'] = False; save()
        print('FATAL', out['exception'], flush=True)
        sys.exit(1)
