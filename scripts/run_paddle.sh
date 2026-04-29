#!/usr/bin/env bash
# 启动 PaddleOCR 版后端
set -e
cd "$(dirname "$0")/.."

if [ -d "venv" ]; then
    # shellcheck disable=SC1091
    source venv/bin/activate
fi

python bid_analysis_paddle.py
