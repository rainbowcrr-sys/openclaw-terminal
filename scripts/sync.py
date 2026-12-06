import os, json, base64, time, urllib.request, urllib.error

REPO = os.environ['GITHUB_REPOSITORY']
TOKEN = os.environ['GH_TOKEN']
TICKET = os.environ['TICKET']
RUN_DIR = os.environ['RUN_DIR']
PATH = f'state/live/{TICKET}.json'
API = f'https://api.github.com/repos/{REPO}/contents/{PATH}'
H = {
    'Authorization': 'Bearer ' + TOKEN,
    'Accept': 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
    'User-Agent': 'openclaw-terminal-sync',
    'Content-Type': 'application/json',
}

def req(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers=H)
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
        return 0, {'message': str(e)}

def current_sha():
    st, j = req('GET', API + '?t=' + str(time.time()))
    return j.get('sha') if st == 200 else None

def read_lines():
    p = os.path.join(RUN_DIR, 'stdout.log')
    try:
        return open(p, errors='replace').read().splitlines()
    except Exception:
        return []

def push(lines, done, exit_code, sha):
    payload = {
        'ticket': TICKET,
        'lines': lines,
        'done': done,
        'exit_code': exit_code,
        'at': time.time(),
    }
    body = {
        'message': 'live: ' + TICKET,
        'content': base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode(),
        'branch': os.environ.get('BRANCH', 'main'),
    }
    if sha: body['sha'] = sha
    st, j = req('PUT', API, body)
    if st in (200, 201):
        return (j.get('content') or {}).get('sha') or sha
    # 并发/缓存冲突：重取 sha 再试
    return current_sha()

sha = current_sha()
last_n = -1
last_done = False
while True:
    lines = read_lines()
    done = os.path.exists(os.path.join(RUN_DIR, 'DONE'))
    ec_path = os.path.join(RUN_DIR, 'exit_code.txt')
    ec = None
    if done and os.path.exists(ec_path):
        try: ec = int(open(ec_path).read().strip())
        except Exception: pass
    if len(lines) != last_n or done != last_done:
        sha = push(lines, done, ec, sha)
        last_n, last_done = len(lines), done
    if done:
        # 多推一次确保最终态落盘
        time.sleep(1)
        sha = push(read_lines(), True, ec, sha)
        break
    time.sleep(2)
