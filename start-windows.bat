@echo off
chcp 65001 >nul
title DLNA 音乐中控
cd /d "%~dp0"

rem ---- 找 Python（3.8+ 即可，无需 pip 装任何东西）----
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY where py >nul 2>nul && set "PY=py"
if not defined PY (
  echo [x] 没找到 Python。
  echo     请到 https://www.python.org/downloads/windows/ 下载 3.8 以上版本，
  echo     安装第一步一定要勾选 "Add python.exe to PATH"，装完重开本窗口。
  echo.
  pause
  exit /b 1
)

rem ---- 防火墙提示只在首次出现：点「允许访问」即可，否则手机连不上 ----
echo [i] 启动中，浏览器稍后自动打开 http://127.0.0.1:18085
echo [i] 手机上访问：http://本机局域网IP:18085（页面顶部会显示音箱是否已找到）
echo [i] 这个窗口不能关；关掉就等于停服务。
echo.

start "" /b cmd /c "timeout /t 4 >nul & start "" http://127.0.0.1:18085/"
%PY% dlna_music.py

echo.
echo 服务已退出（退出码 %ERRORLEVEL%）。按任意键关闭窗口。
pause >nul
