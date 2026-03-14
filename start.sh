#!/bin/bash
# OpenClaw Token Monitor 启动脚本

cd /home/admin/openclaw-token-monitor

# 创建虚拟环境（如果不存在）
if [ ! -d "venv" ]; then
    python3 -m venv venv
    source venv/bin/activate
    pip install flask gunicorn -q
else
    source venv/bin/activate
fi

exec gunicorn --bind 0.0.0.0:5060 --workers 2 --timeout 30 app:app