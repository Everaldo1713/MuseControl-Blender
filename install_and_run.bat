@echo off
chcp 65001 >nul
title MuseControl - Ponte HTML <-> Blender 5.1.2

cd /d "%~dp0"

echo ============================================
echo   MuseControl - Instalador e Iniciador
echo ============================================
echo.

echo [1/4] Verificando Python...
python --version 2>nul
if errorlevel 1 (
    echo ERRO: Python nao encontrado. Instale em python.org
    pause
    exit /b 1
)

echo [2/4] Verificando dependencias...
python -c "import flask, flask_cors, pygetwindow" 2>nul
if errorlevel 1 (
    echo Instalando flask, flask-cors, pyautogui, pygetwindow...
    pip install flask flask-cors pyautogui pygetwindow --quiet
    if errorlevel 1 (
        echo ERRO: Falha ao instalar dependencias
        pause
        exit /b 1
    )
)

echo [3/4] Liberando porta 5050 caso haja versao antiga rodando...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":5050 " ^| findstr "LISTENING"') do (
    taskkill /PID %%a /F >nul 2>&1
)

echo [4/4] Iniciando MuseControl...
echo.
echo   Painel Web : http://127.0.0.1:5050/
echo   Pressione CTRL+C para parar
echo.
start "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:5050/"
python ponte.py
pause
