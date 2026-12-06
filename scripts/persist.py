"""把本地文件通过 Contents API 推回仓库（接力后信息不丢）。

用法: python3 scripts/persist.py <本地路径> [仓库内路径]
环境变量: GITHUB_REPOSITORY, GH_TOKEN
"""
import os, sys, json, base64, time, urllib.request, urllib.error

REPO = os.environ['GITHUB_REPOSITORY']
TOKEN = os.environ['GH_TOKEN']
BRANCH = os.environ.get('BRANCH', 'main')
H = {
    'Authorization': 'Bearer ' + TOKEN,
    'Accept': 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
    'User-Agent': 'openclaw-terminal-persist',
    'Content-Type': 'application/json',
}

def req(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers=H)
    last = None
    for a in range(5):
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
    print('persist: net err', last, flush=True)
    return 0, {}

def main():
    local = sys.argv[1]
    remote = sys.argv[2] if len(sys.argv) > 2 else local
    raw = open(local, 'rb').read()
    api = 'https://api.github.com/repos/%s/contents/%s' % (REPO, remote)
    body = {
        'message': 'persist: ' + remote,
        'content': base64.b64encode(raw).decode(),
        'branch': BRANCH,
    }
    for a in range(4):
        st, j = req('GET', api + '?t=' + str(time.time()))
        if st == 200: body['sha'] = j['sha']
        else: body.pop('sha', None)
        st, j = req('PUT', api, body)
        if st in (200, 201):
            print('persist ok:', remote, st, flush=True)
            return 0
        print('persist retry', a, st, str(j.get('message', ''))[:120], flush=True)
        time.sleep(2)
    print('persist FAILED:', remote, flush=True)
    return 1

if __name__ == '__main__':
    sys.exit(main())
