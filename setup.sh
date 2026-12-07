#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SOURCE="$PROJECT_DIR/skills/douyin-video-analysis"
REQUIREMENTS_FILE="$PROJECT_DIR/requirements.txt"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if [[ ! -d "$SKILL_SOURCE" ]]; then
  echo "未找到 Skill 目录: $SKILL_SOURCE" >&2
  exit 1
fi

echo "=== 1. 安装 Python 运行环境与依赖 ==="
VENV_DIR="$PROJECT_DIR/.venv"
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  echo "正在创建虚拟环境 .venv ..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
else
  echo "已检测到 .venv，跳过创建。"
fi
echo "正在安装依赖 ($REQUIREMENTS_FILE) ..."
"$VENV_DIR/bin/python" -m pip install -r "$REQUIREMENTS_FILE"

echo ""
echo "=== 2. 安装 douyin-video-analysis Skill ==="
TARGETS=()
for candidate in "$HOME/.agents/skills" "$HOME/.codex/skills" "$HOME/.claude/skills"; do
  if [[ -d "$candidate" ]]; then
    TARGETS+=("$candidate")
  fi
done
if [[ ${#TARGETS[@]} -eq 0 ]]; then
  TARGETS=("$HOME/.agents/skills")
fi

for target_root in "${TARGETS[@]}"; do
  mkdir -p "$target_root"
  dest_dir="$target_root/douyin-video-analysis"
  rm -rf "$dest_dir"
  cp -R "$SKILL_SOURCE" "$dest_dir"
  echo "已安装 Skill 到: $dest_dir"
done

echo ""
echo "=== 3. 下一步：启动服务与配置 MCP ==="
echo "macOS / Linux 请先设置浏览器路径环境变量，例如："
echo '  export DOUYIN_CHROME_PATH="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"'
echo "启动本地服务：  .venv/bin/python server.py"
echo "验证服务握手：  .venv/bin/python scripts/check_mcp.py"
echo ""
echo "在你的 AI 客户端 MCP 配置中添加："
echo '[mcp_servers.douyin-video-service]'
echo 'url = "http://127.0.0.1:8002/mcp"'