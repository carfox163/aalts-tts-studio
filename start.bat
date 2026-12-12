@echo off
chcp 65001 >nul
title AALTS TTS Studio
cd /d "%~dp0"

echo ================================================================
echo   AALTS TTS Studio  —— 本地高音质语音工坊
echo   控制台: http://127.0.0.1:8765/   注入: 书签代码见「复制书签代码」
echo ================================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [X] 没找到 python，请先安装 Python 3.9+ 并勾选 Add to PATH
  pause & exit /b 1
)

python -c "import edge_tts" >nul 2>nul
if errorlevel 1 (
  echo [*] 首次运行，正在安装 edge-tts ...
  python -m pip install -U edge-tts
  if errorlevel 1 (
    echo [!] edge-tts 安装失败，可换国内源： python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple edge-tts
    echo     服务仍可启动，此时只能用 Windows SAPI 引擎。
  )
)

python -c "import win32com.client" >nul 2>nul
if errorlevel 1 (
  echo [*] 安装 pywin32（用于调用 Windows SAPI / NaturalVoiceSAPIAdapter）...
  python -m pip install -U pywin32
)

echo.
python server.py --port 8765
pause
