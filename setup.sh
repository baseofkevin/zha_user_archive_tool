#!/usr/bin/env bash
# 建项目自带的虚拟环境并装依赖。只需跑一次；换机器/重装系统后再跑一次即可。
set -euo pipefail
cd "$(dirname "$0")"

VENV=".venv"
PY="${PYTHON:-python3}"

if [ ! -x "$VENV/bin/python" ]; then
    echo "[setup] 创建虚拟环境：$PY -m venv $VENV"
    "$PY" -m venv "$VENV"
fi

echo "[setup] 安装依赖（requirements.txt）..."
"$VENV/bin/python" -m pip install --quiet --upgrade pip
"$VENV/bin/python" -m pip install --quiet -r requirements.txt

echo "[setup] 自检..."
"$VENV/bin/python" - <<'EOF'
import bs4, lxml, markdownify, requests
print(f"  requests {requests.__version__} / bs4 {bs4.__version__} / lxml {lxml.__version__} / markdownify ok")
try:
    import flask, markdown
    print(f"  flask {flask.__version__} / markdown {markdown.__version__}（网页阅读可用）")
except ImportError:
    print("  flask / markdown 缺失：只影响 ./web/webapp.py 网页阅读")
EOF

chmod +x zhihu_archive.py refresh_ids.py incremental_update.py web/webapp.py
mkdir -p data

echo "[setup] 完成"
echo "  用法：./zhihu_archive.py --help"
