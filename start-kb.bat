@echo off
REM ============================================================
REM  AkaiRye 售后工作台 —— 启动后端（同时提供已构建的前端页面）
REM  访问地址：http://127.0.0.1:8686
REM  日志：data\logs\server.log
REM  停止：运行 stop-kb.bat（或结束监听 8686 的 python 进程）
REM ============================================================
setlocal
cd /d "%~dp0backend"

if not exist "%~dp0data\logs" mkdir "%~dp0data\logs"

REM 本机 CPU 保守设置：只在需要的线程上跑，避免满载触发蓝屏
set OMP_NUM_THREADS=1
set MKL_NUM_THREADS=1
set PYTHONIOENCODING=utf-8

echo [%date% %time%] 启动工作台 >> "%~dp0data\logs\server.log"
python run.py >> "%~dp0data\logs\server.log" 2>&1
