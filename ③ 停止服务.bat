@echo off
chcp 936 >nul
cd /d "%~dp0"
set "PY=python.exe"
"%PY%" "launcher.py" stop
echo.
echo 已发送停止指令，详情见「启动器日志.txt」。
echo.
pause
