@echo off
cd /d "%~dp0"
echo Starting Paper Desk Server...
start http://localhost:8000
py -m uvicorn server:app --port 8000 --reload
pause
