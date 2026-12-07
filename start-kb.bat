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

REM ---- frontend build: dist is not committed (see .gitignore) ----
REM Rebuild when either:
REM   (a) dist\index.html is missing (fresh clone / first run), or
REM   (b) any build input under frontend\ is newer than dist\index.html.
REM (b) matters after "git pull": dist keeps the OLD bundle, so the
REM browser still shows the old UI while the sources are already new.
REM A full tsc+vite build takes ~4s, cheap enough to check every start.
set "BUILD_NEED=0"
set "INSTALL_NEED=0"
set "BUILD_REASON="

if not exist "%~dp0frontend\dist\index.html" (
  set "BUILD_NEED=1"
  set "BUILD_REASON=dist missing"
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$d=(Get-Item -LiteralPath '%~dp0frontend\dist\index.html').LastWriteTime; $p=@('%~dp0frontend\src','%~dp0frontend\public','%~dp0frontend\index.html','%~dp0frontend\vite.config.ts','%~dp0frontend\tsconfig.json','%~dp0frontend\package.json','%~dp0frontend\package-lock.json'); $n=@(Get-ChildItem -LiteralPath $p -Recurse -File -ErrorAction SilentlyContinue | Where-Object {$_.LastWriteTime -gt $d}).Count; if($n -gt 0){exit 1}"
  if errorlevel 1 (
    set "BUILD_NEED=1"
    set "BUILD_REASON=source newer than dist"
  )
)

REM ---- npm install when node_modules is missing or package.json moved on ----
if not exist "%~dp0frontend\node_modules" (
  set "INSTALL_NEED=1"
) else (
  if not exist "%~dp0frontend\node_modules\.package-lock.json" (
    set "INSTALL_NEED=1"
  ) else (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "if((Get-Item -LiteralPath '%~dp0frontend\package.json').LastWriteTime -gt (Get-Item -LiteralPath '%~dp0frontend\node_modules\.package-lock.json').LastWriteTime){exit 1}"
    if errorlevel 1 set "INSTALL_NEED=1"
  )
)

if "%BUILD_NEED%"=="1" (
  echo [%date% %time%] frontend rebuild needed ^(%BUILD_REASON%^) >> "%LOG%"
  where npm >nul 2>&1
  if errorlevel 1 (
    echo [%date% %time%] [WARN] npm not found; install Node.js then run: cd frontend ^&^& npm install ^&^& npm run build >> "%LOG%"
  ) else (
    pushd "%~dp0frontend"
    if "%INSTALL_NEED%"=="1" (
      echo [%date% %time%] node_modules missing or stale, running npm install >> "%LOG%"
      call npm install >> "%LOG%" 2>&1
    )
    echo [%date% %time%] running npm run build >> "%LOG%"
    call npm run build >> "%LOG%" 2>&1
    if errorlevel 1 (
      echo [%date% %time%] [WARN] frontend build failed; UI stays on the old dist until fixed >> "%LOG%"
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
