@echo off
chcp 65001 >nul
title Sistema de Mercado - servidor
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python nao encontrado. Instale em https://www.python.org/downloads/ marcando "Add python.exe to PATH".
  pause
  exit /b 1
)
start "" /min cmd /c "timeout /t 2 >nul & start http://localhost:8000"
python servidor.py
pause
