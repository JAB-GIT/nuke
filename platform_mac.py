"""
platform_mac.py - Integración nativa con macOS (AppKit / Quartz / rumps).

Se importa exclusivamente en macOS (`sys.platform == "darwin"`) y resuelve:
  - Permisos TCC: Grabación de pantalla (Screen Recording) y Accesibilidad.
  - Ventanas overlay por encima de Menu Bar, Dock y apps en pantalla completa
    (`CGShieldingWindowLevel` + `CanJoinAllSpaces | FullScreenAuxiliary`).
  - Detección global de `ESC` vía `Quartz.CGEventSourceKeyState` y posición
    de cursor / foco de aplicación activa (`NSWorkspace`).
  - Escucha global de atajos con `Quartz.CGEventTapCreate` (0 % CPU, basado en
    keycodes físicos `kVK_*` inmunes a Option/Shift) con fallback `pynput`.
  - Icono en barra de menú (`rumps` en Main Thread) comunicándose por pipe con
    un subproceso worker pre-calentado de SDL2/Metal para evitar conflictos con
    el Main Thread de Cocoa y mantener latencia <30 ms.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Set, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

# Dependencias PyObjC (instaladas solo en macOS vía requirements-mac.txt)
try:
    import AppKit
    import Quartz
    _HAS_PYOBJC = True
except Exception:
    AppKit = None
    Quartz = None
    _HAS_PYOBJC = False

# Códigos físicos de teclado en macOS (Carbon HIToolbox Events.h kVK_*)
_MAC_KEYCODES: Dict[str, int] = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05,
    "z": 0x06, "x": 0x07, "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C,
    "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10, "t": 0x11,
    "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15, "6": 0x16, "5": 0x17,
    "9": 0x19, "7": 0x1A, "8": 0x1C, "0": 0x1D,
    "o": 0x1F, "u": 0x20, "i": 0x22, "p": 0x23,
    "l": 0x25, "j": 0x26, "k": 0x28, "n": 0x2D, "m": 0x2E,
    "return": 0x24, "enter": 0x24, "tab": 0x30, "space": 0x31,
    "backspace": 0x33, "esc": 0x35, "escape": 0x35, "delete": 0x75,
    "home": 0x73, "end": 0x77, "pageup": 0x74, "pagedown": 0x79,
    "f1": 0x7A, "f2": 0x78, "f3": 0x63, "f4": 0x76, "f5": 0x60,
    "f6": 0x61, "f7": 0x62, "f8": 0x64, "f9": 0x65, "f10": 0x6D,
    "f11": 0x67, "f12": 0x6F, "f13": 0x69, "f14": 0x6B, "f15": 0x71,
    "f16": 0x6A, "f17": 0x40, "f18": 0x4F, "f19": 0x50, "f20": 0x5A,
    "numpad0": 0x52, "numpad1": 0x53, "numpad2": 0x54, "numpad3": 0x55,
    "numpad4": 0x56, "numpad5": 0x57, "numpad6": 0x58, "numpad7": 0x59,
    "numpad8": 0x5B, "numpad9": 0x5C,
}

_KVK_ESCAPE = 0x35

# Máscaras de modificadores estándar (independientes de Quartz para pruebas multiplataforma)
_MAC_MOD_CTRL = 1 << 0
_MAC_MOD_ALT = 1 << 1
_MAC_MOD_SHIFT = 1 << 2
_MAC_MOD_CMD = 1 << 3


def parse_mac_hotkey(hotkey_str: str) -> Tuple[int, int]:
    """Convierte 'ctrl+alt+shift+r' en (mac_mod_mask, kVK_keycode)."""
    parts = [p.strip().lower() for p in hotkey_str.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Atajo vacío inválido: {hotkey_str!r}")

    mods = 0
    keycode: Optional[int] = None
    for tok in parts:
        if tok in ("ctrl", "control"):
            mods |= _MAC_MOD_CTRL
        elif tok in ("alt", "option", "opt"):
            mods |= _MAC_MOD_ALT
        elif tok == "shift":
            mods |= _MAC_MOD_SHIFT
        elif tok in ("cmd", "command", "win", "windows", "super"):
            mods |= _MAC_MOD_CMD
        elif tok in _MAC_KEYCODES:
            keycode = _MAC_KEYCODES[tok]
        else:
            raise ValueError(f"Tecla no soportada en macOS ({hotkey_str!r}): {tok!r}")

    if keycode is None:
        raise ValueError(f"El atajo {hotkey_str!r} debe incluir una tecla principal.")
    return mods, keycode


# ---------------------------------------------------------------------------
# Permisos de privacidad TCC (Screen Recording & Accessibility)
# ---------------------------------------------------------------------------

def check_screen_recording_permission() -> bool:
    """Comprueba si la app tiene permiso de Grabación de pantalla en macOS."""
    if not _HAS_PYOBJC:
        return True
    try:
        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        return True


def request_screen_recording_permission() -> bool:
    """Lanza el diálogo del sistema solicitando Grabación de pantalla (solo primera vez)."""
    if not _HAS_PYOBJC:
        return True
    try:
        return bool(Quartz.CGRequestScreenCaptureAccess())
    except Exception:
        return True


def check_accessibility_permission(prompt: bool = False) -> bool:
    """Comprueba si la app tiene permiso de Accesibilidad (AXIsProcessTrusted)."""
    try:
        app_services = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        if not prompt:
            app_services.AXIsProcessTrusted.restype = ctypes.c_bool
            return bool(app_services.AXIsProcessTrusted())
    except Exception:
        pass

    if _HAS_PYOBJC:
        try:
            import ApplicationServices  # type: ignore
            if prompt:
                opts = {ApplicationServices.kAXTrustedCheckOptionPrompt: True}
                return bool(ApplicationServices.AXIsProcessTrustedWithOptions(opts))
            return bool(ApplicationServices.AXIsProcessTrusted())
        except Exception:
            pass
    return False


def open_privacy_pane(pane: str) -> None:
    """Abre Ajustes del Sistema directamente en el panel de privacidad indicado."""
    urls = {
        "screen": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
        "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    }
    url = urls.get(pane)
    if url:
        try:
            subprocess.Popen(["open", url])
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Control de ventanas Cocoa, foco, cursor y ESC global
# ---------------------------------------------------------------------------

def hide_dock_icon() -> None:
    """Oculta el proceso del Dock y de Cmd+Tab (política Accessory)."""
    if not _HAS_PYOBJC:
        return
    try:
        app = AppKit.NSApplication.sharedApplication()
        app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    except Exception:
        pass


def get_frontmost_app():
    """Guarda la aplicación que tenía el foco antes de la detonación."""
    if not _HAS_PYOBJC:
        return None
    try:
        return AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    except Exception:
        return None


def restore_frontmost_app(app) -> None:
    """Devuelve el foco a la aplicación original al finalizar la animación."""
    if not _HAS_PYOBJC or app is None:
        return
    try:
        app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    except Exception:
        pass


def get_cursor_pos() -> Tuple[int, int]:
    """Devuelve posición global del cursor en puntos lógicos (origen arriba-izquierda)."""
    if not _HAS_PYOBJC:
        return (0, 0)
    try:
        ev = Quartz.CGEventCreate(None)
        loc = Quartz.CGEventGetLocation(ev)
        return (int(loc.x), int(loc.y))
    except Exception:
        return (0, 0)


def is_escape_pressed() -> bool:
    """Consulta directa de la tecla ESC en macOS (funciona aunque la ventana no tenga foco)."""
    if not _HAS_PYOBJC:
        return False
    try:
        return bool(
            Quartz.CGEventSourceKeyState(
                Quartz.kCGEventSourceStateCombinedSessionState,
                _KVK_ESCAPE,
            )
        )
    except Exception:
        return False


def configure_overlay_nswindow(title: str) -> None:
    """
    Eleva la NSWindow de SDL2 al nivel de escudo (`CGShieldingWindowLevel`) para
    cubrir la barra de menú, el Dock y aplicaciones en pantalla completa en todos
    los Spaces de macOS.
    """
    if not _HAS_PYOBJC:
        return
    try:
        app = AppKit.NSApplication.sharedApplication()
        wins = list(app.windows())
        targets = [w for w in wins if str(w.title()) == title]
        if not targets:
            # Fallback seguro: el proceso worker solo posee ventanas overlay
            targets = [w for w in wins if w.isVisible()]
        if not targets:
            return

        level = int(Quartz.CGShieldingWindowLevel())
        behavior = (
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary
        )
        for target in targets:
            target.setLevel_(level)
            target.setCollectionBehavior_(behavior)
            target.setHasShadow_(False)
            target.setOpaque_(True)
            target.setHidesOnDeactivate_(False)
            target.orderFrontRegardless()
    except Exception:
        pass


def hide_overlay_nswindows(titles: Optional[Set[str]] = None) -> None:
    """
    Retira inmediatamente las NSWindow del compositor WindowServer (`orderOut_`)
    y vacía la cola de eventos de AppKit/Cocoa para que nunca quede una ventana
    fantasma ni aparezca el disco de colores.
    """
    if not _HAS_PYOBJC:
        return
    try:
        app = AppKit.NSApplication.sharedApplication()
        for win in list(app.windows()):
            if titles is None or str(win.title()) in titles:
                try:
                    win.setLevel_(AppKit.NSNormalWindowLevel)
                    win.orderOut_(None)
                except Exception:
                    pass
    except Exception:
        pass


def flush_cocoa_events(ticks: int = 4) -> None:
    """Bombea brevemente el RunLoop de Cocoa para comprometer cierres de NSWindow."""
    if not _HAS_PYOBJC:
        return
    try:
        import Foundation  # type: ignore
        app = AppKit.NSApplication.sharedApplication()
        runloop = Foundation.NSRunLoop.currentRunLoop()
        for _ in range(ticks):
            # Procesar cualquier evento pendiente de AppKit sin bloquear
            while True:
                ev = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                    AppKit.NSEventMaskAny,
                    None,
                    Foundation.NSDefaultRunLoopMode,
                    True,
                )
                if ev is None:
                    break
                app.sendEvent_(ev)
            app.updateWindows()
            runloop.runUntilDate_(Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.008))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Instancia única en macOS mediante flock
# ---------------------------------------------------------------------------

def acquire_mac_single_instance():
    """Devuelve un file object bloqueado o False si ya existe otra instancia."""
    lock_dir = Path.home() / "Library" / "Caches"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "nuke_desktop_prank.lock"
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except OSError:
        fh.close()
        return False


# ---------------------------------------------------------------------------
# Escucha global de atajos en macOS (CGEventTap + fallback pynput)
# ---------------------------------------------------------------------------

class MacHotkeyDaemon:
    """
    Escucha atajos globales en macOS con ~0 % CPU usando `Quartz.CGEventTapCreate`
    sobre keycodes físicos `kVK_*` (inmune a caracteres modificados por Option/Shift).
    Si `CGEventTapCreate` falla (p. ej. sin permiso de Accesibilidad), usa `pynput`.
    """

    def __init__(
        self,
        trigger_combo: str,
        quit_combo: str,
        on_trigger: Callable[[], None],
        on_quit: Callable[[], None],
        debug_log: bool = False,
    ) -> None:
        self.trigger_mods, self.trigger_vk = parse_mac_hotkey(trigger_combo)
        self.quit_mods, self.quit_vk = parse_mac_hotkey(quit_combo)
        self.on_trigger = on_trigger
        self.on_quit = on_quit
        self.debug_log = debug_log

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._runloop = None
        self._tap = None
        self._pynput_listener = None

    def start(self) -> None:
        if _HAS_PYOBJC:
            self._thread = threading.Thread(
                target=self._run_cgeventtap,
                name="NukeMacHotkeyThread",
                daemon=True,
            )
            self._thread.start()
        else:
            self._start_pynput_fallback()

    def _flags_to_mask(self, flags: int) -> int:
        mask = 0
        if flags & Quartz.kCGEventFlagMaskControl:
            mask |= _MAC_MOD_CTRL
        if flags & Quartz.kCGEventFlagMaskAlternate:
            mask |= _MAC_MOD_ALT
        if flags & Quartz.kCGEventFlagMaskShift:
            mask |= _MAC_MOD_SHIFT
        if flags & Quartz.kCGEventFlagMaskCommand:
            mask |= _MAC_MOD_CMD
        return mask

    def _run_cgeventtap(self) -> None:
        def callback(proxy, event_type, event, refcon):
            if event_type in (
                Quartz.kCGEventTapDisabledByTimeout,
                Quartz.kCGEventTapDisabledByUserInput,
            ):
                if self._tap is not None:
                    Quartz.CGEventTapEnable(self._tap, True)
                return event

            if event_type == Quartz.kCGEventKeyDown:
                # Ignorar auto-repeat al mantener la tecla presionada
                if Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat):
                    return event
                kc = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                mods = self._flags_to_mask(int(Quartz.CGEventGetFlags(event)))
                if kc == self.trigger_vk and mods == self.trigger_mods:
                    self.on_trigger()
                elif kc == self.quit_vk and mods == self.quit_mods:
                    self.on_quit()
            return event

        ev_mask = Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
        tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionListenOnly,
            ev_mask,
            callback,
            None,
        )
        if tap is None:
            if self.debug_log:
                print("[Nuke macOS] CGEventTapCreate sin permiso; usando fallback pynput.", flush=True)
            self._start_pynput_fallback()
            return

        self._tap = tap
        source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
        self._runloop = Quartz.CFRunLoopGetCurrent()
        Quartz.CFRunLoopAddSource(self._runloop, source, Quartz.kCFRunLoopCommonModes)
        Quartz.CGEventTapEnable(tap, True)

        if self.debug_log:
            print("[Nuke macOS] CGEventTap global activo (0 % CPU).", flush=True)

        Quartz.CFRunLoopRun()

    def _start_pynput_fallback(self) -> None:
        try:
            from pynput import keyboard
        except Exception:
            return

        pressed_vks: Set[int] = set()
        ctrl_keys = {keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r}
        alt_keys = {keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r}
        shift_keys = {keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r}
        cmd_keys = {keyboard.Key.cmd, keyboard.Key.cmd_l, keyboard.Key.cmd_r}
        pressed_mods: Set[object] = set()

        def mod_mask() -> int:
            m = 0
            if pressed_mods & ctrl_keys:
                m |= _MAC_MOD_CTRL
            if pressed_mods & alt_keys:
                m |= _MAC_MOD_ALT
            if pressed_mods & shift_keys:
                m |= _MAC_MOD_SHIFT
            if pressed_mods & cmd_keys:
                m |= _MAC_MOD_CMD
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
            if key in ctrl_keys or key in alt_keys or key in shift_keys or key in cmd_keys:
                pressed_mods.add(key)
                return
            vk = key_to_vk(key)
            if vk is None or vk in pressed_vks:
                return
            pressed_vks.add(vk)
            m = mod_mask()
            if vk == self.trigger_vk and m == self.trigger_mods:
                self.on_trigger()
            elif vk == self.quit_vk and m == self.quit_mods:
                self.on_quit()

        def on_release(key) -> None:
            pressed_mods.discard(key)
            vk = key_to_vk(key)
            if vk is not None:
                pressed_vks.discard(vk)

        self._pynput_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._pynput_listener.daemon = True
        self._pynput_listener.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._runloop is not None and _HAS_PYOBJC:
            try:
                Quartz.CFRunLoopStop(self._runloop)
            except Exception:
                pass
        if self._pynput_listener is not None:
            try:
                self._pynput_listener.stop()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Gestor de subproceso worker SDL2/Metal pre-calentado (evita choque Cocoa)
# ---------------------------------------------------------------------------

class _OverlayWorkerClient:
    """Mantiene vivo un proceso hijo SDL2/Metal pre-calentado esperando por stdin."""

    def __init__(self, script_path: str, debug_log: bool = False) -> None:
        self._script_path = script_path
        self._debug_log = debug_log
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._busy = False
        self._last_done_ts = 0.0
        self._reader_thread: Optional[threading.Thread] = None

    def _build_cmd(self):
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--overlay-worker"]
        else:
            cmd = [sys.executable, self._script_path, "--overlay-worker"]
        if self._debug_log:
            cmd.append("--debug")
        return cmd

    def start(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._proc = subprocess.Popen(
                self._build_cmd(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None if self._debug_log else subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            self._busy = False
            self._reader_thread = threading.Thread(
                target=self._read_stdout,
                args=(self._proc,),
                name="NukeOverlayReader",
                daemon=True,
            )
            self._reader_thread.start()

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            msg = line.strip()
            if msg == "DONE":
                with self._lock:
                    self._busy = False
                    self._last_done_ts = time.perf_counter()
            elif self._debug_log and msg:
                print(f"[OverlayWorker] {msg}", flush=True)
        with self._lock:
            self._busy = False

    def trigger(self, cooldown_sec: float = 0.6, delay_sec: float = 0.0) -> None:
        with self._lock:
            if self._busy:
                return
            if time.perf_counter() - self._last_done_ts < cooldown_sec:
                return
            if self._proc is None or self._proc.poll() is not None:
                # Relanzar si el worker cayó
                need_restart = True
            else:
                need_restart = False
            self._busy = True

        if need_restart:
            self.start()
            time.sleep(0.6)

        if delay_sec > 0.0:
            time.sleep(delay_sec)

        with self._lock:
            if self._proc is None or self._proc.stdin is None or self._proc.poll() is not None:
                self._busy = False
                return
            try:
                self._proc.stdin.write("TRIGGER\n")
                self._proc.stdin.flush()
            except Exception:
                self._busy = False

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Aplicación principal de barra de menú macOS (`rumps` en Main Thread)
# ---------------------------------------------------------------------------

def run_macos_daemon(
    script_path: str,
    trigger_hotkey: str,
    quit_hotkey: str,
    cooldown_sec: float = 0.6,
    debug_log: bool = False,
) -> None:
    """
    Arranca el demonio nativo de barra de menú (`rumps`), escucha los atajos
    globales (`CGEventTap`) y coordina el worker SDL2/Metal pre-calentado.
    """
    import rumps
    from assets_proc import generate_mac_menubar_icon

    hide_dock_icon()

    # Comprobar permisos TCC al iniciar y solicitar Grabación de pantalla si falta
    has_screen = check_screen_recording_permission()
    has_ax = check_accessibility_permission(prompt=False)
    if not has_screen:
        request_screen_recording_permission()
    if not has_ax:
        check_accessibility_permission(prompt=True)

    icon_active_path = generate_mac_menubar_icon(paused=False)
    icon_paused_path = generate_mac_menubar_icon(paused=True)

    worker = _OverlayWorkerClient(script_path=script_path, debug_log=debug_log)
    worker.start()

    paused_state = {"paused": False}

    class NukeMenuBarApp(rumps.App):
        def __init__(self):
            super().__init__(
                name="Nuke",
                title=None,
                icon=icon_active_path,
                template=True,
                quit_button=None,
            )
            self.pause_item = rumps.MenuItem("Pausar", callback=self.on_toggle_pause)
            self.menu = [
                rumps.MenuItem("Probar detonación", callback=self.on_test_blast),
                self.pause_item,
                None,
                rumps.MenuItem("Comprobar permisos...", callback=self.on_check_permissions),
                None,
                rumps.MenuItem("Salir", callback=self.on_quit),
            ]

        def on_test_blast(self, _sender):
            # Pausa de 0.25 s para que el menú desplegable desaparezca antes de capturar
            threading.Thread(
                target=worker.trigger,
                kwargs={"cooldown_sec": cooldown_sec, "delay_sec": 0.25},
                daemon=True,
            ).start()

        def on_toggle_pause(self, sender):
            paused_state["paused"] = not paused_state["paused"]
            sender.state = 1 if paused_state["paused"] else 0
            self.icon = icon_paused_path if paused_state["paused"] else icon_active_path

        def on_check_permissions(self, _sender):
            scr = check_screen_recording_permission()
            ax = check_accessibility_permission(prompt=False)
            status = (
                f"Grabación de pantalla: {'OK' if scr else 'FALTA'}\n"
                f"Accesibilidad (atajo global): {'OK' if ax else 'FALTA'}\n\n"
                "Si alguno falta, actívalo en Ajustes del Sistema > Privacidad y Seguridad "
                "y reinicia Nuke."
            )
            rumps.alert(title="Permisos de Nuke en macOS", message=status)
            if not scr:
                open_privacy_pane("screen")
            elif not ax:
                open_privacy_pane("accessibility")

        def on_quit(self, _sender):
            hotkeys.stop()
            worker.stop()
            rumps.quit_application()

    app = NukeMenuBarApp()

    def _handle_hotkey_trigger() -> None:
        if paused_state["paused"]:
            return
        threading.Thread(
            target=worker.trigger,
            kwargs={"cooldown_sec": cooldown_sec, "delay_sec": 0.0},
            daemon=True,
        ).start()

    def _handle_hotkey_quit() -> None:
        hotkeys.stop()
        worker.stop()
        rumps.quit_application()

    hotkeys = MacHotkeyDaemon(
        trigger_combo=trigger_hotkey,
        quit_combo=quit_hotkey,
        on_trigger=_handle_hotkey_trigger,
        on_quit=_handle_hotkey_quit,
        debug_log=debug_log,
    )
    hotkeys.start()

    try:
        app.run()
    finally:
        hotkeys.stop()
        worker.stop()
