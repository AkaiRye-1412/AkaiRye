@echo off
REM ============================================================
REM  AkaiRye workbench - start backend (serves built frontend)
REM  URL  : http://127.0.0.1:8686
REM  Log  : data\logs\server.log
REM  Stop : run stop-kb.bat
REM  NOTE : keep this file ASCII-only. cmd reads .bat with the
REM         system code page (GBK on zh-CN), so UTF-8 Chinese
REM         in REM/echo can be misparsed and even executed.
REM ============================================================
setlocal
cd /d "%~dp0backend"

if not exist "%~dp0data\logs" mkdir "%~dp0data\logs"
set "LOG=%~dp0data\logs\server.log"

REM ---- frontend fallback: dist is not committed (see .gitignore) ----
REM On a fresh clone there is no dist\index.html, so build it here
REM instead of asking the user to run npm install / build by hand.
if not exist "%~dp0frontend\dist\index.html" (
  echo [%date% %time%] frontend/dist not found, start building >> "%LOG%"
  where npm >nul 2>&1
  if errorlevel 1 (
    echo [%date% %time%] [WARN] npm not found; install Node.js then run: cd frontend ^&^& npm install ^&^& npm run build >> "%LOG%"
  ) else (
    pushd "%~dp0frontend"
    if not exist "node_modules" (
      echo [%date% %time%] node_modules missing, running npm install >> "%LOG%"
      call npm install >> "%LOG%" 2>&1
    )
    echo [%date% %time%] running npm run build >> "%LOG%"
    call npm run build >> "%LOG%" 2>&1
    if errorlevel 1 (
      echo [%date% %time%] [WARN] frontend build failed; UI will 404 until fixed >> "%LOG%"
    ) else (
      echo [%date% %time%] frontend build done >> "%LOG%"
    )
    popd
  )
)

REM CPU-friendly: avoid saturating every core
set OMP_NUM_THREADS=1
set MKL_NUM_THREADS=1
set PYTHONIOENCODING=utf-8

echo [%date% %time%] starting workbench >> "%LOG%"
python run.py >> "%LOG%" 2>&1
