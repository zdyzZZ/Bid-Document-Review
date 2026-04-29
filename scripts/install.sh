#!/usr/bin/env bash
# 一键安装脚本 (Linux / macOS)
# 用法:
#   bash scripts/install.sh            # 交互式选择 OCR 引擎
#   bash scripts/install.sh paddle     # 直接安装 PaddleOCR 版
#   bash scripts/install.sh tesseract  # 直接安装 Tesseract 版

set -e
cd "$(dirname "$0")/.."

PY=${PYTHON:-python3}

# ─── 选择 OCR 引擎 ───
ENGINE="${1:-}"
if [ -z "$ENGINE" ]; then
    echo "请选择 OCR 引擎："
    echo "  1) PaddleOCR  （推荐，支持 GPU 加速，中文识别率高）"
    echo "  2) Tesseract  （轻量，仅 CPU，安装简单）"
    read -p "输入 [1-2]: " choice
    case "$choice" in
        1) ENGINE="paddle" ;;
        2) ENGINE="tesseract" ;;
        *) echo "无效选项"; exit 1 ;;
    esac
fi

# ─── 创建虚拟环境 ───
if [ ! -d "venv" ]; then
    echo "[1/3] 创建虚拟环境 venv ..."
    "$PY" -m venv venv
fi
# shellcheck disable=SC1091
source venv/bin/activate

# ─── 安装依赖 ───
echo "[2/3] 升级 pip ..."
python -m pip install --upgrade pip

echo "[3/3] 安装 ${ENGINE} 版依赖 ..."
pip install -r "requirements-${ENGINE}.txt"

# ─── 系统二进制依赖提示 ───
echo
echo "============================================================"
echo " Python 依赖安装完毕。请确认以下系统二进制已安装："
echo
echo "  · poppler-utils (提供 pdftoppm，用于 PDF → 图片)"
echo "      Ubuntu/Debian:  sudo apt install poppler-utils"
echo "      macOS (brew):   brew install poppler"
if [ "$ENGINE" = "tesseract" ]; then
    echo
    echo "  · tesseract-ocr + 中文语言包 chi_sim"
    echo "      Ubuntu/Debian:  sudo apt install tesseract-ocr tesseract-ocr-chi-sim"
    echo "      macOS (brew):   brew install tesseract tesseract-lang"
fi
echo
echo " 启动服务："
echo "      bash scripts/run_${ENGINE}.sh"
echo
echo " 别忘了在 bid_analysis_${ENGINE}.py 顶部填写："
echo "      MYSQL_CONFIG  (host/user/password/database)"
echo "      AI_CONFIG     (api_key)"
echo "============================================================"
