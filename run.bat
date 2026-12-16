@echo off
cd /d "%~dp0"
echo Installing / checking dependencies...
py -m pip install -q -r requirements.txt
echo Starting Paper Desk on http://localhost:8000
start http://localhost:8000
py -m uvicorn server:app --port 8000 --reload
pause
