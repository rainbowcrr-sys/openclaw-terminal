"""接力兜底：判断「有没有活着的 VM」，而不是「状态文件写没写 ready」。

踩过的坑：状态文件会残留 ready，但指向的 VM 早已结束。旧逻辑一看
status==ready 就跳过，结果接力链断掉，所有域名一起不可用。现在改成：

  1. 只要 session.yml / standby.yml 有 in_progress / queued 的 run → 不干预
  2. 一台都没有 → 不管 status 是什么，都标 switching、恢复接力、派发主会话
  3. 用一次性标记避免多台同时补派发

env: GITHUB_REPOSITORY / GH_TOKEN / GITHUB_RUN_ID / BRANCH
"""
import os, json, base64, time, urllib.request, urllib.error

REPO = os.environ.get('GITHUB_REPOSITORY', 'rainbowcrr-sys/openclaw-terminal')
TOKEN = os.environ.get('GH_TOKEN', '')
SID = str(os.environ.get('GITHUB_RUN_ID', ''))
BRANCH = os.environ.get('BRANCH', 'main')
H = {'Authorization': 'Bearer ' + TOKEN,
     'Accept': 'application/vnd.github+json',
     'X-GitHub-Api-Version': '2022-11-28',
     'User-Agent': 'openclaw-terminal-standby-guard',
     'Content-Type': 'application/json'}
BASE = 'https://api.github.com/repos/' + REPO


def req(m, path, body=None, timeout=40):
    r = urllib.request.Request(BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=m, headers=H)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f:
            raw = f.read(); return f.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try: j = json.loads(e.read() or b'{}')
        except Exception: j = {}
        return e.code, j
    except Exception as e:
        return 0, {'_neterr': str(e)[:110]}


def content_json(path):
    st, j = req('GET', '/contents/' + path + '?t=' + str(time.time()))
    if st != 200 or 'content' not in j: return None
    try: return json.loads(base64.b64decode(j['content']))
    except Exception: return None


def active_runs(wf):
    st, j = req('GET', '/actions/workflows/%s/runs?per_page=15&t=%d' % (wf, int(time.time())))
    if st != 200: return []
    return [x for x in j.get('workflow_runs', [])
            if x.get('status') in ('in_progress', 'queued', 'pending', 'waiting')]


def put_json(path, obj, msg):
    body = {'message': msg, 'branch': BRANCH,
            'content': base64.b64encode(json.dumps(obj, ensure_ascii=False, indent=2).encode()).decode()}
    st, j = req('GET', '/contents/' + path + '?t=' + str(time.time()))
    if st == 200: body['sha'] = j.get('sha')
    return req('PUT', '/contents/' + path, body)[0]


def delete(path):
    st, j = req('GET', '/contents/' + path + '?t=' + str(time.time()))
    if st == 200 and j.get('sha'):
        return req('DELETE', '/contents/' + path,
                   {'message': 'relay: 清理陈旧锁', 'sha': j['sha'], 'branch': BRANCH})[0]
    return 404


def mark_switching():
    """只把 status 改掉，保留 site/io/panel，避免把还活着的隧道抹掉。"""
    try:
        st, j = req('GET', '/contents/state/services.json?t=' + str(time.time()))
        cur = {}
        if st == 200:
            try: cur = json.loads(base64.b64decode(j['content']))
            except Exception: cur = {}
        cur['status'] = 'switching'
        cur['version'] = int(time.time() * 1000)
        cur['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        body = {'message': 'relay: 无活 VM，标切换中', 'branch': BRANCH,
                'content': base64.b64encode(json.dumps(cur, ensure_ascii=False, indent=2).encode()).decode()}
        if st == 200: body['sha'] = j.get('sha')
        r = req('PUT', '/contents/state/services.json', body)
        print('标 switching ->', r[0], flush=True)
    except Exception as e:
        print('标 switching 失败', str(e)[:110], flush=True)


def main():
    sess = active_runs('session.yml')
    stand = active_runs('standby.yml')
    print('活跃会话 %d / 影子机 %d' % (len(sess), len(stand)), flush=True)
    if sess or stand:
        print('有活 VM，本轮不干预', flush=True); return 0

    # 一台活机器都没有 —— 状态文件里的 ready 是残留，必须恢复接力链
    svc = content_json('state/services.json') or {}
    print('无活 VM（残留 status=%s），开始恢复接力链' % svc.get('status', '?'), flush=True)
    mark_switching()
    delete('state/relay.off')
    delete('state/standby_ready.json')

    # 一次性标记：避免同一轮多台机器重复派发
    mark = content_json('state/standby_dispatch.json') or {}
    if str(mark.get('by', '')) == SID and SID:
        print('本轮已派发过（by=%s），跳过' % SID, flush=True); return 0
    put_json('state/standby_dispatch.json',
             {'by': SID, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
              'reason': 'no_active_vm'},
             'relay: 无活 VM 兜底派发')

    # 派发主会话（session.yml 会完整恢复：快照 + 保险箱 + 隧道 + 所有守护）
    st2, _ = req('POST', '/actions/workflows/session.yml/dispatches',
                 {'ref': BRANCH, 'inputs': {}})
    print('兜底 dispatch session.yml -> HTTP %s' % st2, flush=True)
    if st2 not in (204, 201, 200):
        st3, _ = req('POST', '/actions/workflows/standby.yml/dispatches',
                     {'ref': BRANCH, 'inputs': {'prev_run_id': SID}})
        print('回退 dispatch standby.yml -> HTTP %s' % st3, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
