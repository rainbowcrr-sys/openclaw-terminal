"""合并式更新 state/services.json：保留别人写的字段，只覆盖传入的片段。
每次写入都刷新 version（毫秒时间戳）与 updated_at，Worker 靠它绕 CDN 缓存。

用法: python3 scripts/svc_update.py '{"status":"ready","site":"https://..."}'
env: GITHUB_REPOSITORY / GH_TOKEN / BRANCH
"""
import os, sys, json, base64, time, urllib.request, urllib.error

REPO = os.environ['GITHUB_REPOSITORY']
TOKEN = os.environ['GH_TOKEN']
BRANCH = os.environ.get('BRANCH', 'main')
H = {'Authorization': 'Bearer ' + TOKEN,
     'Accept': 'application/vnd.github+json',
     'X-GitHub-Api-Version': '2022-11-28',
     'User-Agent': 'openclaw-terminal-svc-update',
     'Content-Type': 'application/json'}
API = 'https://api.github.com/repos/%s/contents/state/services.json' % REPO


def req(m, body=None):
    r = urllib.request.Request(API + ('?t=' + str(time.time()) if m == 'GET' else ''),
                               data=json.dumps(body).encode() if body is not None else None,
                               method=m, headers=H)
    try:
        with urllib.request.urlopen(r, timeout=40) as f:
            raw = f.read(); return f.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try: j = json.loads(raw)
        except Exception: j = {}
        return e.code, j
    except Exception as e:
        return 0, {'_neterr': str(e)[:100]}


def main():
    if len(sys.argv) < 2:
        print('用法: svc_update.py <json片段>'); return 1
    try: patch = json.loads(sys.argv[1])
    except Exception as e:
        print('片段不是 JSON:', e); return 1
    for a in range(7):
        st, j = req('GET')
        cur, sha = {}, None
        if st == 200:
            sha = j.get('sha')
            try: cur = json.loads(base64.b64decode(j['content']))
            except Exception: cur = {}
        cur.update(patch)
        cur['version'] = int(time.time() * 1000)
        cur['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        body = {'message': 'services: ' + ','.join(list(patch)[:3]),
                'content': base64.b64encode(
                    json.dumps(cur, ensure_ascii=False, indent=2).encode()).decode(),
                'branch': BRANCH}
        if sha: body['sha'] = sha
        st2, r2 = req('PUT', body)
        if st2 in (200, 201):
            print('svc ok v=%s %s' % (cur['version'], list(patch)), flush=True)
            return 0
        time.sleep(1.5 + a)
    print('svc FAILED', flush=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
