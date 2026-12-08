#!/usr/bin/env bash
# 会话容器启动时自动装好本地 AI：Ollama + 轻量模型 + OpenCode
# 幂等：已装则跳过，失败不阻断 PTY 启动
set -u
export PATH="$HOME/.opencode/bin:$HOME/.local/bin:$PATH"

if ! command -v ollama >/dev/null 2>&1; then
  curl -fsSL https://ollama.com/install.sh | sh || true
fi
if ! curl -fsS --max-time 3 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  (sudo systemctl enable --now ollama >/dev/null 2>&1 || (setsid nohup ollama serve >/tmp/ollama.log 2>&1 </dev/null &))
  sleep 4
fi
ollama pull qwen3.5:4b || ollama pull qwen2.5:1.5b || true

if ! command -v opencode >/dev/null 2>&1; then
  curl -fsSL https://opencode.ai/install | bash || true
fi
export PATH="$HOME/.opencode/bin:$PATH"

mkdir -p "$HOME/.config/opencode"
cat > "$HOME/.config/opencode/opencode.json" <<'JSON'
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "ollama": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Ollama Local",
      "options": { "baseURL": "http://127.0.0.1:11434/v1" },
      "models": {
        "qwen3.5:4b": { "name": "Qwen3.5 4B Local" },
        "qwen2.5:1.5b": { "name": "Qwen2.5 1.5B Local" }
      }
    }
  },
  "model": "ollama/qwen3.5:4b"
}
JSON

# ---- Codex CLI（OpenAI 开源）接本地 Ollama ----
if ! command -v codex >/dev/null 2>&1; then
  npm config set prefix "$HOME/.local" >/dev/null 2>&1 || true
  npm i -g @openai/codex || true
fi
mkdir -p "$HOME/.codex"
printf 'model = "qwen3.5:4b"\nmodel_provider = "ollama"\noss_provider = "ollama"\n' > "$HOME/.codex/config.toml"
export PATH="$HOME/.local/bin:$PATH"

echo "SETUP_LOCAL_AI_OK ollama=$(command -v ollama || echo missing) opencode=$(command -v opencode || echo missing)"
