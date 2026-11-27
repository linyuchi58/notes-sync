@echo off
chcp 65001 >nul
title 高鐵追票小幫手
cd /d "%~dp0"
where py >nul 2>nul && (py -3 server.py & goto end)
where python >nul 2>nul && (python server.py & goto end)
echo.
echo 找不到 Python。請到 https://www.python.org/downloads/ 下載安裝，
echo 安裝時記得勾選「Add Python to PATH」，裝好後再雙擊這個檔案。
echo.
start https://www.python.org/downloads/
:end
pause
