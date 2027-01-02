@echo off
cd /d "%~dp0"
py -c "import fastapi, uvicorn, requests, websockets.sync.client" 2>nul || (
  echo Installing dependencies...
  py -m pip install -q -r requirements.txt || (
    echo Could not install the dependencies. Check your internet connection and try again.
    pause
    exit /b 1
  )
)
echo Starting Paper Desk on http://localhost:8000  - press Ctrl+C to stop
rem Open the browser once the server answers. Gives up after about 30 seconds.
start "" /b powershell -NoProfile -Command "for ($i = 0; $i -lt 60; $i++) { try { $null = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://localhost:8000/api/config; Start-Process http://localhost:8000; break } catch { Start-Sleep -Milliseconds 500 } }"
py -m uvicorn server:app --port 8000 --timeout-graceful-shutdown 3
pause
