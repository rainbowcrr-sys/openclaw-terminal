# VM 接力框架（纯架构骨架）

纯架构骨架模板：从框架仓库 1:1 复制，不含任何历史数据。

## 有什么

- 主会话 / 影子机预热 / 接力兜底：`.github/workflows/session.yml`、`standby.yml`、`relay.yml`
- 命令下发与产物入库：`command.yml`、状态镜像 `mirror.yml`
- 全自动持久化：`scripts/autosave.py`（每轮 3~10 分钟扫描）
- 全量数据加密保险箱：`scripts/data_vault.py`：整棵 `/home/runner` + `/var/www` `/srv` `/opt/...` 只以密文进仓库（AES-256-CBC + PBKDF2 + HMAC，密钥在 Actions Secret `DATA_ENC_KEY`）。只排除可重建的大块：runner 自带工具链、5.2GB 模型权重、npm 缓存与全局依赖 —— 这些由启动脚本自动重装/重拉，路径与内容换机后都在
- 快照 / 安装重放：`scripts/snapshot.py`、`scripts/replay_install.py`
- 固定域名边缘层：`workers/site-edge.js`、`workers/panel-edge.js` + `cf-setup.yml` / `edge-deploy.yml`
- 网页 Ubuntu 终端：`index.html`（ANSI 256 色）+ `scripts/pty_bridge.py`
- 接力还原：`state/restore.sh`（解快照 → 解密 → 交还属主 → 重放安装 → 拉起自愈守护 → 起隧道）
- OpenClaw/Ollama 自愈守护：`scripts/openclaw_boot.sh`，20 秒一轮，缺啥补啥；只有当前主 VM 连频道，预热机不抢 bot token

## 没有什么

Web 服务、PHP、静态站、社区 / 文章 / 编辑器、周榜 Worker ——
**任何站点业务都不在**。要建站，自己把应用与 Web 服务配置加进来，
再在 `state/restore.sh` 里补上安装与启动步骤。

## 要改的地方

1. 仓库名已固定为 `rainbowcrr-sys/openclaw-terminal`，无需再改。
2. 终端入口 `openclawterminal.rainbowcrrsys.de5.net`；主站占位 `framework.rainbowcrrsys.de5.net`。Worker 名 `fw-site-edge` / `fw-panel-edge`。
3. Secrets 配：`PANEL_KEY`、`DATA_ENC_KEY`、`CF_API_TOKEN`、`CF_ACCOUNT_ID`、`MIRROR_TOKEN`。
4. 镜像仓库 `openclaw-terminal-status`（public）（`mirror.yml` 往里写 `services.json` 和 `index.html`）。

## 一次接力怎么走

主 VM 每 1~3 小时随机结束 → 提前 15 分钟派发影子机 → 影子机跑 `state/restore.sh`
解回快照与保险箱 → 起隧道、健康检查绿了写 `ready` → 边缘 Worker 取版本号最大的
`services.json` 把固定域名切到新隧道 → 旧 VM 保温 8 分钟后被平台回收。

数据分三层：源码在仓库、用户数据在加密包、钥匙在平台 Secret。
进程内存、`/tmp` 临时文件、未提交的表单草稿不持久化。
