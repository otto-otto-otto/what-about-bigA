@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m pip install -q -r requirements.txt
echo 外盘行情看板: http://127.0.0.1:8000
python -m uvicorn app:app --host 127.0.0.1 --port 8000
