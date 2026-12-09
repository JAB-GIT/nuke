@echo off
setlocal
cd /d "%~dp0"

echo ========================================================
echo   Compilando Nuke.exe (portable, un solo archivo, sin consola)
echo ========================================================

python -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo [INFO] PyInstaller no encontrado. Instalando dependencias...
    python -m pip install -r requirements.txt
)

python -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --noconsole ^
    --name Nuke ^
    --hidden-import pystray._win32 ^
    --hidden-import pynput.keyboard._win32 ^
    --hidden-import pynput.mouse._win32 ^
    --exclude-module platform_mac ^
    --exclude-module rumps ^
    --exclude-module tkinter ^
    --exclude-module matplotlib ^
    --exclude-module scipy ^
    --exclude-module pandas ^
    --exclude-module PyQt6 ^
    --exclude-module PySide6 ^
    main.py

if errorlevel 1 (
    echo.
    echo [ERROR] Fallo la compilacion con PyInstaller.
    pause
    exit /b 1
)

echo.
echo [OK] Ejecutable generado en: %~dp0dist\Nuke.exe
echo [TIP] Opcionalmente puedes colocar un archivo 'explosion.wav' junto a Nuke.exe
echo       para reemplazar el sonido procedural de explosion.
pause
