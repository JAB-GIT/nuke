#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

ARCH_RAW="$(uname -m)"
if [[ "$ARCH_RAW" == "arm64" ]]; then
    ARCH_LABEL="AppleSilicon"
else
    ARCH_LABEL="Intel"
fi

echo "========================================================"
echo "  Compilando Nuke.app para macOS ($ARCH_LABEL / $ARCH_RAW)"
echo "========================================================"

python3 -m PyInstaller \
    --noconfirm \
    --clean \
    --onedir \
    --windowed \
    --name Nuke \
    --osx-bundle-identifier com.nuke.desktopprank \
    --collect-data pygame \
    --hidden-import platform_mac \
    --hidden-import rumps \
    --hidden-import AppKit \
    --hidden-import Quartz \
    --hidden-import Foundation \
    --hidden-import objc \
    --hidden-import pynput.keyboard._darwin \
    --hidden-import pynput.mouse._darwin \
    --exclude-module pystray \
    --exclude-module tkinter \
    --exclude-module matplotlib \
    --exclude-module scipy \
    --exclude-module pandas \
    --exclude-module PyQt6 \
    --exclude-module PySide6 \
    main.py

echo "[INFO] Verificando recursos de pygame (pygame_icon.bmp para SDL2 Metal)..."
if ! find "dist/Nuke.app" -name "pygame_icon*" | grep -q .; then
    echo "[ERROR] Falta pygame_icon* dentro de dist/Nuke.app (requerido por pygame._sdl2.video.Window)."
    exit 1
fi

PLIST="dist/Nuke.app/Contents/Info.plist"

echo "[INFO] Configurando Info.plist (LSUIElement, Retina HiDPI y permisos TCC)..."
/usr/libexec/PlistBuddy -c "Delete :LSUIElement" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "$PLIST"

/usr/libexec/PlistBuddy -c "Delete :NSHighResolutionCapable" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSHighResolutionCapable bool true" "$PLIST"

/usr/libexec/PlistBuddy -c "Delete :NSScreenCaptureUsageDescription" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSScreenCaptureUsageDescription string 'Nuke necesita capturar la pantalla para renderizar el efecto explosivo en tiempo real.'" "$PLIST"

/usr/libexec/PlistBuddy -c "Delete :NSAccessibilityUsageDescription" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSAccessibilityUsageDescription string 'Nuke necesita Accesibilidad para escuchar el atajo global en segundo plano.'" "$PLIST"

echo "[INFO] Aplicando firma ad-hoc local (codesign)..."
codesign --force --deep --sign - "dist/Nuke.app"

ZIP_OUT="dist/Nuke-macOS-${ARCH_LABEL}.zip"
rm -f "$ZIP_OUT"
echo "[INFO] Empaquetando $ZIP_OUT (conservando symlinks y firma)..."
ditto -c -k --sequesterRsrc --keepParent "dist/Nuke.app" "$ZIP_OUT"

echo ""
echo "[OK] App generada en: dist/Nuke.app"
echo "[OK] Paquete listo en: $ZIP_OUT"
echo ""
echo "Primer uso en el Mac destino:"
echo "  1. Descomprimir y mover Nuke.app a Aplicaciones (o cualquier carpeta)."
echo "  2. Si macOS bloquea la app no notarizada, ejecutar en Terminal:"
echo "       xattr -cr /ruta/a/Nuke.app"
echo "  3. Al abrirla, conceder permisos en Ajustes del Sistema > Privacidad y Seguridad:"
echo "       - Grabacion de pantalla"
echo "       - Accesibilidad"
echo "  4. Atajo por defecto: Control + Option + Shift + R (ESC aborta, Ctrl+Opt+Shift+Q cierra)."
