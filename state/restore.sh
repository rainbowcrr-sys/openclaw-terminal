#!/usr/bin/env bash
# 纯架构骨架：临时 VM 接力时的数据继承。
# 只做：解回文件快照 → 解密加密保险箱 → 交还属主 → 重放安装清单
# → 起 ssh 与隧道。
# 不含 Web 服务 / PHP / 静态站 / 任何应用代码：站点业务由使用方自行加入。
set -u
REPO="${GITHUB_REPOSITORY:-rainbowcrr-sys/openclaw-terminal}"
BRANCH="${BRANCH:-main}"
TOKEN="${GH_TOKEN:-}"
RUN_ID="${GITHUB_RUN_ID:-local}"
MAN=/tmp/autosave_manifest.json
TARGZ=/tmp/autosave_restore.tar.gz
A=(-H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github.raw")
BASE="https://api.github.com/repos/$REPO/contents"
echo "[restore] run=$RUN_ID repo=$REPO"
if [ -n "${DATA_ENC_KEY:-}" ]; then
  # /run 属 root，runner 直接重定向会失败 → 密钥写不进去 → 整轮保险箱 missing_key。
  # 用 sudo tee 写，autosave/data_vault 以 root 运行可直接读。
  sudo -n mkdir -p /run/community 2>/dev/null || mkdir -p /run/community 2>/dev/null || true
  printf '%s' "$DATA_ENC_KEY" | sudo -n tee /run/community/key >/dev/null 2>&1     || printf '%s' "$DATA_ENC_KEY" > /run/community/key 2>/dev/null || true
  sudo -n chmod 600 /run/community/key 2>/dev/null || chmod 600 /run/community/key 2>/dev/null || true
  unset DATA_ENC_KEY
fi
echo "[1] 明文快照按原路径解回"
curl -fsS "${A[@]}" "$BASE/state/autosave/manifest.json?ref=$BRANCH&t=$(date +%s)" -o "$MAN" 2>/dev/null || true
if [ -s "$MAN" ]; then
  SID=$(python3 -c 'import json;print(json.load(open("/tmp/autosave_manifest.json")).get("id",""))' 2>/dev/null || true)
  N=$(python3 -c 'import json;print(json.load(open("/tmp/autosave_manifest.json")).get("parts",0))' 2>/dev/null || echo 0)
  echo "[1] 快照 $SID（$N 片）"
  : > "$TARGZ"
  for i in $(seq -w 0 $((N-1))); do
    curl -fsS "${A[@]}" "$BASE/state/autosave/$SID/part_$i?ref=$BRANCH&t=$(date +%s)" >> "$TARGZ" 2>/dev/null || true
  done
  if [ -s "$TARGZ" ]; then sudo -n tar xzf "$TARGZ" -C / 2>/dev/null || true; echo "[1] OK 解回完成"; fi
else
  echo "[1] 无快照（首次会话），保持空环境"
fi
echo "[2] 下载加密包并解密"
curl -fsS "${A[@]}" "$BASE/scripts/data_vault.py?ref=$BRANCH&t=$(date +%s)" -o /tmp/data_vault.py 2>/dev/null || true
VN=0
if [ -s /tmp/data_vault.py ]; then
  python3 /tmp/data_vault.py restore 2>&1 | tail -n 12 || true
  VN=$(python3 -c 'import json;print(json.load(open("/tmp/vault_result.json")).get("files",0))' 2>/dev/null || echo 0)
fi
echo "[2] OK 保险箱还原 $VN 个成员"
echo "[2.5] 交还属主（保险箱由 root 解包，不交还则应用读不到状态树）"
sudo -n chown -R runner:runner /home/runner 2>/dev/null || true
echo "[3] 重放安装状态"
curl -fsS "${A[@]}" "$BASE/scripts/replay_install.py?ref=$BRANCH&t=$(date +%s)" -o /tmp/replay_install.py 2>/dev/null || true
if [ -s /tmp/replay_install.py ]; then sudo -n -E python3 /tmp/replay_install.py 2>&1 | tail -n 20 || true; fi
echo "[4] 起 sshd"
sudo -n bash -c 'printf "PasswordAuthentication yes\nPermitRootLogin no\n" > /etc/ssh/sshd_config.d/00-openclaw-terminal.conf' 2>/dev/null || true
sudo -n mkdir -p /run/sshd 2>/dev/null || true
sudo -n systemctl enable --now ssh 2>/dev/null || sudo -n /usr/sbin/sshd -p 22 >/dev/null 2>&1 || true
echo "[5] 起隧道并写服务清单"
bash scripts/expose_panel.sh || true
echo "[6] 记录本次还原"
python3 - <<'PYIN' 2>/dev/null || true
import json, os, time, base64, urllib.request
p = {"restored_at": time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
     "session_id": os.environ.get('GITHUB_RUN_ID','local'),
     "stack": "纯架构骨架（无站点业务）",
     "vault_files": int(os.environ.get('VAULT_FILES','0') or 0)}
tok = os.environ.get('GH_TOKEN',''); repo = os.environ.get('GITHUB_REPOSITORY','')
if tok and repo:
    h = {'Authorization':'Bearer '+tok,'Accept':'application/vnd.github+json','User-Agent':'restore','Content-Type':'application/json'}
    u = 'https://api.github.com/repos/%s/contents/state/last_restore.json' % repo
    b = {'message':'persist: state/last_restore.json','content':base64.b64encode(json.dumps(p).encode()).decode(),'branch':'main'}
    try:
        with urllib.request.urlopen(urllib.request.Request(u+'?t='+str(time.time()),headers=h),timeout=20) as f:
            b['sha']=json.loads(f.read())['sha']
    except Exception: pass
    try: urllib.request.urlopen(urllib.request.Request(u,data=json.dumps(b).encode(),method='PUT',headers=h),timeout=25)
    except Exception: pass
PYIN
echo "[restore] done"
