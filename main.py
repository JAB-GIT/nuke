"""
main.py - Punto de entrada de "Nuke".

Demonio ligero en segundo plano (~0 % CPU en reposo) con:
  - Escucha de atajos globales vía API nativa de Windows `RegisterHotKey`
    (0 % CPU, inmune a distribuciones de teclado/Shift+5->% y compatible con
    botones USB macro HID incluyendo F13-F24) + fallback automático a `pynput`.
  - Icono discreto en la bandeja del sistema (`pystray`) con opciones:
      * Probar detonación
      * Pausar / Reanudar
      * Salir
  - Atajo de emergencia configurable (`Ctrl + Alt + Shift + Q`) para cerrar el
    demonio y tecla `ESC` para abortar la animación en curso.
  - Modo `--test` por línea de comandos para disparar una prueba directa.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys
import threading
import time
from typing import Callable, Dict, Optional, Set, Tuple

if os.name == "nt":
    from ctypes import wintypes
    from engine import NukeEngine, enable_dpi_awareness
    enable_dpi_awareness()
    import pystray
    from pystray import Menu, MenuItem
    from assets_proc import generate_tray_icon
else:
    wintypes = None  # type: ignore[assignment]
    pystray = None  # type: ignore[assignment]
    Menu = None  # type: ignore[assignment]
    MenuItem = None  # type: ignore[assignment]

# ===========================================================================
# CONFIGURACIÓN PRINCIPAL (Fácil de adaptar al botón USB macro HID)
# ===========================================================================

# Atajo global para detonar la pantalla (soporta ctrl, alt, shift, win, 0-9, a-z, f1-f24)
TRIGGER_HOTKEY = "ctrl+alt+shift+r"

# Atajo de emergencia para cerrar completamente el demonio en segundo plano
QUIT_HOTKEY = "ctrl+alt+shift+q"

# True = cubre todos los monitores del escritorio virtual (ideal para 2 monitores)
# False = cubre únicamente el monitor principal
MULTIMONITOR = True

# Origen de la explosión en configuraciones multimonitor:
#   "per_monitor"    -> cada monitor explota simultáneamente desde su propio centro
#   "virtual_center" -> una gran explosión desde el centro del escritorio virtual completo
#   "active_monitor" -> explota desde el monitor donde se encuentra el cursor del ratón
BLAST_MODE = "per_monitor"

# Archivo WAV opcional junto al .exe o script (si no existe, se sintetiza proceduralmente)
CUSTOM_SOUND_FILE = "explosion.wav"

# Vibración previa (segundos) antes de la explosión (0.0 = detonación instantánea)
PRE_SHAKE_SEC = 1.0

# Motor de variación: hace que cada detonación sea natural y distinta a la anterior
# (ritmo, tamaño de fragmentos, epicentro, física, paletas, disipación y audio)
RANDOMIZE_BLAST = True

# Estilos visuales habilitados para la randomización (puedes quitar los que no quieras):
#   "incendiaria" -> explosión clásica blanco-naranja
#   "demolicion"  -> flash marfil y polvo de obra (guiño Revit!)
#   "electrica"   -> sobrecarga azul-cian eléctrico con chispas intensas
#   "radiactiva"  -> pulso ámbar/verde ácido sutil
ALLOWED_STYLES = ("incendiaria", "demolicion", "electrica", "radiactiva")

# Color / luminosidad del humo (desde carbón oscuro hasta vapor de agua):
#   "auto"   -> varía aleatoriamente en cada detonación entre todos los tonos
#   "carbon" -> humo oscuro de combustión
#   "gris"   -> humo gris medio realista
#   "polvo"  -> ceniza / polvo gris claro
#   "vapor"  -> vapor de agua claro casi blanco
#   o una tupla RGB directa, p. ej.: (230, 238, 248)
SMOKE_COLOR = "auto"

# Cooldown mínimo (segundos) entre detonaciones para evitar rebotes del botón USB
TRIGGER_COOLDOWN_SEC = 0.6

# Mostrar logs de latencia y FPS por consola (útil durante pruebas)
DEBUG_LOG = False


# ===========================================================================
# Parseo de atajos a Virtual-Key de Windows (compatible con cualquier idioma)
# ===========================================================================

_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012

_SPECIAL_VKS: Dict[str, int] = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "pause": 0x13,
    "scrolllock": 0x91,
    "printscreen": 0x2C,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},      # F1..F24 (muy usados en botones USB HID)
    **{f"numpad{i}": 0x60 + i for i in range(10)},    # Numpad 0..9
}


def parse_hotkey(hotkey_str: str) -> Tuple[int, int]:
    """Convierte una cadena tipo 'ctrl+alt+shift+5' en (win32_modifiers, virtual_key)."""
    parts = [p.strip().lower() for p in hotkey_str.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Atajo vacío inválido: {hotkey_str!r}")

    mods = 0
    vk: Optional[int] = None

    for token in parts:
        if token in ("ctrl", "control"):
            mods |= _MOD_CONTROL
        elif token == "alt":
            mods |= _MOD_ALT
        elif token == "shift":
            mods |= _MOD_SHIFT
        elif token in ("win", "windows", "super", "cmd"):
            mods |= _MOD_WIN
        elif token in _SPECIAL_VKS:
            vk = _SPECIAL_VKS[token]
        elif len(token) == 1 and ("a" <= token <= "z" or "0" <= token <= "9"):
            vk = ord(token.upper())
        else:
            raise ValueError(f"Tecla no reconocida en atajo {hotkey_str!r}: {token!r}")

    if vk is None:
        raise ValueError(f"El atajo {hotkey_str!r} debe incluir una tecla principal.")

    return mods, vk


# ===========================================================================
# Listener de atajos globales (Win32 RegisterHotKey + fallback pynput)
# ===========================================================================

class GlobalHotkeyDaemon:
    """
    Escucha atajos globales con ~0.0 % CPU usando `user32.RegisterHotKey`.
    Si algún atajo ya estuviera reservado por otra aplicación, cae automáticamente
    a un listener `pynput` basado en Virtual-Keys.
    """

    def __init__(
        self,
        trigger_combo: str,
        quit_combo: str,
        on_trigger: Callable[[], None],
        on_quit: Callable[[], None],
        debug_log: bool = False,
    ) -> None:
        self.trigger_mods, self.trigger_vk = parse_hotkey(trigger_combo)
        self.quit_mods, self.quit_vk = parse_hotkey(quit_combo)
        self.on_trigger = on_trigger
        self.on_quit = on_quit
        self.debug_log = debug_log

        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._stop_event = threading.Event()
        self._pynput_listener = None

    def start(self) -> None:
        if os.name == "nt":
            self._thread = threading.Thread(
                target=self._run_win32_loop,
                name="NukeHotkeyThread",
                daemon=True,
            )
            self._thread.start()
        else:
            self._start_pynput_fallback()

    def _run_win32_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = int(kernel32.GetCurrentThreadId())

        ok_trigger = bool(
            user32.RegisterHotKey(
                None,
                1,
                self.trigger_mods | _MOD_NOREPEAT,
                self.trigger_vk,
            )
        )
        ok_quit = bool(
            user32.RegisterHotKey(
                None,
                2,
                self.quit_mods | _MOD_NOREPEAT,
                self.quit_vk,
            )
        )

        if not ok_trigger or not ok_quit:
            # Liberar lo que se haya registrado y usar pynput como fallback
            if ok_trigger:
                user32.UnregisterHotKey(None, 1)
            if ok_quit:
                user32.UnregisterHotKey(None, 2)
            if self.debug_log:
                print("[Nuke] RegisterHotKey ocupado; activando fallback pynput.", flush=True)
            self._start_pynput_fallback()
            return

        if self.debug_log:
            print(f"[Nuke] Atajos Win32 registrados: disparo={TRIGGER_HOTKEY}, salir={QUIT_HOTKEY}", flush=True)

        msg = wintypes.MSG()
        try:
            while not self._stop_event.is_set():
                # GetMessageW duerme en el kernel -> 0.00 % CPU
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                if msg.message == _WM_HOTKEY:
                    if msg.wParam == 1:
                        self.on_trigger()
                    elif msg.wParam == 2:
                        self.on_quit()
                        break
        finally:
            user32.UnregisterHotKey(None, 1)
            user32.UnregisterHotKey(None, 2)

    def _start_pynput_fallback(self) -> None:
        """Fallback seguro por Virtual-Key (inmune a Shift+5 -> '%')."""
        from pynput import keyboard

        pressed_vks: Set[int] = set()
        ctrl_vks = {0x11, 0xA2, 0xA3}
        alt_vks = {0x12, 0xA4, 0xA5}
        shift_vks = {0x10, 0xA0, 0xA1}
        win_vks = {0x5B, 0x5C}

        def current_mods() -> int:
            m = 0
            if pressed_vks & ctrl_vks:
                m |= _MOD_CONTROL
            if pressed_vks & alt_vks:
                m |= _MOD_ALT
            if pressed_vks & shift_vks:
                m |= _MOD_SHIFT
            if pressed_vks & win_vks:
                m |= _MOD_WIN
            return m

        def key_to_vk(key) -> Optional[int]:
            vk = getattr(key, "vk", None)
            if vk is not None:
                return int(vk)
            val = getattr(key, "value", None)
            if val is not None and getattr(val, "vk", None) is not None:
                return int(val.vk)
            return None

        def on_press(key) -> None:
            vk = key_to_vk(key)
            if vk is None:
                return
            is_new = vk not in pressed_vks
            pressed_vks.add(vk)
            if not is_new:
                return
            mods = current_mods()
            if vk == self.trigger_vk and mods == self.trigger_mods:
                self.on_trigger()
            elif vk == self.quit_vk and mods == self.quit_mods:
                self.on_quit()

        def on_release(key) -> None:
            vk = key_to_vk(key)
            if vk is not None:
                pressed_vks.discard(vk)

        self._pynput_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._pynput_listener.daemon = True
        self._pynput_listener.start()

    def stop(self) -> None:
        self._stop_event.set()
        if os.name == "nt" and self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._pynput_listener is not None:
            try:
                self._pynput_listener.stop()
            except Exception:
                pass


# ===========================================================================
# Controlador de la aplicación (Bandeja del sistema + Hilo principal Pygame)
# ===========================================================================

class NukeApp:
    def __init__(self, debug_log: bool = DEBUG_LOG) -> None:
        self.debug_log = debug_log
        self.engine = NukeEngine(
            multimonitor=MULTIMONITOR,
            blast_mode=BLAST_MODE,
            custom_sound_file=CUSTOM_SOUND_FILE,
            pre_shake_sec=PRE_SHAKE_SEC,
            randomize_blast=RANDOMIZE_BLAST,
            allowed_styles=ALLOWED_STYLES,
            smoke_color=SMOKE_COLOR,
            debug_log=debug_log,
        )

        self._paused = False
        self._running_anim = False
        self._last_finish_ts = 0.0
        self._lock = threading.Lock()

        # Eventos para despertar el hilo principal con 0 % CPU en reposo
        self._wake_event = threading.Event()
        self._trigger_requested = False
        self._trigger_delay_sec = 0.0
        self._quit_requested = False

        self._icon_active = generate_tray_icon(paused=False)
        self._icon_paused = generate_tray_icon(paused=True)
        self._tray: Optional[pystray.Icon] = None
        self._hotkeys: Optional[GlobalHotkeyDaemon] = None

    def request_trigger(self, ignore_pause: bool = False, delay_sec: float = 0.0) -> None:
        with self._lock:
            if self._quit_requested or self._running_anim:
                return
            if self._paused and not ignore_pause:
                return
            if time.perf_counter() - self._last_finish_ts < TRIGGER_COOLDOWN_SEC:
                return
            self._trigger_requested = True
            self._trigger_delay_sec = delay_sec
        self._wake_event.set()

    def toggle_pause(self, icon: Optional[pystray.Icon] = None, item: Optional[MenuItem] = None) -> None:
        with self._lock:
            self._paused = not self._paused
            paused = self._paused
        if self._tray is not None:
            self._tray.icon = self._icon_paused if paused else self._icon_active
            self._tray.title = "Nuke (Pausado)" if paused else "Nuke"
            try:
                self._tray.update_menu()
            except Exception:
                pass

    def request_quit(self, icon: Optional[pystray.Icon] = None, item: Optional[MenuItem] = None) -> None:
        with self._lock:
            self._quit_requested = True
        self._wake_event.set()

    def _start_tray(self) -> None:
        menu = Menu(
            MenuItem(
                "Probar detonación",
                # Pequeña pausa de 0.25 s para que el menú contextual desaparezca antes de la captura
                lambda icon, item: self.request_trigger(ignore_pause=True, delay_sec=0.25),
            ),
            MenuItem(
                "Pausar",
                self.toggle_pause,
                checked=lambda item: self._paused,
            ),
            Menu.SEPARATOR,
            MenuItem("Salir", self.request_quit),
        )
        self._tray = pystray.Icon(
            name="Nuke",
            icon=self._icon_active,
            title="Nuke",
            menu=menu,
        )
        self._tray.run_detached()

    def run(self) -> None:
        # 1. Pre-inicializar motor, texturas procedurales, audio y malla en RAM
        self.engine.prepare()

        # 2. Arrancar icono en bandeja y escucha global de atajos
        self._start_tray()
        self._hotkeys = GlobalHotkeyDaemon(
            trigger_combo=TRIGGER_HOTKEY,
            quit_combo=QUIT_HOTKEY,
            on_trigger=lambda: self.request_trigger(ignore_pause=False, delay_sec=0.0),
            on_quit=self.request_quit,
            debug_log=self.debug_log,
        )
        self._hotkeys.start()

        if self.debug_log:
            print(
                f"[Nuke] Activo en segundo plano. Disparo: {TRIGGER_HOTKEY} | Salir: {QUIT_HOTKEY}",
                flush=True,
            )

        # 3. Bucle principal bloqueante (0.0 % CPU mientras espera)
        try:
            while True:
                self._wake_event.wait()
                self._wake_event.clear()

                with self._lock:
                    if self._quit_requested:
                        break
                    should_run = self._trigger_requested
                    delay = self._trigger_delay_sec
                    self._trigger_requested = False
                    self._trigger_delay_sec = 0.0
                    if should_run:
                        self._running_anim = True

                if should_run:
                    if delay > 0.0:
                        time.sleep(delay)
                    try:
                        self.engine.trigger(rearm_after=True)
                    finally:
                        with self._lock:
                            self._running_anim = False
                            self._last_finish_ts = time.perf_counter()
        except KeyboardInterrupt:
            pass
        finally:
            self._cleanup()

    def _cleanup(self) -> None:
        if self._hotkeys is not None:
            self._hotkeys.stop()
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        self.engine.shutdown()


# ===========================================================================
# Protección contra instancias duplicadas en Windows (Mutex con nombre)
# ===========================================================================

def _acquire_single_instance_mutex():
    if os.name != "nt":
        return None
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, False, "Local\\NukeDesktopPrank_SingleInstance_v1")
    last_err = kernel32.GetLastError()
    # ERROR_ALREADY_EXISTS = 183
    if last_err == 183:
        if mutex:
            kernel32.CloseHandle(mutex)
        return False
    return mutex


def _run_overlay_worker(debug: bool = False) -> None:
    """
    Proceso worker dedicado a SDL2/Metal para macOS:
    Mantiene pre-calentadas las ventanas GPU ocultas en su propio Main Thread.
    IMPORTANTE: La lectura bloqueante de `sys.stdin` corre en un hilo secundario
    y despierta al hilo principal mediante `pygame.event.post()`, mientras el
    hilo principal duerme en `pygame.event.wait()` (bombeando el RunLoop nativo
    de Cocoa con 0 % CPU, evitando ventanas congeladas y el disco de colores).
    """
    if sys.platform == "darwin":
        import platform_mac
        platform_mac.hide_dock_icon()

    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    import pygame
    from engine import NukeEngine

    engine = NukeEngine(
        multimonitor=MULTIMONITOR,
        blast_mode=BLAST_MODE,
        custom_sound_file=CUSTOM_SOUND_FILE,
        pre_shake_sec=PRE_SHAKE_SEC,
        randomize_blast=RANDOMIZE_BLAST,
        allowed_styles=ALLOWED_STYLES,
        smoke_color=SMOKE_COLOR,
        debug_log=debug,
    )
    engine.prepare()

    ev_trigger = pygame.event.custom_type()
    ev_quit = pygame.event.custom_type()

    def _stdin_reader() -> None:
        try:
            for line in sys.stdin:
                cmd = line.strip().upper()
                if cmd == "QUIT":
                    pygame.event.post(pygame.event.Event(ev_quit))
                    return
                if cmd == "TRIGGER":
                    pygame.event.post(pygame.event.Event(ev_trigger))
        except Exception:
            pass
        # EOF en stdin -> cerrar worker limpiamente
        try:
            pygame.event.post(pygame.event.Event(ev_quit))
        except Exception:
            pass

    reader = threading.Thread(target=_stdin_reader, name="NukeStdinReader", daemon=True)
    reader.start()

    print("READY", flush=True)

    try:
        while True:
            # pygame.event.wait() delega en el RunLoop de Cocoa (0.0 % CPU y 0 beachball)
            ev = pygame.event.wait()
            if ev.type == ev_quit or ev.type == pygame.QUIT:
                break
            if ev.type == ev_trigger:
                try:
                    engine.trigger(rearm_after=True)
                finally:
                    print("DONE", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        engine.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="Nuke - Efecto explosivo local de pantalla")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Ejecuta una detonación inmediata de prueba y sale.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Imprime métricas de latencia y FPS por consola.",
    )
    parser.add_argument(
        "--overlay-worker",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()

    debug = DEBUG_LOG or args.debug

    if args.overlay_worker:
        _run_overlay_worker(debug=debug)
        return

    if args.test:
        if sys.platform == "darwin":
            import platform_mac
            platform_mac.hide_dock_icon()
            if not platform_mac.check_screen_recording_permission():
                print(
                    "[Nuke macOS] Aviso: falta permiso de 'Grabación de pantalla'. "
                    "Actívalo en Ajustes del Sistema > Privacidad y Seguridad.",
                    flush=True,
                )
        from engine import NukeEngine
        engine = NukeEngine(
            multimonitor=MULTIMONITOR,
            blast_mode=BLAST_MODE,
            custom_sound_file=CUSTOM_SOUND_FILE,
            pre_shake_sec=PRE_SHAKE_SEC,
            randomize_blast=RANDOMIZE_BLAST,
            allowed_styles=ALLOWED_STYLES,
            smoke_color=SMOKE_COLOR,
            debug_log=True,
        )
        engine.prepare()
        engine.trigger()
        engine.shutdown()
        return

    # --- Ruta macOS: demonio nativo rumps + CGEventTap + worker SDL2/Metal ---
    if sys.platform == "darwin":
        import platform_mac
        lock_fh = platform_mac.acquire_mac_single_instance()
        if lock_fh is False:
            sys.exit(0)
        try:
            platform_mac.run_macos_daemon(
                script_path=os.path.abspath(__file__),
                trigger_hotkey=TRIGGER_HOTKEY,
                quit_hotkey=QUIT_HOTKEY,
                cooldown_sec=TRIGGER_COOLDOWN_SEC,
                debug_log=debug,
            )
        finally:
            try:
                lock_fh.close()
            except Exception:
                pass
        return

    # --- Ruta Windows: demonio original RegisterHotKey + pystray + D3D11 ---
    mutex = _acquire_single_instance_mutex()
    if mutex is False:
        # Ya existe una instancia de Nuke corriendo en segundo plano
        sys.exit(0)

    try:
        app = NukeApp(debug_log=debug)
        app.run()
    finally:
        if mutex and os.name == "nt":
            ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
