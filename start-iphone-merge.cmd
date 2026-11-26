@echo off
chcp 65001 >nul
cd /d "%~dp0"
py -3 iphone_merge.py
if errorlevel 1 (
  echo.
  echo Не удалось запустить программу. Установите Python 3 с сайта python.org.
  pause
)
