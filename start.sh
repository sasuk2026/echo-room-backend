#!/usr/bin/env bash
# 一步植入：启动回音室后端
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
export SKILL_PATH="${SKILL_PATH:-/home/lingxi/skills}"
export ECHO_PORT="${ECHO_PORT:-8650}"
cd "$DIR"
echo "正在启动回音室后端（端口 $ECHO_PORT）..."
exec python3 server.py
