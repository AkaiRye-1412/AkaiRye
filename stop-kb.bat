@echo off
REM 停止 AkaiRye 售后工作台（结束监听 8686 的进程）
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = (Get-NetTCPConnection -LocalPort 8686 -State Listen -ErrorAction SilentlyContinue).OwningProcess; if ($p) { Stop-Process -Id $p -Force; Write-Host ('已停止，PID ' + $p) } else { Write-Host '工作台没有在运行' }"
