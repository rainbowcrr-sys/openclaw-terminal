#!/usr/bin/env bash
# 三条独立 cloudflared 快速隧道：
#   site → VM:8088（PTY I/O；接入自己的站点时改回实际端口）
#   io   → VM:8088 （pty_bridge 的低延迟 PTY I/O，/io/out 长轮询 + /io/in 直写）
# 管理终端页本身不走隧道：openclawterminal.rainbowcrrsys.de5.net
# 由 panel-edge Worker 直接返回页面，并把同域 /io/* 反代到 io 隧道。
#
# 幂等：已有域名就不动它（避免反复重开触发 trycloudflare 429 限流）。
# 某条拿不到域名时只重启那一条，最多 4 轮。
set -u
SITE_PORT="${SITE_PORT:-8088}"
IO_PORT="${IO_PORT:-8088}"
REPO="${GITHUB_REPOSITORY:-rainbowcrr-sys/openclaw-terminal}"
SITE_HOST="framework.rainbowcrrsys.de5.net"
TERM_HOST="openclawterminal.rainbowcrrsys.de5.net"
SITE_LOG=/tmp/cf_site.log
IO_LOG=/tmp/cf_io.log
AUTH=(-H "Authorization: Bearer ${GH_TOKEN:-}" -H "Accept: application/vnd.github.raw")

echo "[expose] site:$SITE_PORT io:$IO_PORT term:$TERM_HOST"

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "[expose] 安装 cloudflared…"
  sudo -n curl -fsSL \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64" \
    -o /usr/local/bin/cloudflared || { echo "[expose] ✗ 下载失败"; exit 1; }
  sudo -n chmod +x /usr/local/bin/cloudflared
fi

ensure_tunnel() {
  local port="$1" log="$2" metrics="$3" url=""
  for round in 1 2 3 4; do
    if ! pgrep -f "cloudflared.*127.0.0.1:$port" >/dev/null 2>&1; then
      : > "$log"
      nohup setsid cloudflared tunnel --no-autoupdate \
        --url "http://127.0.0.1:$port" --metrics "127.0.0.1:$metrics" \
        </dev/null >"$log" 2>&1 & disown 2>/dev/null || true
      echo "[expose] 隧道 :$port 第 $round 轮拉起" >&2
    else
      echo "[expose] 隧道 :$port 进程已在" >&2
    fi
    for i in $(seq 1 30); do
      url=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$log" 2>/dev/null | head -1)
      [ -n "$url" ] && break
      sleep 2
    done
    if [ -n "$url" ]; then echo "$url"; return 0; fi
    echo "[expose] 隧道 :$port 第 $round 轮没拿到域名（可能 429），只重启这一条" >&2
    pkill -f "cloudflared.*127.0.0.1:$port" 2>/dev/null || true
    sleep 12
  done
  echo ""
}

SITE=$(ensure_tunnel "$SITE_PORT" "$SITE_LOG" 39281)
IO=$(ensure_tunnel "$IO_PORT" "$IO_LOG" 39283)
if [ -z "$SITE" ] || [ -z "$IO" ]; then
  echo "[expose] ✗ 域名没拿全 site=${SITE:-空} io=${IO:-空}"
  tail -n 6 "$SITE_LOG" 2>/dev/null; tail -n 6 "$IO_LOG" 2>/dev/null
  exit 1
fi
echo "[expose] ✓ site $SITE"
echo "[expose] ✓ io   $IO"

UPD=scripts/svc_update.py
if [ ! -s "$UPD" ]; then
  curl -fsS "${AUTH[@]}" \
    "https://api.github.com/repos/$REPO/contents/scripts/svc_update.py?ref=main" \
    -o /tmp/svc_update.py 2>/dev/null || true
  UPD=/tmp/svc_update.py
fi
python3 - "$SITE" "$IO" "$SITE_HOST" "$TERM_HOST" > /tmp/svc_patch.json <<'PY'
import json, sys, os
p = {
  "site": sys.argv[1],
  "io": sys.argv[2],               # 低延迟 PTY I/O 隧道（同域 /io/* 反代用）
  "panel": "https://" + sys.argv[4],
  "site_url": "https://" + sys.argv[3],
  "panel_url": "https://" + sys.argv[4],
  "note": "纯架构骨架：无固定站点业务；接力只换隧道不改域名",
  "vm_id": os.environ.get('GITHUB_RUN_ID', ''),
}
if os.environ.get('SET_READY') == '1':
    p['status'] = 'ready'
elif os.environ.get('SET_SWITCHING') == '1':
    p['status'] = 'switching'
print(json.dumps(p))
PY
if [ -s "$UPD" ]; then
  python3 "$UPD" "$(cat /tmp/svc_patch.json)"
else
  echo "[expose] ⚠ svc_update.py 不可用，手工入口 site=$SITE io=$IO"
fi
echo "[expose] done"
