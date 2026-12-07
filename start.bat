@echo off
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul
title SVN 代码统计看板

set "NOBROWSER="
if /i "%~1"=="-NoBrowser" set "NOBROWSER=1"
if /i "%~1"=="--no-browser" set "NOBROWSER=1"

echo ============================================
echo   SVN 代码统计看板 - 一键启动
echo ============================================
echo.

if not exist "config.yml" (
  echo [错误] 未找到 config.yml
  echo 请先运行 deploy.ps1，或复制 config.example.yml 为 config.yml 并修改仓库地址。
  echo.
  pause
  exit /b 1
)

set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"

"%PYTHON%" -c "import flask, yaml, openpyxl" >nul 2>&1
if errorlevel 1 (
  echo [提示] 依赖未安装，正在安装...
  "%PYTHON%" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [错误] 依赖安装失败，请先运行 deploy.ps1。
    pause
    exit /b 1
  )
)

set "PORT=8090"
"%PYTHON%" -c "import yaml;c=yaml.safe_load(open('config.yml',encoding='utf-8')) or {};print((c.get('web') or {}).get('port') or 8090)" > "%TEMP%\svn_dashboard_port.txt" 2>nul
if exist "%TEMP%\svn_dashboard_port.txt" (
  set /p PORT=<"%TEMP%\svn_dashboard_port.txt"
  del "%TEMP%\svn_dashboard_port.txt" >nul 2>&1
)

powershell -NoProfile -Command "$c=New-Object Net.Sockets.TcpClient; try{$c.Connect('127.0.0.1', %PORT%); exit 0} catch {exit 1} finally {$c.Close()}" >nul 2>&1
if not errorlevel 1 (
  echo [提示] 服务已在运行：http://127.0.0.1:%PORT%
  if not defined NOBROWSER start "" "http://127.0.0.1:%PORT%"
  powershell -NoProfile -Command "Start-Sleep -Seconds 2"
  exit /b 0
)

echo 访问地址：http://127.0.0.1:%PORT%
echo 按 Ctrl+C 停止服务。
echo.

if not defined NOBROWSER (
  start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:%PORT%'"
)

"%PYTHON%" app.py

echo.
echo 服务已停止。
pause
