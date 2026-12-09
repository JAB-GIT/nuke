"""
engine.py - Motor gráfico en tiempo real (60 FPS) para "Nuke".

Características clave:
  - Conciencia DPI por monitor (Per-Monitor V2) y soporte nativo multimonitor
    con coordenadas negativas/asimétricas en Windows.
  - Captura ultrarrápida con `mss` + conversión BGRA sin copias innecesarias.
  - Aceleración por hardware GPU mediante `pygame._sdl2.video` (Direct3D11/OpenGL)
    para mantener 60 FPS bloqueados incluso en escritorios dobles 3840x1080+,
    con fallback automático a renderizado software `pygame.Surface`.
  - Ventana sin bordes siempre encima (`WS_EX_TOPMOST | WS_EX_TOOLWINDOW`) que
    cubre la barra de tareas y aplicaciones CAD como Revit, destruyéndose
    limpiamente al terminar para devolver el foco original al usuario.
  - Secuencia cinematográfica de 5 estados (0.0 s – 4.5 s):
      Estado 0: Captura y congelación (Capa 1 fondo intacto + Capa 2 malla ~320 triángulos)
      Estado 1: Detonación, audio subgrave, flash blanco-naranja y camera shake (0.0 – 0.3 s)
      Estado 2: Proyección física de fragmentos, chispas aditivas y humo en 2 capas (0.3 – 1.5 s)
      Estado 3: Cortina de humo denso al 100 % y limpieza invisible de fragmentos (1.5 – 3.0 s)
      Estado 4: Disipación suave desde los bordes hacia el centro revelando Capa 1 (3.0 – 4.5 s)
"""

from __future__ import annotations

import ctypes
import gc
import math
import os
import random
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

if os.name == "nt":
    from ctypes import wintypes
else:
    wintypes = None  # type: ignore[assignment]

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
os.environ.setdefault("SDL_RENDER_SCALE_QUALITY", "1")

import mss
import pygame

from assets_proc import (
    generate_explosion_variants,
    generate_preshake_variants,
    generate_shockwave_surface,
    generate_smoke_sprites,
    generate_spark_surfaces,
)

try:
    from pygame._sdl2 import video as sdl2_video
    _HAS_SDL2_GPU = True
except Exception:
    sdl2_video = None
    _HAS_SDL2_GPU = False


# ---------------------------------------------------------------------------
# Constantes Win32 para DPI, TOPMOST sobre barra de tareas, foco y ESC
# ---------------------------------------------------------------------------

_IS_WINDOWS = os.name == "nt"
_IS_MACOS = sys.platform == "darwin"

if _IS_MACOS:
    try:
        import platform_mac as _pmac
    except Exception:
        _pmac = None
else:
    _pmac = None

if _IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _GWL_EXSTYLE = -20
    _WS_EX_TOPMOST = 0x00000008
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_APPWINDOW = 0x00040000
    _HWND_TOPMOST = ctypes.c_void_p(-1)
    _SWP_SHOWWINDOW = 0x0040
    _SWP_FRAMECHANGED = 0x0020
    _VK_ESCAPE = 0x1B

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    # Configurar firmas 64-bit seguras
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _user32.FindWindowW.restype = wintypes.HWND
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL

    # SetWindowLongPtrW / GetWindowLongPtrW en 64-bit, fallback a 32-bit
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        _GetWindowLongPtr = _user32.GetWindowLongPtrW
        _SetWindowLongPtr = _user32.SetWindowLongPtrW
        _LONG_PTR = ctypes.c_longlong
    else:
        _GetWindowLongPtr = _user32.GetWindowLongW
        _SetWindowLongPtr = _user32.SetWindowLongW
        _LONG_PTR = ctypes.c_long

    _GetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int]
    _GetWindowLongPtr.restype = _LONG_PTR
    _SetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int, _LONG_PTR]
    _SetWindowLongPtr.restype = _LONG_PTR


_DPI_INITIALIZED = False


def enable_dpi_awareness() -> None:
    """Activa Per-Monitor DPI Awareness V2 para coordenadas exactas en Windows multimonitor."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or not _IS_WINDOWS:
        return
    _DPI_INITIALIZED = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        _user32.SetProcessDPIAware()
    except Exception:
        pass


def _get_foreground_context() -> Any:
    if _IS_WINDOWS:
        try:
            return int(_user32.GetForegroundWindow() or 0)
        except Exception:
            return 0
    if _IS_MACOS and _pmac is not None:
        return _pmac.get_frontmost_app()
    return None


def _restore_foreground_context(ctx: Any) -> None:
    if not ctx:
        return
    if _IS_WINDOWS:
        try:
            _user32.SetForegroundWindow(wintypes.HWND(int(ctx)))
        except Exception:
            pass
    elif _IS_MACOS and _pmac is not None:
        _pmac.restore_frontmost_app(ctx)


def _get_cursor_pos() -> Tuple[int, int]:
    if _IS_WINDOWS:
        pt = _POINT()
        if _user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
        return (0, 0)
    if _IS_MACOS and _pmac is not None:
        return _pmac.get_cursor_pos()
    return (0, 0)


def _is_escape_pressed() -> bool:
    if _IS_WINDOWS:
        return bool(_user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000)
    if _IS_MACOS and _pmac is not None:
        return _pmac.is_escape_pressed()
    return False


def _force_window_topmost(hwnd: int, left: int, top: int, width: int, height: int) -> None:
    """Fuerza TOPMOST, oculta de la barra de tareas/Alt-Tab y posiciona sobre todo el escritorio."""
    if not _IS_WINDOWS or not hwnd:
        return
    try:
        h = wintypes.HWND(hwnd)
        ex_style = _GetWindowLongPtr(h, _GWL_EXSTYLE)
        ex_style = (ex_style | _WS_EX_TOPMOST | _WS_EX_TOOLWINDOW) & ~_WS_EX_APPWINDOW
        _SetWindowLongPtr(h, _GWL_EXSTYLE, ex_style)
        _user32.SetWindowPos(
            h,
            _HWND_TOPMOST,
            int(left),
            int(top),
            int(width),
            int(height),
            _SWP_SHOWWINDOW | _SWP_FRAMECHANGED,
        )
        _user32.BringWindowToTop(h)
        _user32.SetForegroundWindow(h)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Estructuras de datos de geometría, fragmentos, chispas y humo
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DesktopLayout:
    """Geometría de captura y lista de monitores en coordenadas locales."""
    left: int
    top: int
    width: int
    height: int
    # Cada monitor en coordenadas locales: (x, y, w, h)
    local_monitors: Tuple[Tuple[int, int, int, int], ...]


@dataclass
class TriangleTemplate:
    """Plantilla precalculada de un polígono triangular de la malla."""
    rect: pygame.Rect          # Bounding box en coordenadas de la captura
    mask_surf: pygame.Surface  # Máscara RGBA blanca (255 dentro, 0 fuera)
    cx: float                  # Centroide X global en la captura
    cy: float                  # Centroide Y global en la captura
    origin_x: float            # Centroide X relativo al bounding box
    origin_y: float            # Centroide Y relativo al bounding box
    diag: float                # Diagonal del bounding box para culling


@dataclass
class Fragment:
    """Fragmento físico triangular en vuelo."""
    x: float
    y: float
    vx: float
    vy: float
    angle: float
    omega: float
    scale: float
    scale_rate: float
    w: int
    h: int
    origin_x: float
    origin_y: float
    diag: float
    crack_delay: float
    # Referencia a GPU Texture o pygame.Surface (según backend)
    tex: object
    base_surf: Optional[pygame.Surface] = None


@dataclass
class SmokePuff:
    """Nube de humo volumétrico con control de capas y patrón de disipación."""
    sprite_idx: int
    layer: int               # 0 = detrás de fragmentos, 1 = delante de fragmentos
    x: float
    y: float
    vx: float
    vy: float
    size: float
    target_size: float
    angle: float
    omega: float
    spawn_t: float
    peak_alpha: float
    fade_order: float        # 1.0 = se disipa primero en Estado 4, 0.0 = se disipa al final
    warm_factor: float       # Intensidad del resplandor interno inicial (0..1)
    base_shade: Tuple[int, int, int]
    is_blanket: bool = False  # True para nubes que garantizan cobertura 100 % en Estado 3


@dataclass
class Spark:
    """Chispa incandescente con estela de velocidad."""
    x: float
    y: float
    vx: float
    vy: float
    life: float
    max_life: float
    size: float
    streak: bool
    delay: float = 0.0


# ---------------------------------------------------------------------------
# Paletas de estilo, perfiles de detonación y motor de variación
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StylePalette:
    """Paleta cromática y atmosférica aplicada en GPU sin coste extra."""
    name: str
    weight: float
    flash_start: Tuple[int, int, int]
    flash_end: Tuple[int, int, int]
    preshake_glow: Tuple[int, int, int]
    shock_tint: Tuple[int, int, int]
    spark_tint: Tuple[int, int, int]
    spark_count_mult: float
    smoke_shade_min: int
    smoke_shade_max: int
    smoke_tint_mul: Tuple[float, float, float]
    smoke_warm_rgb: Tuple[int, int, int]
    smoke_warm_mult: float


STYLE_PALETTES: Dict[str, StylePalette] = {
    "incendiaria": StylePalette(
        name="incendiaria",
        weight=0.50,
        flash_start=(255, 248, 228),
        flash_end=(255, 135, 35),
        preshake_glow=(255, 175, 85),
        shock_tint=(255, 225, 175),
        spark_tint=(255, 235, 195),
        spark_count_mult=1.0,
        smoke_shade_min=32,
        smoke_shade_max=68,
        smoke_tint_mul=(1.02, 0.98, 0.96),
        smoke_warm_rgb=(235, 115, 35),
        smoke_warm_mult=1.0,
    ),
    "demolicion": StylePalette(
        name="demolicion",
        weight=0.25,
        flash_start=(255, 252, 244),
        flash_end=(225, 212, 192),
        preshake_glow=(225, 215, 195),
        shock_tint=(235, 230, 220),
        spark_tint=(255, 230, 185),
        spark_count_mult=0.45,
        smoke_shade_min=78,
        smoke_shade_max=124,
        smoke_tint_mul=(1.02, 1.01, 0.98),
        smoke_warm_rgb=(210, 188, 155),
        smoke_warm_mult=0.35,
    ),
    "electrica": StylePalette(
        name="electrica",
        weight=0.15,
        flash_start=(240, 252, 255),
        flash_end=(85, 195, 255),
        preshake_glow=(95, 190, 255),
        shock_tint=(125, 220, 255),
        spark_tint=(135, 235, 255),
        spark_count_mult=1.45,
        smoke_shade_min=36,
        smoke_shade_max=64,
        smoke_tint_mul=(0.86, 0.96, 1.14),
        smoke_warm_rgb=(90, 195, 255),
        smoke_warm_mult=0.90,
    ),
    "radiactiva": StylePalette(
        name="radiactiva",
        weight=0.10,
        flash_start=(250, 255, 232),
        flash_end=(175, 242, 78),
        preshake_glow=(175, 235, 90),
        shock_tint=(185, 255, 110),
        spark_tint=(205, 255, 120),
        spark_count_mult=0.85,
        smoke_shade_min=38,
        smoke_shade_max=70,
        smoke_tint_mul=(0.94, 1.04, 0.88),
        smoke_warm_rgb=(175, 238, 72),
        smoke_warm_mult=0.75,
    ),
}


# Presets de color/luminosidad de humo (RGB mín -> máx antes del tinte sutil del estilo)
# Con el sprite base luminoso (145..255), estos rangos cubren desde humo carbón hasta vapor de agua.
SMOKE_PRESETS: Dict[str, Tuple[Tuple[int, int, int], Tuple[int, int, int], float]] = {
    # nombre: (rgb_min, rgb_max, peso_aleatorio)
    "carbon": ((62, 62, 66), (104, 102, 100), 0.28),
    "gris":   ((126, 128, 134), (172, 174, 178), 0.28),
    "polvo":  ((180, 178, 174), (218, 215, 208), 0.24),
    "vapor":  ((226, 234, 245), (252, 254, 255), 0.20),
}

SmokeColorSpec = Union[str, Tuple[int, int, int]]


@dataclass(frozen=True)
class BlastProfile:
    """Conjunto completo de parámetros aleatorizados para una detonación única."""
    style: StylePalette
    smoke_tone_name: str               # "carbon" | "gris" | "polvo" | "vapor" | "custom"
    smoke_rgb_min: Tuple[int, int, int]
    smoke_rgb_max: Tuple[int, int, int]
    mesh_key: str                      # "fine" | "medium" | "coarse"
    pre_shake_sec: float
    preshake_sound_idx: int            # Índice en _preshake_variants (-1 si no aplica)
    suspense_pause_sec: float          # Micro-pausa tensa (0.0 o ~0.085 s) antes del boom
    blast_sound_idx: int               # Índice en _blast_sounds (-1 si no hay audio)
    flash_end: float                   # Duración del flash (0.10 – 0.22 s)
    total_duration: float              # Duración post-detonación (4.10 – 5.20 s)
    monitor_stagger_sec: float         # Retardo entre monitores (0.0 – 0.16 s)
    reverse_monitor_order: bool        # Qué monitor explota primero
    use_cursor_epicenter: bool         # Si el foco nace bajo el cursor del ratón
    epicenter_offset: Tuple[float, float]  # Desplazamiento relativo (-0.18..0.18)
    crack_spread: float                # Propagación de fractura (0.05 – 0.22 s)
    blast_speed: float                 # Velocidad radial base (390 – 630 px/s)
    gravity: float                     # Gravedad (1450 – 2300 px/s²)
    drag: float                        # Arrastre aerodinámico (0.28 – 0.60)
    spin_mult: float                   # Multiplicador de velocidad angular
    scale_mult: float                  # Multiplicador de proyección 3D hacia cámara
    dissipation_mode: str              # "edges_to_center" | "bottom_to_top" | "center_out"


class VariationEngine:
    """
    Motor de randomización con anti-repetición para que cada detonación se sienta
    orgánica y distinta a la anterior (sin viento lateral).
    """

    MESH_KEYS = ("fine", "medium", "coarse")
    DISSIPATION_MODES = ("edges_to_center", "bottom_to_top", "center_out")

    def __init__(
        self,
        allowed_styles: Sequence[str] = tuple(STYLE_PALETTES.keys()),
        smoke_color: SmokeColorSpec = "auto",
    ) -> None:
        valid = [STYLE_PALETTES[s] for s in allowed_styles if s in STYLE_PALETTES]
        self._styles: List[StylePalette] = valid or [STYLE_PALETTES["incendiaria"]]
        self._smoke_color = smoke_color
        self._rng = random.Random()
        self._last_style: Optional[str] = None
        self._last_smoke_tone: Optional[str] = None
        self._last_mesh: Optional[str] = None
        self._last_dissipation: Optional[str] = None
        self._last_sound_idx: Optional[int] = None
        self._last_preshake_idx: Optional[int] = None

    def _pick_smoke_tone(
        self,
        randomize: bool,
        style: StylePalette,
    ) -> Tuple[str, Tuple[int, int, int], Tuple[int, int, int]]:
        spec = self._smoke_color
        # 1. Tupla RGB fija especificada por el usuario (p. ej. (230, 238, 248))
        if isinstance(spec, (tuple, list)) and len(spec) == 3:
            r, g, b = (int(_clamp(float(c), 0, 255)) for c in spec)
            lo = (max(0, r - 18), max(0, g - 18), max(0, b - 18))
            hi = (min(255, r + 14), min(255, g + 14), min(255, b + 14))
            return "custom", lo, hi

        # 2. Preset fijo por nombre ("carbon", "gris", "polvo", "vapor")
        if isinstance(spec, str):
            key = spec.strip().lower()
            if key in SMOKE_PRESETS:
                lo, hi, _ = SMOKE_PRESETS[key]
                return key, lo, hi

        # 3. Modo "auto": si randomize=False usa "gris" balanceado; si True varía con anti-repetición
        if not randomize:
            lo, hi, _ = SMOKE_PRESETS["gris"]
            return "gris", lo, hi

        names = list(SMOKE_PRESETS.keys())
        if len(names) > 1 and self._last_smoke_tone in names:
            names = [n for n in names if n != self._last_smoke_tone]

        # Sesgo ligero para que "demolicion" tienda más a polvo/vapor pero siga variando
        weights = []
        for n in names:
            w = SMOKE_PRESETS[n][2]
            if style.name == "demolicion" and n in ("polvo", "vapor"):
                w *= 1.45
            weights.append(w)

        chosen = self._rng.choices(names, weights=weights, k=1)[0]
        self._last_smoke_tone = chosen
        lo, hi, _ = SMOKE_PRESETS[chosen]
        return chosen, lo, hi

    def _pick_style(self) -> StylePalette:
        candidates = self._styles
        if len(candidates) > 1 and self._last_style is not None:
            filtered = [s for s in candidates if s.name != self._last_style]
            if filtered:
                candidates = filtered
        weights = [s.weight for s in candidates]
        chosen = self._rng.choices(candidates, weights=weights, k=1)[0]
        self._last_style = chosen.name
        return chosen

    def _pick_non_repeating(self, options: Sequence, last_val):
        if len(options) <= 1:
            return options[0]
        filtered = [o for o in options if o != last_val]
        return self._rng.choice(filtered if filtered else options)

    def sample(
        self,
        randomize: bool,
        base_pre_shake: float,
        n_blast_sounds: int,
        preshake_durations: Sequence[float],
    ) -> BlastProfile:
        if not randomize:
            pre_idx = 0 if preshake_durations else -1
            if len(preshake_durations) >= 2:
                # Elegir el clip más cercano a base_pre_shake
                pre_idx = min(
                    range(len(preshake_durations)),
                    key=lambda i: abs(preshake_durations[i] - base_pre_shake),
                )
            st_name, st_lo, st_hi = self._pick_smoke_tone(False, self._styles[0])
            return BlastProfile(
                style=self._styles[0],
                smoke_tone_name=st_name,
                smoke_rgb_min=st_lo,
                smoke_rgb_max=st_hi,
                mesh_key="medium",
                pre_shake_sec=base_pre_shake if base_pre_shake > 0.02 else 0.0,
                preshake_sound_idx=pre_idx if base_pre_shake > 0.02 else -1,
                suspense_pause_sec=0.0,
                blast_sound_idx=0 if n_blast_sounds > 0 else -1,
                flash_end=NukeEngine.T_FLASH_END,
                total_duration=NukeEngine.T_TOTAL,
                monitor_stagger_sec=0.0,
                reverse_monitor_order=False,
                use_cursor_epicenter=False,
                epicenter_offset=(0.0, 0.0),
                crack_spread=0.11,
                blast_speed=480.0,
                gravity=1900.0,
                drag=0.42,
                spin_mult=1.0,
                scale_mult=1.0,
                dissipation_mode="edges_to_center",
            )

        rng = self._rng
        style = self._pick_style()
        smoke_tone_name, smoke_rgb_min, smoke_rgb_max = self._pick_smoke_tone(True, style)

        mesh_key = self._pick_non_repeating(self.MESH_KEYS, self._last_mesh)
        self._last_mesh = mesh_key

        dissipation_mode = self._pick_non_repeating(self.DISSIPATION_MODES, self._last_dissipation)
        self._last_dissipation = dissipation_mode

        if n_blast_sounds > 0:
            blast_sound_idx = self._pick_non_repeating(range(n_blast_sounds), self._last_sound_idx)
            self._last_sound_idx = blast_sound_idx
        else:
            blast_sound_idx = -1

        if base_pre_shake > 0.02:
            if preshake_durations:
                pre_idx = self._pick_non_repeating(range(len(preshake_durations)), self._last_preshake_idx)
                self._last_preshake_idx = pre_idx
                pre_shake_sec = float(preshake_durations[pre_idx])
            else:
                pre_idx = -1
                pre_shake_sec = round(rng.uniform(0.55, 1.35), 2)
            # ~18 % de probabilidad de micro-silencio tenso antes del boom
            suspense_pause = 0.085 if rng.random() < 0.18 else 0.0
        else:
            pre_idx = -1
            pre_shake_sec = 0.0
            suspense_pause = 0.0

        # Ajustar ligeramente la física para que el perfil "demolicion" se sienta más pesado
        if style.name == "demolicion":
            blast_speed = rng.uniform(385.0, 500.0)
            gravity = rng.uniform(1850.0, 2350.0)
        elif style.name == "electrica":
            blast_speed = rng.uniform(490.0, 640.0)
            gravity = rng.uniform(1450.0, 1950.0)
        else:
            blast_speed = rng.uniform(410.0, 610.0)
            gravity = rng.uniform(1500.0, 2250.0)

        return BlastProfile(
            style=style,
            smoke_tone_name=smoke_tone_name,
            smoke_rgb_min=smoke_rgb_min,
            smoke_rgb_max=smoke_rgb_max,
            mesh_key=mesh_key,
            pre_shake_sec=pre_shake_sec,
            preshake_sound_idx=pre_idx,
            suspense_pause_sec=suspense_pause,
            blast_sound_idx=blast_sound_idx,
            flash_end=rng.uniform(0.10, 0.22),
            total_duration=rng.uniform(4.15, 5.15),
            monitor_stagger_sec=rng.uniform(0.0, 0.16),
            reverse_monitor_order=(rng.random() < 0.5),
            use_cursor_epicenter=(rng.random() < 0.25),
            epicenter_offset=(rng.uniform(-0.18, 0.18), rng.uniform(-0.18, 0.18)),
            crack_spread=rng.uniform(0.05, 0.22),
            blast_speed=blast_speed,
            gravity=gravity,
            drag=rng.uniform(0.28, 0.58),
            spin_mult=rng.uniform(0.68, 1.52),
            scale_mult=rng.uniform(0.75, 1.45),
            dissipation_mode=dissipation_mode,
        )


# ---------------------------------------------------------------------------
# Utilidades matemáticas de interpolación
# ---------------------------------------------------------------------------

def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 <= edge0:
        return 1.0 if x >= edge1 else 0.0
    t = _clamp((x - edge0) / (edge1 - edge0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _create_mss():
    """Instancia mss.MSS (v10+) con compatibilidad hacia atrás con mss.mss."""
    cls = getattr(mss, "MSS", None)
    return cls() if cls is not None else mss.mss()


def get_desktop_layout(multimonitor: bool = True) -> DesktopLayout:
    """Consulta la geometría real del escritorio (multimonitor o monitor principal)."""
    with _create_mss() as sct:
        monitors = sct.monitors
        if multimonitor and len(monitors) > 1:
            target = monitors[0]
            sub_mons = monitors[1:]
        else:
            target = monitors[1] if len(monitors) > 1 else monitors[0]
            sub_mons = [target]

        left = int(target["left"])
        top = int(target["top"])
        width = int(target["width"])
        height = int(target["height"])

        local_mons = tuple(
            (
                int(m["left"]) - left,
                int(m["top"]) - top,
                int(m["width"]),
                int(m["height"]),
            )
            for m in sub_mons
        )

    return DesktopLayout(
        left=left,
        top=top,
        width=width,
        height=height,
        local_monitors=local_mons,
    )


# ---------------------------------------------------------------------------
# Pre-generación de malla triangular irregular (~300–352 polígonos)
# ---------------------------------------------------------------------------

def build_irregular_mesh(
    width: int,
    height: int,
    density: str = "medium",
    seed: Optional[int] = None,
) -> List[TriangleTemplate]:
    """
    Genera una malla irregular de polígonos triangulares que cubren el 100 %
    de (width x height) sin huecos, con 3 niveles de densidad:
      - "coarse": bloques grandes y pesados (~154–192 triángulos)
      - "medium": estándar equilibrada (~320–352 triángulos)
      - "fine":   vidrio templado fino (~480–520 triángulos)
    """
    rng = random.Random(seed)
    aspect = width / max(height, 1)

    if density == "coarse":
        if aspect >= 2.6:
            cols, rows = 16, 6   # 192 triángulos
        elif aspect <= 1.1:
            cols, rows = 9, 10   # 180 triángulos
        else:
            cols, rows = 11, 7   # 154 triángulos
    elif density == "fine":
        if aspect >= 2.6:
            cols, rows = 26, 10  # 520 triángulos
        elif aspect <= 1.1:
            cols, rows = 15, 16  # 480 triángulos
        else:
            cols, rows = 20, 12  # 480 triángulos
    else:
        if aspect >= 2.6:
            cols, rows = 22, 8   # 352 triángulos
        elif aspect <= 1.1:
            cols, rows = 12, 14  # 336 triángulos
        else:
            cols, rows = 16, 10  # 320 triángulos

    cell_w = width / cols
    cell_h = height / rows
    jitter_x = cell_w * 0.37
    jitter_y = cell_h * 0.37

    # Construir grilla de vértices (rows+1) x (cols+1)
    verts: List[List[Tuple[float, float]]] = []
    for r in range(rows + 1):
        row_pts: List[Tuple[float, float]] = []
        for c in range(cols + 1):
            bx = c * cell_w
            by = r * cell_h
            if 0 < c < cols:
                bx += rng.uniform(-jitter_x, jitter_x)
            if 0 < r < rows:
                by += rng.uniform(-jitter_y, jitter_y)
            bx = _clamp(bx, 0.0, float(width))
            by = _clamp(by, 0.0, float(height))
            row_pts.append((bx, by))
        verts.append(row_pts)

    templates: List[TriangleTemplate] = []
    for r in range(rows):
        for c in range(cols):
            p00 = verts[r][c]
            p10 = verts[r][c + 1]
            p01 = verts[r + 1][c]
            p11 = verts[r + 1][c + 1]

            if rng.random() < 0.5:
                tris = ((p00, p10, p11), (p00, p11, p01))
            else:
                tris = ((p00, p10, p01), (p10, p11, p01))

            for tri in tris:
                xs = (tri[0][0], tri[1][0], tri[2][0])
                ys = (tri[0][1], tri[1][1], tri[2][1])

                x0 = max(0, int(math.floor(min(xs))))
                y0 = max(0, int(math.floor(min(ys))))
                x1 = min(width, int(math.ceil(max(xs))))
                y1 = min(height, int(math.ceil(max(ys))))
                bw = max(2, x1 - x0)
                bh = max(2, y1 - y0)

                cx = (xs[0] + xs[1] + xs[2]) / 3.0
                cy = (ys[0] + ys[1] + ys[2]) / 3.0

                local_pts = [(p[0] - x0, p[1] - y0) for p in tri]
                mask = pygame.Surface((bw, bh), pygame.SRCALPHA)
                mask.fill((0, 0, 0, 0))
                pygame.draw.polygon(mask, (255, 255, 255, 255), local_pts)

                templates.append(
                    TriangleTemplate(
                        rect=pygame.Rect(x0, y0, bw, bh),
                        mask_surf=mask,
                        cx=cx,
                        cy=cy,
                        origin_x=cx - x0,
                        origin_y=cy - y0,
                        diag=math.hypot(bw, bh),
                    )
                )

    return templates


# ---------------------------------------------------------------------------
# Motor principal NukeEngine
# ---------------------------------------------------------------------------

class NukeEngine:
    """
    Motor de detonación en tiempo real a 60 FPS.
    Pre-genera todos los assets y la malla al arrancar para garantizar
    latencia mínima (<30 ms al flash y sonido) y 0 % CPU en reposo.
    """

    # Duraciones exactas de la secuencia (segundos)
    T_FLASH_END = 0.15
    T_STATE1_END = 0.30
    T_STATE2_END = 1.50
    T_STATE3_END = 3.00
    T_FRAGMENT_PURGE = 2.25
    T_TOTAL = 4.50
    TARGET_FPS = 60

    def __init__(
        self,
        multimonitor: bool = True,
        blast_mode: str = "per_monitor",
        custom_sound_file: Optional[str] = "explosion.wav",
        pre_shake_sec: float = 1.0,
        randomize_blast: bool = True,
        allowed_styles: Sequence[str] = tuple(STYLE_PALETTES.keys()),
        smoke_color: SmokeColorSpec = "auto",
        debug_log: bool = False,
    ) -> None:
        self.multimonitor = multimonitor
        self.blast_mode = blast_mode  # "per_monitor" | "virtual_center" | "active_monitor"
        self.custom_sound_file = custom_sound_file
        self.pre_shake_sec = max(0.0, float(pre_shake_sec))
        self.randomize_blast = bool(randomize_blast)
        self.smoke_color = smoke_color
        self.debug_log = debug_log

        self._variation = VariationEngine(
            allowed_styles=allowed_styles,
            smoke_color=smoke_color,
        )
        self._prepared = False
        self._smoke_surfs: List[pygame.Surface] = []
        self._spark_dot_surf: Optional[pygame.Surface] = None
        self._spark_streak_surf: Optional[pygame.Surface] = None
        self._shockwave_surf: Optional[pygame.Surface] = None
        self._blast_sounds: List[pygame.mixer.Sound] = []
        self._preshake_variants: List[Tuple[float, Optional[pygame.mixer.Sound]]] = []

        self._cached_size: Tuple[int, int] = (0, 0)
        self._mesh_pool: Dict[str, List[TriangleTemplate]] = {}
        # Cache de mallas por tamaño de monitor individual (usado en macOS multimonitor)
        self._per_mon_mesh_pools: Dict[Tuple[int, int], Dict[str, List[TriangleTemplate]]] = {}

        # Ventana y texturas GPU pre-calentadas (hidden=True) para latencia <30 ms
        self._standby_window = None
        self._standby_renderer = None
        self._standby_hwnd: int = 0
        self._standby_layout: Optional[DesktopLayout] = None
        self._standby_smoke_texs: List[object] = []
        self._standby_spark_dot_tex = None
        self._standby_spark_streak_tex = None
        self._standby_shock_tex = None
        # En macOS: una ventana GPU Metal oculta por cada monitor físico
        self._mac_standby_slots: List[Dict[str, Any]] = []

        self.last_latency_ms: float = 0.0
        self.last_avg_fps: float = 0.0
        self.last_profile: Optional[BlastProfile] = None

    def _log(self, msg: str) -> None:
        if self.debug_log:
            print(f"[NukeEngine] {msg}", flush=True)

    def prepare(self) -> None:
        """Inicializa subsistemas y sintetiza en memoria todos los recursos procedurales."""
        if self._prepared:
            return

        t0 = time.perf_counter()
        enable_dpi_awareness()

        # Pre-configurar mixer con búfer pequeño (256 muestras ≈ 5.8 ms de latencia)
        try:
            pygame.mixer.pre_init(frequency=44100, size=-16, channels=2, buffer=256)
        except pygame.error:
            pass

        pygame.init()
        if not pygame.mixer.get_init():
            try:
                pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=256)
            except pygame.error as exc:
                self._log(f"Aviso: audio no disponible ({exc})")

        # Sintetizar texturas procedurales y pool de variantes sonoras en memoria
        self._smoke_surfs = generate_smoke_sprites(count=5, size=320, seed=42)
        self._spark_dot_surf, self._spark_streak_surf = generate_spark_surfaces()
        self._shockwave_surf = generate_shockwave_surface(size=256)
        self._blast_sounds = generate_explosion_variants(self.custom_sound_file)
        self._preshake_variants = (
            generate_preshake_variants(base_duration=self.pre_shake_sec)
            if self.pre_shake_sec > 0.02
            else []
        )

        # Pre-calcular pool de mallas (fina/media/gruesa) y pre-calentar GPU para <30 ms
        try:
            layout = get_desktop_layout(self.multimonitor)
            if _IS_MACOS:
                for _mx, _my, mw, mh in layout.local_monitors:
                    self._ensure_per_mon_mesh_pool(mw, mh)
            else:
                self._ensure_mesh_pool(layout.width, layout.height)
            self.prewarm_gpu_overlay(layout)
        except Exception as exc:
            self._log(f"Aviso precalculando malla/GPU: {exc}")

        self._prepared = True
        self._log(f"Assets, mallas y GPU listos en {(time.perf_counter() - t0) * 1000:.1f} ms")

    def prewarm_gpu_overlay(self, layout: Optional[DesktopLayout] = None) -> None:
        """
        Pre-crea ventanas SDL2 GPU completamente ocultas (hidden=True, sin robar foco)
        con las texturas de humo/chispas ya cargadas en VRAM para lograr <30 ms al disparo.
        En macOS crea 1 ventana Metal oculta por monitor (soporte nativo Spaces multimonitor).
        """
        if not _HAS_SDL2_GPU or os.environ.get("SDL_VIDEODRIVER") == "dummy":
            return

        if _IS_MACOS:
            if self._mac_standby_slots:
                return
            try:
                if layout is None:
                    layout = get_desktop_layout(self.multimonitor)
                slots: List[Dict[str, Any]] = []
                for idx, (mx, my, mw, mh) in enumerate(layout.local_monitors):
                    abs_x = layout.left + mx
                    abs_y = layout.top + my
                    title = f"NukeOverlay_{os.getpid()}_{idx}"
                    win = sdl2_video.Window(
                        title=title,
                        size=(mw, mh),
                        position=(abs_x, abs_y),
                        borderless=True,
                        hidden=True,
                    )
                    ren = sdl2_video.Renderer(win, accelerated=1, vsync=False)
                    ren.draw_blend_mode = 1
                    smoke_texs = []
                    for surf in self._smoke_surfs:
                        st = sdl2_video.Texture.from_surface(ren, surf)
                        st.blend_mode = 1
                        smoke_texs.append(st)
                    sd_tex = sdl2_video.Texture.from_surface(ren, self._spark_dot_surf)
                    sd_tex.blend_mode = 2
                    ss_tex = sdl2_video.Texture.from_surface(ren, self._spark_streak_surf)
                    ss_tex.blend_mode = 2
                    sh_tex = sdl2_video.Texture.from_surface(ren, self._shockwave_surf)
                    sh_tex.blend_mode = 2
                    slots.append({
                        "title": title,
                        "window": win,
                        "renderer": ren,
                        "rect": (abs_x, abs_y, mw, mh),
                        "smoke_texs": smoke_texs,
                        "spark_dot_tex": sd_tex,
                        "spark_streak_tex": ss_tex,
                        "shock_tex": sh_tex,
                    })
                self._mac_standby_slots = slots
                if _pmac is not None:
                    pygame.event.pump()
                    _pmac.flush_cocoa_events(ticks=2)
            except Exception as exc:
                self._log(f"No se pudo pre-calentar Metal en macOS: {exc}")
                self._dispose_standby_gpu()
            return

        if self._standby_window is not None:
            return
        try:
            if layout is None:
                layout = get_desktop_layout(self.multimonitor)
            win_title = f"NukeOverlay_{os.getpid()}"
            win = sdl2_video.Window(
                title=win_title,
                size=(layout.width, layout.height),
                position=(layout.left, layout.top),
                borderless=True,
                hidden=True,
            )
            ren = sdl2_video.Renderer(win, accelerated=1, vsync=False)
            ren.draw_blend_mode = 1  # SDL_BLENDMODE_BLEND

            hwnd = int(_user32.FindWindowW(None, win_title) or 0) if _IS_WINDOWS else 0
            if _IS_WINDOWS and hwnd:
                try:
                    h = wintypes.HWND(hwnd)
                    ex_style = _GetWindowLongPtr(h, _GWL_EXSTYLE)
                    ex_style = (ex_style | _WS_EX_TOPMOST | _WS_EX_TOOLWINDOW) & ~_WS_EX_APPWINDOW
                    _SetWindowLongPtr(h, _GWL_EXSTYLE, ex_style)
                except Exception:
                    pass

            smoke_texs = []
            for surf in self._smoke_surfs:
                st = sdl2_video.Texture.from_surface(ren, surf)
                st.blend_mode = 1
                smoke_texs.append(st)

            spark_dot_tex = sdl2_video.Texture.from_surface(ren, self._spark_dot_surf)
            spark_dot_tex.blend_mode = 2
            spark_streak_tex = sdl2_video.Texture.from_surface(ren, self._spark_streak_surf)
            spark_streak_tex.blend_mode = 2
            shock_tex = sdl2_video.Texture.from_surface(ren, self._shockwave_surf)
            shock_tex.blend_mode = 2

            self._standby_window = win
            self._standby_renderer = ren
            self._standby_hwnd = hwnd
            self._standby_layout = layout
            self._standby_smoke_texs = smoke_texs
            self._standby_spark_dot_tex = spark_dot_tex
            self._standby_spark_streak_tex = spark_streak_tex
            self._standby_shock_tex = shock_tex
        except Exception as exc:
            self._log(f"No se pudo pre-calentar GPU: {exc}")
            self._dispose_standby_gpu()

    def _dispose_standby_gpu(self) -> None:
        self._standby_smoke_texs.clear()
        self._standby_spark_dot_tex = None
        self._standby_spark_streak_tex = None
        self._standby_shock_tex = None
        self._standby_renderer = None
        if self._standby_window is not None:
            try:
                self._standby_window.destroy()
            except Exception:
                pass
            self._standby_window = None
        self._standby_hwnd = 0
        self._standby_layout = None

        for slot in self._mac_standby_slots:
            slot["smoke_texs"] = []
            slot["spark_dot_tex"] = None
            slot["spark_streak_tex"] = None
            slot["shock_tex"] = None
            slot["renderer"] = None
            win = slot.get("window")
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
        self._mac_standby_slots.clear()

    def _ensure_per_mon_mesh_pool(self, width: int, height: int) -> Dict[str, List[TriangleTemplate]]:
        keys = VariationEngine.MESH_KEYS if self.randomize_blast else ("medium",)
        pool = self._per_mon_mesh_pools.get((width, height))
        if pool is None or any(k not in pool for k in keys):
            pool = {
                k: build_irregular_mesh(width, height, density=k, seed=100 + idx * 37)
                for idx, k in enumerate(keys)
            }
            self._per_mon_mesh_pools[(width, height)] = pool
        return pool

    def _ensure_mesh_pool(self, width: int, height: int) -> None:
        keys = VariationEngine.MESH_KEYS if self.randomize_blast else ("medium",)
        if self._cached_size != (width, height) or any(k not in self._mesh_pool for k in keys):
            self._mesh_pool = {
                k: build_irregular_mesh(width, height, density=k, seed=100 + idx * 37)
                for idx, k in enumerate(keys)
            }
            self._cached_size = (width, height)

    def _resolve_blast_centers(
        self,
        layout: DesktopLayout,
        profile: BlastProfile,
    ) -> List[Tuple[float, float, float, float]]:
        """
        Devuelve lista de centros de explosión `(cx, cy, radius_ref, delay_sec)`
        en coordenadas locales de la captura, aplicando desplazamiento orgánico,
        epicentro opcional bajo el cursor y desfase multimonitor.
        """
        ox, oy = profile.epicenter_offset
        cur_x, cur_y = _get_cursor_pos()
        cur_lx = cur_x - layout.left
        cur_ly = cur_y - layout.top

        def _pick_point_in_rect(mx: int, my: int, mw: int, mh: int) -> Tuple[float, float]:
            if profile.use_cursor_epicenter and (mx <= cur_lx < mx + mw and my <= cur_ly < my + mh):
                # Evitar bordes extremos para que la onda siempre se vea imponente
                cx = _clamp(float(cur_lx), mx + mw * 0.14, mx + mw * 0.86)
                cy = _clamp(float(cur_ly), my + mh * 0.14, my + mh * 0.86)
                return cx, cy
            return mx + mw * (0.5 + ox), my + mh * (0.5 + oy)

        if self.blast_mode == "virtual_center" or len(layout.local_monitors) <= 1:
            cx, cy = _pick_point_in_rect(0, 0, layout.width, layout.height)
            ref = math.hypot(layout.width * 0.5, layout.height * 0.5)
            return [(cx, cy, ref, 0.0)]

        if self.blast_mode == "active_monitor":
            for mx, my, mw, mh in layout.local_monitors:
                if mx <= cur_lx < mx + mw and my <= cur_ly < my + mh:
                    cx, cy = _pick_point_in_rect(mx, my, mw, mh)
                    return [(cx, cy, math.hypot(mw * 0.5, mh * 0.5), 0.0)]
            mx, my, mw, mh = layout.local_monitors[0]
            cx, cy = _pick_point_in_rect(mx, my, mw, mh)
            return [(cx, cy, math.hypot(mw * 0.5, mh * 0.5), 0.0)]

        # "per_monitor": ambos monitores explotan con micro-desfase aleatorio alternado
        mons = list(layout.local_monitors)
        order = list(range(len(mons)))
        if profile.reverse_monitor_order:
            order.reverse()
        delays = {mon_idx: rank * profile.monitor_stagger_sec for rank, mon_idx in enumerate(order)}

        centers: List[Tuple[float, float, float, float]] = []
        for idx, (mx, my, mw, mh) in enumerate(mons):
            cx, cy = _pick_point_in_rect(mx, my, mw, mh)
            ref = math.hypot(mw * 0.5, mh * 0.5)
            centers.append((cx, cy, ref, delays[idx]))
        return centers

    def _nearest_center(
        self,
        x: float,
        y: float,
        centers: Sequence[Tuple[float, float, float, float]],
    ) -> Tuple[float, float, float, float, float]:
        """Devuelve (dx, dy, dist, ref_radius, delay_sec) respecto al centro más cercano."""
        best = None
        best_d2 = float("inf")
        for cx, cy, ref, delay in centers:
            dx = x - cx
            dy = y - cy
            d2 = dx * dx + dy * dy
            if d2 < best_d2:
                best_d2 = d2
                best = (dx, dy, math.sqrt(d2), ref, delay)
        return best  # type: ignore[return-value]

    def _compute_fade_order(
        self,
        px: float,
        py: float,
        mx: int,
        my: int,
        mw: int,
        mh: int,
        mode: str,
    ) -> float:
        """Devuelve 1.0 para nubes que se disipan primero en Estado 4 y 0.0 para las últimas."""
        mcx = mx + mw * 0.5
        mcy = my + mh * 0.5
        mref = max(math.hypot(mw * 0.5, mh * 0.5), 1.0)
        r_norm = _clamp(math.hypot(px - mcx, py - mcy) / mref, 0.0, 1.0)
        if mode == "bottom_to_top":
            # Abajo (y_norm=1) se despeja primero; arriba (0) se despeja al final
            return _clamp((py - my) / max(float(mh), 1.0), 0.0, 1.0)
        if mode == "center_out":
            # El centro (r_norm=0 -> fade_order=1) se abre primero hacia los bordes
            return 1.0 - r_norm
        # "edges_to_center" (clásica)
        return r_norm

    def _sample_smoke_shade(
        self,
        rng: random.Random,
        profile: BlastProfile,
        darken: float = 1.0,
    ) -> Tuple[int, int, int]:
        u = rng.random()
        r0, g0, b0 = profile.smoke_rgb_min
        r1, g1, b1 = profile.smoke_rgb_max
        r = (r0 + (r1 - r0) * u) * darken
        g = (g0 + (g1 - g0) * u) * darken
        b = (b0 + (b1 - b0) * u) * darken

        # Si el usuario eligió un RGB custom o "vapor", preservar su limpieza cromática;
        # en otros tonos aplicar un tinte sutil (50 %) de la paleta del estilo.
        if profile.smoke_tone_name not in ("custom", "vapor"):
            mr, mg, mb = profile.style.smoke_tint_mul
            r *= 0.5 + 0.5 * mr
            g *= 0.5 + 0.5 * mg
            b *= 0.5 + 0.5 * mb

        return (
            int(_clamp(r, 20, 255)),
            int(_clamp(g, 20, 255)),
            int(_clamp(b, 20, 255)),
        )

    def _build_particles(
        self,
        layout: DesktopLayout,
        centers: Sequence[Tuple[float, float, float, float]],
        profile: BlastProfile,
    ) -> Tuple[List[SmokePuff], List[Spark]]:
        """
        Construye el sistema de humo de dos capas (detrás y delante de fragmentos),
        la manta densa de Estado 3 (cobertura 100 % orgánica) y las chispas
        respetando la paleta cromática, el desfase multimonitor y el patrón de disipación.
        """
        rng = random.Random()
        puffs: List[SmokePuff] = []
        sparks: List[Spark] = []
        n_sprites = len(self._smoke_surfs)
        style = profile.style
        diss_mode = profile.dissipation_mode

        def _monitor_for_point(x: float, y: float) -> Tuple[int, int, int, int]:
            for m in layout.local_monitors:
                if m[0] <= x < m[0] + m[2] and m[1] <= y < m[1] + m[3]:
                    return m
            return layout.local_monitors[0]

        # 1. Nubes eruptivas centrales en cada foco de explosión (Capas trasera y delantera)
        for cx, cy, ref_r, c_delay in centers:
            mon_rect = _monitor_for_point(cx, cy)

            # Capa 0 (detrás de fragmentos): surge temprano para tapar la grieta del fondo
            for i in range(18):
                ang = rng.uniform(0.0, math.tau)
                r_frac = rng.uniform(0.0, 0.58)
                px = cx + math.cos(ang) * ref_r * r_frac * 0.72
                py = cy + math.sin(ang) * ref_r * r_frac * 0.58
                speed = rng.uniform(35.0, 155.0)
                base_sz = ref_r * rng.uniform(0.32, 0.55)
                target_sz = ref_r * rng.uniform(0.85, 1.38)
                fade_order = self._compute_fade_order(px, py, *mon_rect, diss_mode)
                warm = (rng.uniform(0.55, 1.0) if r_frac < 0.35 else rng.uniform(0.15, 0.45)) * style.smoke_warm_mult
                puffs.append(
                    SmokePuff(
                        sprite_idx=i % n_sprites,
                        layer=0,
                        x=px,
                        y=py,
                        vx=math.cos(ang) * speed,
                        vy=math.sin(ang) * speed - rng.uniform(12.0, 42.0),
                        size=base_sz,
                        target_size=target_sz,
                        angle=rng.uniform(0.0, 360.0),
                        omega=rng.uniform(-22.0, 22.0),
                        spawn_t=c_delay + rng.uniform(0.06, 0.72),
                        peak_alpha=rng.uniform(235.0, 255.0),
                        fade_order=fade_order,
                        warm_factor=warm,
                        base_shade=self._sample_smoke_shade(rng, profile, darken=1.0),
                    )
                )

            # Capa 1 (delante de fragmentos): envuelve los restos dando profundidad 3D
            for i in range(16):
                ang = rng.uniform(0.0, math.tau)
                r_frac = rng.uniform(0.08, 0.88)
                px = cx + math.cos(ang) * ref_r * r_frac * 0.80
                py = cy + math.sin(ang) * ref_r * r_frac * 0.65
                speed = rng.uniform(28.0, 130.0)
                base_sz = ref_r * rng.uniform(0.26, 0.48)
                target_sz = ref_r * rng.uniform(0.95, 1.50)
                fade_order = self._compute_fade_order(px, py, *mon_rect, diss_mode)
                warm = (rng.uniform(0.2, 0.65) if r_frac < 0.4 else 0.0) * style.smoke_warm_mult
                puffs.append(
                    SmokePuff(
                        sprite_idx=(i + 2) % n_sprites,
                        layer=1,
                        x=px,
                        y=py,
                        vx=math.cos(ang) * speed,
                        vy=math.sin(ang) * speed - rng.uniform(10.0, 38.0),
                        size=base_sz,
                        target_size=target_sz,
                        angle=rng.uniform(0.0, 360.0),
                        omega=rng.uniform(-18.0, 18.0),
                        spawn_t=c_delay + rng.uniform(0.42, 1.25),
                        peak_alpha=rng.uniform(230.0, 255.0),
                        fade_order=fade_order,
                        warm_factor=warm,
                        base_shade=self._sample_smoke_shade(rng, profile, darken=0.94),
                    )
                )

            # Chispas incandescentes (cantidad adaptada al estilo visual)
            n_sparks = max(20, int(round(72 * style.spark_count_mult)))
            for _ in range(n_sparks):
                ang = rng.uniform(0.0, math.tau)
                spd = rng.uniform(420.0, 2100.0)
                sparks.append(
                    Spark(
                        x=cx + rng.uniform(-35.0, 35.0),
                        y=cy + rng.uniform(-35.0, 35.0),
                        vx=math.cos(ang) * spd,
                        vy=math.sin(ang) * spd - rng.uniform(60.0, 260.0),
                        life=0.0,
                        max_life=rng.uniform(0.45, 1.38),
                        size=rng.uniform(0.65, 1.55),
                        streak=(spd > 820.0),
                        delay=c_delay,
                    )
                )

        # 2. Manta de humo denso por monitor para garantizar cobertura 100 % en Estado 3
        for m_idx, (mx, my, mw, mh) in enumerate(layout.local_monitors):
            mcx = mx + mw * 0.5
            mcy = my + mh * 0.5
            mref = math.hypot(mw * 0.5, mh * 0.5)
            m_delay = centers[m_idx][3] if m_idx < len(centers) else 0.0
            b_cols, b_rows = 5, 3
            step_x = mw / (b_cols - 1)
            step_y = mh / (b_rows - 1)
            puff_diam = max(step_x, step_y) * 2.65

            for br in range(b_rows):
                for bc in range(b_cols):
                    jx = 0.06 if bc in (0, b_cols - 1) else 0.14
                    jy = 0.06 if br in (0, b_rows - 1) else 0.14
                    px = mx + bc * step_x + rng.uniform(-step_x * jx, step_x * jx)
                    py = my + br * step_y + rng.uniform(-step_y * jy, step_y * jy)
                    r_norm = _clamp(math.hypot(px - mcx, py - mcy) / max(mref, 1.0), 0.0, 1.0)
                    fade_order = self._compute_fade_order(px, py, mx, my, mw, mh, diss_mode)
                    spawn_t = m_delay + 0.72 + r_norm * 0.55 + rng.uniform(-0.07, 0.07)
                    ang_out = math.atan2(py - mcy, px - mcx)
                    puffs.append(
                        SmokePuff(
                            sprite_idx=(br * b_cols + bc) % n_sprites,
                            layer=1,
                            x=px,
                            y=py,
                            vx=math.cos(ang_out) * rng.uniform(8.0, 24.0),
                            vy=math.sin(ang_out) * rng.uniform(6.0, 18.0) - rng.uniform(6.0, 18.0),
                            size=puff_diam * 0.42,
                            target_size=puff_diam * rng.uniform(0.98, 1.18),
                            angle=rng.uniform(0.0, 360.0),
                            omega=rng.uniform(-14.0, 14.0),
                            spawn_t=spawn_t,
                            peak_alpha=255.0,
                            fade_order=fade_order,
                            warm_factor=0.0,
                            base_shade=self._sample_smoke_shade(rng, profile, darken=0.90),
                            is_blanket=True,
                        )
                    )

        return puffs, sparks

    def _build_fragments(
        self,
        bg_surf: pygame.Surface,
        centers: Sequence[Tuple[float, float, float, float]],
        profile: BlastProfile,
        renderer: Optional[object] = None,
        templates_override: Optional[List[TriangleTemplate]] = None,
    ) -> List[Fragment]:
        """
        Recorta la captura original usando la malla elegida del pool ("fine"/"medium"/"coarse")
        y asigna vectores de velocidad radial, rotación, escala 3D y retardo de fractura.
        """
        rng = random.Random()
        fragments: List[Fragment] = []
        templates = (
            templates_override
            if templates_override is not None
            else (self._mesh_pool.get(profile.mesh_key) or next(iter(self._mesh_pool.values())))
        )

        for tmpl in templates:
            # Recorte ultrarrápido en C (SDL2 BLEND_RGBA_MULT)
            frag_surf = tmpl.mask_surf.copy()
            frag_surf.blit(bg_surf, (0, 0), area=tmpl.rect, special_flags=pygame.BLEND_RGBA_MULT)

            dx, dy, dist, ref_r, c_delay = self._nearest_center(tmpl.cx, tmpl.cy, centers)
            if dist < 1e-3:
                ang = rng.uniform(0.0, math.tau)
                nx, ny = math.cos(ang), math.sin(ang)
            else:
                nx, ny = dx / dist, dy / dist

            # Velocidad radial inversamente proporcional a la distancia al centro
            d_norm = dist / max(ref_r, 1.0)
            inv_factor = 1.0 / ((d_norm + 0.24) ** 0.88)
            speed = (profile.blast_speed * inv_factor) * rng.uniform(0.82, 1.24)

            vx = nx * speed + rng.uniform(-75.0, 75.0)
            vy = ny * speed - (220.0 * _clamp(1.15 - d_norm, 0.2, 1.15)) + rng.uniform(-60.0, 60.0)

            spin_mag = rng.uniform(85.0, 290.0) * profile.spin_mult * _clamp(1.55 - d_norm * 0.8, 0.45, 1.65)
            omega = spin_mag * (1.0 if rng.random() < 0.5 else -1.0)

            scale_rate = (
                rng.uniform(0.18, 0.58) if d_norm < 0.42 else rng.uniform(-0.18, 0.22)
            ) * profile.scale_mult

            crack_delay = c_delay + _clamp(d_norm * profile.crack_spread, 0.0, profile.crack_spread + 0.03)

            if renderer is not None and _HAS_SDL2_GPU:
                tex = sdl2_video.Texture.from_surface(renderer, frag_surf)
                tex.blend_mode = 1  # SDL_BLENDMODE_BLEND
                base_surf = None
            else:
                tex = None
                base_surf = frag_surf.convert_alpha()

            fragments.append(
                Fragment(
                    x=tmpl.cx,
                    y=tmpl.cy,
                    vx=vx,
                    vy=vy,
                    angle=0.0,
                    omega=omega,
                    scale=1.0,
                    scale_rate=scale_rate,
                    w=tmpl.rect.width,
                    h=tmpl.rect.height,
                    origin_x=tmpl.origin_x,
                    origin_y=tmpl.origin_y,
                    diag=tmpl.diag,
                    crack_delay=crack_delay,
                    tex=tex,
                    base_surf=base_surf,
                )
            )

        return fragments

    def _compute_smoke_alpha(
        self,
        puff: SmokePuff,
        t: float,
        total_duration: float = T_TOTAL,
    ) -> int:
        """Calcula opacidad instantánea de una nube (nacimiento -> plenitud -> disipación)."""
        if t < puff.spawn_t:
            return 0

        fade_in_dur = 0.55 if puff.is_blanket else 0.48
        appear = _smoothstep(puff.spawn_t, puff.spawn_t + fade_in_dur, t)

        # Estado 4 (T_STATE3_END -> total_duration): disipación según puff.fade_order (1 primero -> 0 último)
        if t <= self.T_STATE3_END:
            disappear = 1.0
        else:
            state4_span = max(total_duration - self.T_STATE3_END, 0.6)
            fade_start = self.T_STATE3_END + (1.0 - puff.fade_order) * (state4_span * 0.38)
            fade_end = min(fade_start + state4_span * 0.60, total_duration)
            u = _clamp((t - fade_start) / max(fade_end - fade_start, 0.05), 0.0, 1.0)
            disappear = (1.0 - u) ** 2.2

        return int(_clamp(puff.peak_alpha * appear * disappear, 0.0, 255.0))

    def _compute_smoke_color(
        self,
        puff: SmokePuff,
        t: float,
        warm_rgb: Tuple[int, int, int] = (235, 115, 35),
    ) -> Tuple[int, int, int]:
        """Tintado dinámico: resplandor interno inicial que se enfría al tono base del humo."""
        r0, g0, b0 = puff.base_shade
        if puff.warm_factor > 0.0 and t < 1.65:
            wr, wg, wb = warm_rgb
            heat = _clamp(1.0 - (t - 0.18) / 1.35, 0.0, 1.0) ** 1.6 * puff.warm_factor
            r = int(_clamp(r0 + (wr - r0) * heat, 0, 255))
            g = int(_clamp(g0 + (wg - g0) * heat, 0, 255))
            b = int(_clamp(b0 + (wb - b0) * heat, 0, 255))
            return (r, g, b)
        return (r0, g0, b0)

    def _capture_desktop(
        self,
        synthetic_bg: Optional[pygame.Surface] = None,
    ) -> Tuple[DesktopLayout, pygame.Surface]:
        """Captura el escritorio completo en <20 ms o usa fondo sintético en modo pruebas."""
        if synthetic_bg is not None:
            w, h = synthetic_bg.get_size()
            layout = DesktopLayout(0, 0, w, h, ((0, 0, w, h),))
            return layout, synthetic_bg

        layout = get_desktop_layout(self.multimonitor)
        monitor_rect = {
            "left": layout.left,
            "top": layout.top,
            "width": layout.width,
            "height": layout.height,
        }
        with _create_mss() as sct:
            shot = sct.grab(monitor_rect)

        # Zero-copy wrapper sobre BGRA nativo de Windows
        bg_surf = pygame.image.frombuffer(shot.bgra, shot.size, "BGRA")
        return layout, bg_surf

    def _capture_macos_monitors(
        self,
        synthetic_bg: Optional[pygame.Surface] = None,
    ) -> Tuple[DesktopLayout, List[pygame.Surface]]:
        """
        En macOS captura cada monitor físico por separado y normaliza pantallas Retina
        (2x) al tamaño lógico del monitor para que 1 ventana Metal por pantalla encaje 1:1.
        """
        if synthetic_bg is not None:
            w, h = synthetic_bg.get_size()
            layout = DesktopLayout(0, 0, w, h, ((0, 0, w, h),))
            return layout, [synthetic_bg]

        layout = get_desktop_layout(self.multimonitor)
        surfs: List[pygame.Surface] = []
        with _create_mss() as sct:
            for mx, my, mw, mh in layout.local_monitors:
                shot = sct.grab({
                    "left": layout.left + mx,
                    "top": layout.top + my,
                    "width": mw,
                    "height": mh,
                })
                surf = pygame.image.frombuffer(shot.bgra, shot.size, "BGRA").copy()
                if shot.size != (mw, mh):
                    surf = pygame.transform.scale(surf, (mw, mh))
                surfs.append(surf)
        return layout, surfs

    def trigger(
        self,
        synthetic_bg: Optional[pygame.Surface] = None,
        rearm_after: bool = False,
    ) -> bool:
        """
        Ejecuta la secuencia completa de 5 estados a 60 FPS en el hilo principal.
        Al terminar destruye limpiamente las ventanas y devuelve el foco al usuario.
        Si `rearm_after=True`, vuelve a pre-calentar en silencio ventanas ocultas
        para la siguiente detonación con <30 ms de latencia.
        """
        if not self._prepared:
            self.prepare()

        t_trigger = time.perf_counter()
        prev_focus = _get_foreground_context()

        # 1. Captura de pantalla ultrarrápida (Estado 0)
        mac_mon_surfs: Optional[List[pygame.Surface]] = None
        bg_surf: Optional[pygame.Surface] = None
        try:
            if _IS_MACOS:
                layout, mac_mon_surfs = self._capture_macos_monitors(synthetic_bg=synthetic_bg)
                bg_surf = mac_mon_surfs[0]
            else:
                layout, bg_surf = self._capture_desktop(synthetic_bg=synthetic_bg)
        except Exception as exc:
            self._log(f"No se pudo capturar la pantalla (sesión bloqueada/permisos): {exc}")
            return False

        # 2. Generar perfil de variación único para esta detonación
        profile = self._variation.sample(
            randomize=self.randomize_blast,
            base_pre_shake=self.pre_shake_sec,
            n_blast_sounds=len(self._blast_sounds),
            preshake_durations=[d for d, _ in self._preshake_variants],
        )
        self.last_profile = profile
        self._log(
            f"Perfil: estilo={profile.style.name}, humo={profile.smoke_tone_name}, "
            f"malla={profile.mesh_key}, pre={profile.pre_shake_sec:.2f}s "
            f"(+{profile.suspense_pause_sec*1000:.0f}ms pausa), "
            f"disipacion={profile.dissipation_mode}, stagger={profile.monitor_stagger_sec*1000:.0f}ms"
        )

        # 3. Disparo inmediato de audio (retumbo previo si pre_shake > 0, o boom directo)
        has_preshake = profile.pre_shake_sec > 0.02
        if has_preshake:
            if 0 <= profile.preshake_sound_idx < len(self._preshake_variants):
                pre_snd = self._preshake_variants[profile.preshake_sound_idx][1]
                if pre_snd is not None:
                    try:
                        pre_snd.play()
                    except pygame.error:
                        pass
        else:
            if 0 <= profile.blast_sound_idx < len(self._blast_sounds):
                try:
                    self._blast_sounds[profile.blast_sound_idx].play()
                except pygame.error:
                    pass

        centers = self._resolve_blast_centers(layout, profile)
        use_gpu = _HAS_SDL2_GPU and os.environ.get("SDL_VIDEODRIVER") != "dummy"

        if _IS_MACOS and use_gpu and mac_mon_surfs is not None:
            try:
                self._run_gpu_sequence_macos(layout, mac_mon_surfs, centers, profile, t_trigger)
            except Exception as exc:
                self._log(f"Fallback a renderizado software en macOS ({exc})")
                self._ensure_mesh_pool(bg_surf.get_width(), bg_surf.get_height())
                single_layout = DesktopLayout(
                    layout.left, layout.top, bg_surf.get_width(), bg_surf.get_height(),
                    ((0, 0, bg_surf.get_width(), bg_surf.get_height()),),
                )
                self._run_software_sequence(
                    single_layout, bg_surf, self._resolve_blast_centers(single_layout, profile), profile, t_trigger
                )
        else:
            self._ensure_mesh_pool(layout.width, layout.height)
            if use_gpu:
                try:
                    self._run_gpu_sequence(layout, bg_surf, centers, profile, t_trigger)
                except Exception as exc:
                    self._log(f"Fallback a renderizado software (GPU no disponible: {exc})")
                    self._run_software_sequence(layout, bg_surf, centers, profile, t_trigger)
            else:
                self._run_software_sequence(layout, bg_surf, centers, profile, t_trigger)

        # Restaurar foco original al usuario
        _restore_foreground_context(prev_focus)

        # En modo demonio, dejar listas nuevas ventanas ocultas para la siguiente activación
        if rearm_after:
            self.prewarm_gpu_overlay()
        return True

    # -----------------------------------------------------------------------
    # Backend 1: Renderizado acelerado por GPU (pygame._sdl2.video)
    # -----------------------------------------------------------------------

    def _run_gpu_sequence(
        self,
        layout: DesktopLayout,
        bg_surf: pygame.Surface,
        centers: Sequence[Tuple[float, float, float, float]],
        profile: BlastProfile,
        t_trigger: float,
    ) -> None:
        bg_tex = None
        fragments: List[Fragment] = []
        aborted = False

        # Tomar la ventana GPU pre-calentada si existe (latencia <30 ms) o crear una nueva
        if self._standby_window is not None and self._standby_renderer is not None:
            window = self._standby_window
            renderer = self._standby_renderer
            hwnd = self._standby_hwnd
            smoke_texs = self._standby_smoke_texs
            spark_dot_tex = self._standby_spark_dot_tex
            spark_streak_tex = self._standby_spark_streak_tex
            shock_tex = self._standby_shock_tex
            prev_layout = self._standby_layout

            # Desvincular del standby (se destruirá limpiamente en el bloque finally)
            self._standby_window = None
            self._standby_renderer = None
            self._standby_hwnd = 0
            self._standby_layout = None
            self._standby_smoke_texs = []
            self._standby_spark_dot_tex = None
            self._standby_spark_streak_tex = None
            self._standby_shock_tex = None

            if prev_layout is None or (
                prev_layout.left != layout.left
                or prev_layout.top != layout.top
                or prev_layout.width != layout.width
                or prev_layout.height != layout.height
            ):
                window.size = (layout.width, layout.height)
                window.position = (layout.left, layout.top)
        else:
            win_title = f"NukeOverlay_{os.getpid()}"
            window = sdl2_video.Window(
                title=win_title,
                size=(layout.width, layout.height),
                position=(layout.left, layout.top),
                borderless=True,
                hidden=True,
            )
            renderer = sdl2_video.Renderer(window, accelerated=1, vsync=False)
            renderer.draw_blend_mode = 1
            hwnd = int(_user32.FindWindowW(None, win_title) or 0) if _IS_WINDOWS else 0
            smoke_texs = []
            spark_dot_tex = None
            spark_streak_tex = None
            shock_tex = None

        try:
            style = profile.style
            pre_shake = profile.pre_shake_sec if profile.pre_shake_sec > 0.02 else 0.0
            suspense_pause = profile.suspense_pause_sec if pre_shake > 0.0 else 0.0
            blast_start_t = pre_shake + suspense_pause
            blast_triggered = blast_start_t == 0.0
            blast_sound = (
                self._blast_sounds[profile.blast_sound_idx]
                if 0 <= profile.blast_sound_idx < len(self._blast_sounds)
                else None
            )

            # Subir Capa 1 (fondo intacto) y presentar Frame 0 inmediato (<30 ms)
            bg_tex = sdl2_video.Texture.from_surface(renderer, bg_surf)
            bg_tex.blend_mode = 0

            window.show()
            _force_window_topmost(hwnd, layout.left, layout.top, layout.width, layout.height)

            bg_tex.draw(dstrect=(0, 0, layout.width, layout.height))
            if blast_triggered:
                renderer.draw_color = (*style.flash_start, 255)
                renderer.fill_rect((0, 0, layout.width, layout.height))
            renderer.present()

            t_first_frame = time.perf_counter()
            self.last_latency_ms = (t_first_frame - t_trigger) * 1000.0
            self._log(f"Latencia disparo -> primer frame: {self.last_latency_ms:.2f} ms")

            # Si no venían pre-subidas del standby, cargar texturas de humo/chispas ahora
            if not smoke_texs:
                for surf in self._smoke_surfs:
                    st = sdl2_video.Texture.from_surface(renderer, surf)
                    st.blend_mode = 1
                    smoke_texs.append(st)
                spark_dot_tex = sdl2_video.Texture.from_surface(renderer, self._spark_dot_surf)
                spark_dot_tex.blend_mode = 2
                spark_streak_tex = sdl2_video.Texture.from_surface(renderer, self._spark_streak_surf)
                spark_streak_tex.blend_mode = 2
                shock_tex = sdl2_video.Texture.from_surface(renderer, self._shockwave_surf)
                shock_tex.blend_mode = 2

            # Aplicar tintes de paleta en GPU (coste 0 ms)
            spark_dot_tex.color = style.spark_tint
            spark_streak_tex.color = style.spark_tint
            shock_tex.color = style.shock_tint

            fragments = self._build_fragments(bg_surf, centers, profile, renderer=renderer)
            puffs, sparks = self._build_particles(layout, centers, profile)
            back_puffs = [p for p in puffs if p.layer == 0]
            front_puffs = [p for p in puffs if p.layer == 1]

            # Bucle en tiempo real a 60 FPS
            clock = pygame.time.Clock()
            t_start = t_first_frame
            t_prev = t_start
            fragments_purged = False
            frame_count = 0
            rng = random.Random()
            gravity = profile.gravity
            drag_coeff = profile.drag
            flash_end = profile.flash_end
            blast_total = profile.total_duration
            total_dur = blast_start_t + blast_total
            W, H = layout.width, layout.height

            while True:
                # Comprobar salida de emergencia (ESC) tanto vía eventos SDL como Win32 directo
                for ev in pygame.event.get():
                    if ev.type == pygame.QUIT:
                        aborted = True
                    elif ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE:
                        aborted = True
                if aborted or _is_escape_pressed():
                    aborted = True
                    break

                now = time.perf_counter()
                t_raw = now - t_start
                dt = min(now - t_prev, 0.05)
                t_prev = now

                if t_raw >= total_dur:
                    break

                # ---- FASE PREVIA: Vibración creciente + micro-pausa de suspense opcional ----
                if t_raw < blast_start_t:
                    if t_raw < pre_shake:
                        u = _clamp(t_raw / pre_shake, 0.0, 1.0)
                        amp = 2.0 + 24.0 * (u ** 2.05)
                        vib_x = (
                            math.sin(t_raw * 270.0) * 0.55
                            + rng.uniform(-1.0, 1.0) * 0.45
                        ) * amp
                        vib_y = (
                            math.cos(t_raw * 340.0) * 0.55
                            + rng.uniform(-1.0, 1.0) * 0.45
                        ) * amp
                        zoom = 1.0 + 0.028 * (u ** 2.1)
                    else:
                        # Micro-silencio tenso congelado (~85 ms) justo antes del estallido
                        u = 1.0
                        vib_x = 0.0
                        vib_y = 0.0
                        zoom = 1.028

                    zw = W * zoom
                    zh = H * zoom
                    zx = (W - zw) * 0.5 + vib_x
                    zy = (H - zh) * 0.5 + vib_y

                    bg_tex.draw(dstrect=(0, 0, W, H))
                    bg_tex.draw(dstrect=(zx, zy, zw, zh))

                    if u > 0.78 and t_raw < pre_shake:
                        tu = (u - 0.78) / 0.22
                        micro_amp = 6.0 * (tu ** 1.6)
                        for f in fragments:
                            jx = rng.uniform(-micro_amp, micro_amp)
                            jy = rng.uniform(-micro_amp, micro_amp)
                            f.tex.draw(
                                dstrect=(
                                    f.x - f.origin_x + vib_x + jx,
                                    f.y - f.origin_y + vib_y + jy,
                                    f.w,
                                    f.h,
                                ),
                                angle=rng.uniform(-1.6 * tu, 1.6 * tu),
                                origin=(f.origin_x, f.origin_y),
                            )

                        glow_a = int(42.0 * (tu ** 2.0))
                        if glow_a > 0:
                            renderer.draw_color = (*style.preshake_glow, glow_a)
                            renderer.fill_rect((0, 0, W, H))

                    renderer.present()
                    frame_count += 1
                    clock.tick(self.TARGET_FPS)
                    continue

                # ---- DETONACIÓN: transición exacta de vibración -> explosión ----
                if not blast_triggered:
                    blast_triggered = True
                    if blast_sound is not None:
                        try:
                            blast_sound.play()
                        except pygame.error:
                            pass

                t = t_raw - blast_start_t

                # ---- Actualización física ----
                # Sacudida de cámara en Estado 1 (0.0 – 0.36 s)
                shake_x = 0.0
                shake_y = 0.0
                if t < 0.36:
                    amp = 30.0 * ((1.0 - t / 0.36) ** 1.8)
                    shake_x = rng.uniform(-amp, amp)
                    shake_y = rng.uniform(-amp, amp)

                # Purga limpia de fragmentos cuando el humo cubre 100 % la pantalla (Estado 3)
                if not fragments_purged and t >= self.T_FRAGMENT_PURGE:
                    fragments.clear()
                    fragments_purged = True

                # Física de fragmentos (Estados 1 -> 3)
                if fragments and t >= 0.02:
                    drag = math.exp(-drag_coeff * dt)
                    alive_frags: List[Fragment] = []
                    for f in fragments:
                        if t > f.crack_delay:
                            if t < self.T_STATE1_END + f.crack_delay * 0.5:
                                ramp = _smoothstep(f.crack_delay, f.crack_delay + 0.24, t)
                                step = dt * (0.28 + 0.72 * ramp)
                            else:
                                step = dt
                                f.vy += gravity * dt
                                f.vx *= drag
                                f.vy *= drag

                            f.x += f.vx * step
                            f.y += f.vy * step
                            f.angle += f.omega * step
                            f.scale = _clamp(f.scale + f.scale_rate * step, 0.35, 1.95)

                        margin = f.diag * f.scale + 40.0
                        if -margin <= f.x <= W + margin and -margin <= f.y <= H + margin:
                            alive_frags.append(f)
                    fragments = alive_frags

                # Física de chispas (respetando desfase multimonitor, sin viento lateral)
                if sparks:
                    s_drag = math.exp(-1.35 * dt)
                    alive_sparks: List[Spark] = []
                    for s in sparks:
                        if t < s.delay:
                            alive_sparks.append(s)
                            continue
                        s.life += dt
                        if s.life < s.max_life:
                            s.vy += (gravity * 0.66) * dt
                            s.vx *= s_drag
                            s.vy *= s_drag
                            s.x += s.vx * dt
                            s.y += s.vy * dt
                            alive_sparks.append(s)
                    sparks = alive_sparks

                # Física de nubes de humo (expansión, deriva radial/térmica sin viento lateral)
                thermal_lift = 36.0 if profile.dissipation_mode == "bottom_to_top" else 14.0
                for p in puffs:
                    if t >= p.spawn_t:
                        p.x += p.vx * dt
                        p.y += p.vy * dt
                        p.vx *= math.exp(-0.55 * dt)
                        p.vy *= math.exp(-0.45 * dt)
                        p.angle += p.omega * dt
                        grow_rate = 1.65 if p.is_blanket else 1.35
                        p.size += (p.target_size - p.size) * min(1.0, dt * grow_rate)
                        if t > self.T_STATE3_END:
                            p.size += 38.0 * dt
                            p.y -= thermal_lift * dt

                # ---- Renderizado por capas ----
                # CAPA 1: Captura original intacta (siempre detrás)
                bg_tex.draw(dstrect=(0, 0, W, H))

                # Onda expansiva detrás de la malla (respetando desfase multimonitor)
                for cx, cy, ref_r, c_delay in centers:
                    t_c = t - c_delay
                    if 0.0 <= t_c < 0.58:
                        sw_u = t_c / 0.58
                        sw_alpha = int(235.0 * ((1.0 - sw_u) ** 1.7))
                        if sw_alpha > 2:
                            shock_tex.alpha = sw_alpha
                            diam = ref_r * (0.25 + 2.45 * (1.0 - (1.0 - sw_u) ** 2.2))
                            shock_tex.draw(
                                dstrect=(
                                    cx - diam * 0.5 + shake_x,
                                    cy - diam * 0.5 + shake_y,
                                    diam,
                                    diam,
                                )
                            )

                # CAPA HUMO TRASERO (detrás de los fragmentos para profundidad 3D)
                for p in back_puffs:
                    a = self._compute_smoke_alpha(p, t, blast_total)
                    if a <= 1:
                        continue
                    tex = smoke_texs[p.sprite_idx]
                    tex.alpha = a
                    tex.color = self._compute_smoke_color(p, t, style.smoke_warm_rgb)
                    half = p.size * 0.5
                    tex.draw(
                        dstrect=(p.x - half + shake_x * 0.35, p.y - half + shake_y * 0.35, p.size, p.size),
                        angle=p.angle,
                    )

                # CAPA 2: Fragmentos triangulares físicos con rotación GPU
                if fragments:
                    for f in fragments:
                        sw = f.w * f.scale
                        sh = f.h * f.scale
                        ox = f.origin_x * f.scale
                        oy = f.origin_y * f.scale
                        f.tex.draw(
                            dstrect=(f.x - ox + shake_x, f.y - oy + shake_y, sw, sh),
                            angle=f.angle,
                            origin=(ox, oy),
                        )

                # Chispas incandescentes (mezcla aditiva)
                if sparks:
                    for s in sparks:
                        if t < s.delay:
                            continue
                        u = s.life / s.max_life
                        sa = int(255.0 * ((1.0 - u) ** 1.4))
                        if sa <= 2:
                            continue
                        if s.streak:
                            spark_streak_tex.alpha = sa
                            ang_deg = math.degrees(math.atan2(s.vy, s.vx))
                            sw = 42.0 * s.size
                            sh = 11.0 * s.size
                            spark_streak_tex.draw(
                                dstrect=(s.x - sw * 0.5, s.y - sh * 0.5, sw, sh),
                                angle=ang_deg,
                            )
                        else:
                            spark_dot_tex.alpha = sa
                            sz = 20.0 * s.size
                            spark_dot_tex.draw(dstrect=(s.x - sz * 0.5, s.y - sz * 0.5, sz, sz))

                # CAPA HUMO FRONTAL (delante de los fragmentos -> cortina 100 % -> disipación)
                for p in front_puffs:
                    a = self._compute_smoke_alpha(p, t, blast_total)
                    if a <= 1:
                        continue
                    tex = smoke_texs[p.sprite_idx]
                    tex.alpha = a
                    tex.color = self._compute_smoke_color(p, t, style.smoke_warm_rgb)
                    half = p.size * 0.5
                    tex.draw(
                        dstrect=(p.x - half + shake_x * 0.5, p.y - half + shake_y * 0.5, p.size, p.size),
                        angle=p.angle,
                    )

                # FLASH DE ALTA INTENSIDAD (Estado 1: 255 -> 0 según paleta y duración variable)
                if t < flash_end:
                    fu = t / flash_end
                    flash_a = int(255.0 * ((1.0 - fu) ** 1.65))
                    if flash_a > 0:
                        r0, g0, b0 = style.flash_start
                        r1, g1, b1 = style.flash_end
                        fr = int(r0 + (r1 - r0) * fu)
                        fg = int(g0 + (g1 - g0) * fu)
                        fb = int(b0 + (b1 - b0) * fu)
                        renderer.draw_color = (fr, fg, fb, flash_a)
                        renderer.fill_rect((0, 0, W, H))

                renderer.present()
                frame_count += 1
                clock.tick(self.TARGET_FPS)

            elapsed = max(time.perf_counter() - t_start, 1e-3)
            self.last_avg_fps = frame_count / elapsed
            self._log(f"Secuencia GPU finalizada ({frame_count} frames, {self.last_avg_fps:.1f} FPS promedio)")

        finally:
            if aborted and pygame.mixer.get_init():
                pygame.mixer.fadeout(150)

            # Liberar texturas y destruir ventana limpiamente
            fragments.clear()
            smoke_texs.clear()
            bg_tex = None
            spark_dot_tex = None
            spark_streak_tex = None
            shock_tex = None
            renderer = None
            try:
                window.destroy()
            except Exception:
                pass
            pygame.event.clear()

    # -----------------------------------------------------------------------
    # Backend 1B: Renderizado multi-ventana GPU Metal para macOS
    #   (1 ventana NSWindow por monitor para cubrir Spaces independientes,
    #    barra de menú, Dock y apps en pantalla completa a 60 FPS)
    # -----------------------------------------------------------------------

    def _run_gpu_sequence_macos(
        self,
        layout: DesktopLayout,
        mon_surfs: Sequence[pygame.Surface],
        centers: Sequence[Tuple[float, float, float, float]],
        profile: BlastProfile,
        t_trigger: float,
    ) -> None:
        style = profile.style
        pre_shake = profile.pre_shake_sec if profile.pre_shake_sec > 0.02 else 0.0
        suspense_pause = profile.suspense_pause_sec if pre_shake > 0.0 else 0.0
        blast_start_t = pre_shake + suspense_pause
        blast_triggered = blast_start_t == 0.0
        blast_sound = (
            self._blast_sounds[profile.blast_sound_idx]
            if 0 <= profile.blast_sound_idx < len(self._blast_sounds)
            else None
        )

        # Tomar ventanas pre-calentadas si coinciden con los monitores actuales
        expected_rects = [
            (layout.left + mx, layout.top + my, mw, mh)
            for mx, my, mw, mh in layout.local_monitors
        ]
        reusable = (
            len(self._mac_standby_slots) == len(expected_rects)
            and all(
                slot["rect"] == rect
                for slot, rect in zip(self._mac_standby_slots, expected_rects)
            )
        )
        if reusable:
            slots = list(self._mac_standby_slots)
            self._mac_standby_slots = []
        else:
            self._dispose_standby_gpu()
            slots = []
            for idx, (abs_x, abs_y, mw, mh) in enumerate(expected_rects):
                title = f"NukeOverlay_{os.getpid()}_{idx}"
                win = sdl2_video.Window(
                    title=title,
                    size=(mw, mh),
                    position=(abs_x, abs_y),
                    borderless=True,
                    hidden=True,
                )
                ren = sdl2_video.Renderer(win, accelerated=1, vsync=False)
                ren.draw_blend_mode = 1
                smoke_texs = []
                for surf in self._smoke_surfs:
                    st = sdl2_video.Texture.from_surface(ren, surf)
                    st.blend_mode = 1
                    smoke_texs.append(st)
                sd_tex = sdl2_video.Texture.from_surface(ren, self._spark_dot_surf)
                sd_tex.blend_mode = 2
                ss_tex = sdl2_video.Texture.from_surface(ren, self._spark_streak_surf)
                ss_tex.blend_mode = 2
                sh_tex = sdl2_video.Texture.from_surface(ren, self._shockwave_surf)
                sh_tex.blend_mode = 2
                slots.append({
                    "title": title,
                    "window": win,
                    "renderer": ren,
                    "rect": (abs_x, abs_y, mw, mh),
                    "smoke_texs": smoke_texs,
                    "spark_dot_tex": sd_tex,
                    "spark_streak_tex": ss_tex,
                    "shock_tex": sh_tex,
                })

        aborted = False
        mon_states: List[Dict[str, Any]] = []

        try:
            # 1. Subir Capa 1 por monitor, mostrar sobre Spaces/Menu Bar/Dock y presentar Frame 0
            for idx, (slot, bg_surf) in enumerate(zip(slots, mon_surfs)):
                mw, mh = slot["rect"][2], slot["rect"][3]
                ren = slot["renderer"]
                win = slot["window"]

                bg_tex = sdl2_video.Texture.from_surface(ren, bg_surf)
                bg_tex.blend_mode = 0
                slot["bg_tex"] = bg_tex

                slot["spark_dot_tex"].color = style.spark_tint
                slot["spark_streak_tex"].color = style.spark_tint
                slot["shock_tex"].color = style.shock_tint

                win.show()
                if _pmac is not None:
                    pygame.event.pump()
                    _pmac.configure_overlay_nswindow(slot["title"])

                bg_tex.draw(dstrect=(0, 0, mw, mh))
                if blast_triggered:
                    ren.draw_color = (*style.flash_start, 255)
                    ren.fill_rect((0, 0, mw, mh))
                ren.present()

            t_first_frame = time.perf_counter()
            self.last_latency_ms = (t_first_frame - t_trigger) * 1000.0
            self._log(
                f"[macOS Metal] Latencia disparo -> primer frame ({len(slots)} monitor(es)): "
                f"{self.last_latency_ms:.2f} ms"
            )

            # 2. Construir fragmentos, humo en 2 capas y chispas locales para cada monitor
            for idx, (slot, bg_surf, (mx, my, mw, mh)) in enumerate(
                zip(slots, mon_surfs, layout.local_monitors)
            ):
                ren = slot["renderer"]
                # Traducir centro(s) de explosión a coordenadas locales de este monitor
                if idx < len(centers):
                    cx, cy, ref_r, c_delay = centers[idx]
                    local_centers = [(cx - mx, cy - my, ref_r, c_delay)]
                else:
                    cx, cy, ref_r, c_delay = centers[0]
                    local_centers = [(cx - mx, cy - my, ref_r, c_delay)]

                mon_layout = DesktopLayout(0, 0, mw, mh, ((0, 0, mw, mh),))
                pool = self._ensure_per_mon_mesh_pool(mw, mh)
                templates = pool.get(profile.mesh_key) or next(iter(pool.values()))

                frags = self._build_fragments(
                    bg_surf,
                    local_centers,
                    profile,
                    renderer=ren,
                    templates_override=templates,
                )
                puffs, sparks = self._build_particles(mon_layout, local_centers, profile)
                mon_states.append({
                    "slot": slot,
                    "w": mw,
                    "h": mh,
                    "centers": local_centers,
                    "fragments": frags,
                    "puffs": puffs,
                    "back_puffs": [p for p in puffs if p.layer == 0],
                    "front_puffs": [p for p in puffs if p.layer == 1],
                    "sparks": sparks,
                })

            # 3. Bucle sincronizado a 60 FPS sobre todos los monitores
            clock = pygame.time.Clock()
            t_start = t_first_frame
            t_prev = t_start
            fragments_purged = False
            frame_count = 0
            rng = random.Random()
            gravity = profile.gravity
            drag_coeff = profile.drag
            flash_end = profile.flash_end
            blast_total = profile.total_duration
            total_dur = blast_start_t + blast_total
            thermal_lift = 36.0 if profile.dissipation_mode == "bottom_to_top" else 14.0

            while True:
                for ev in pygame.event.get():
                    if ev.type == pygame.QUIT:
                        aborted = True
                    elif ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE:
                        aborted = True
                if aborted or _is_escape_pressed():
                    aborted = True
                    break

                now = time.perf_counter()
                t_raw = now - t_start
                dt = min(now - t_prev, 0.05)
                t_prev = now

                if t_raw >= total_dur:
                    break

                # ---- FASE PREVIA: Vibración creciente + pausa de suspense ----
                if t_raw < blast_start_t:
                    if t_raw < pre_shake:
                        u = _clamp(t_raw / pre_shake, 0.0, 1.0)
                        amp = 2.0 + 24.0 * (u ** 2.05)
                        vib_x = (math.sin(t_raw * 270.0) * 0.55 + rng.uniform(-1.0, 1.0) * 0.45) * amp
                        vib_y = (math.cos(t_raw * 340.0) * 0.55 + rng.uniform(-1.0, 1.0) * 0.45) * amp
                        zoom = 1.0 + 0.028 * (u ** 2.1)
                    else:
                        u = 1.0
                        vib_x = 0.0
                        vib_y = 0.0
                        zoom = 1.028

                    for ms in mon_states:
                        slot = ms["slot"]
                        ren = slot["renderer"]
                        bg_tex = slot["bg_tex"]
                        W, H = ms["w"], ms["h"]
                        zw, zh = W * zoom, H * zoom
                        zx, zy = (W - zw) * 0.5 + vib_x, (H - zh) * 0.5 + vib_y

                        bg_tex.draw(dstrect=(0, 0, W, H))
                        bg_tex.draw(dstrect=(zx, zy, zw, zh))

                        if u > 0.78 and t_raw < pre_shake:
                            tu = (u - 0.78) / 0.22
                            micro_amp = 6.0 * (tu ** 1.6)
                            for f in ms["fragments"]:
                                jx = rng.uniform(-micro_amp, micro_amp)
                                jy = rng.uniform(-micro_amp, micro_amp)
                                f.tex.draw(
                                    dstrect=(
                                        f.x - f.origin_x + vib_x + jx,
                                        f.y - f.origin_y + vib_y + jy,
                                        f.w,
                                        f.h,
                                    ),
                                    angle=rng.uniform(-1.6 * tu, 1.6 * tu),
                                    origin=(f.origin_x, f.origin_y),
                                )
                            glow_a = int(42.0 * (tu ** 2.0))
                            if glow_a > 0:
                                ren.draw_color = (*style.preshake_glow, glow_a)
                                ren.fill_rect((0, 0, W, H))
                        ren.present()

                    frame_count += 1
                    clock.tick(self.TARGET_FPS)
                    continue

                if not blast_triggered:
                    blast_triggered = True
                    if blast_sound is not None:
                        try:
                            blast_sound.play()
                        except pygame.error:
                            pass

                t = t_raw - blast_start_t

                shake_x = 0.0
                shake_y = 0.0
                if t < 0.36:
                    amp = 30.0 * ((1.0 - t / 0.36) ** 1.8)
                    shake_x = rng.uniform(-amp, amp)
                    shake_y = rng.uniform(-amp, amp)

                if not fragments_purged and t >= self.T_FRAGMENT_PURGE:
                    for ms in mon_states:
                        ms["fragments"].clear()
                    fragments_purged = True

                drag = math.exp(-drag_coeff * dt)
                s_drag = math.exp(-1.35 * dt)

                for ms in mon_states:
                    slot = ms["slot"]
                    ren = slot["renderer"]
                    bg_tex = slot["bg_tex"]
                    smoke_texs = slot["smoke_texs"]
                    spark_dot_tex = slot["spark_dot_tex"]
                    spark_streak_tex = slot["spark_streak_tex"]
                    shock_tex = slot["shock_tex"]
                    W, H = ms["w"], ms["h"]

                    # Física de fragmentos
                    if ms["fragments"] and t >= 0.02:
                        alive_frags: List[Fragment] = []
                        for f in ms["fragments"]:
                            if t > f.crack_delay:
                                if t < self.T_STATE1_END + f.crack_delay * 0.5:
                                    ramp = _smoothstep(f.crack_delay, f.crack_delay + 0.24, t)
                                    step = dt * (0.28 + 0.72 * ramp)
                                else:
                                    step = dt
                                    f.vy += gravity * dt
                                    f.vx *= drag
                                    f.vy *= drag
                                f.x += f.vx * step
                                f.y += f.vy * step
                                f.angle += f.omega * step
                                f.scale = _clamp(f.scale + f.scale_rate * step, 0.35, 1.95)
                            margin = f.diag * f.scale + 40.0
                            if -margin <= f.x <= W + margin and -margin <= f.y <= H + margin:
                                alive_frags.append(f)
                        ms["fragments"] = alive_frags

                    # Física de chispas
                    if ms["sparks"]:
                        alive_sparks: List[Spark] = []
                        for s in ms["sparks"]:
                            if t < s.delay:
                                alive_sparks.append(s)
                                continue
                            s.life += dt
                            if s.life < s.max_life:
                                s.vy += (gravity * 0.66) * dt
                                s.vx *= s_drag
                                s.vy *= s_drag
                                s.x += s.vx * dt
                                s.y += s.vy * dt
                                alive_sparks.append(s)
                        ms["sparks"] = alive_sparks

                    # Física de humo
                    for p in ms["puffs"]:
                        if t >= p.spawn_t:
                            p.x += p.vx * dt
                            p.y += p.vy * dt
                            p.vx *= math.exp(-0.55 * dt)
                            p.vy *= math.exp(-0.45 * dt)
                            p.angle += p.omega * dt
                            grow_rate = 1.65 if p.is_blanket else 1.35
                            p.size += (p.target_size - p.size) * min(1.0, dt * grow_rate)
                            if t > self.T_STATE3_END:
                                p.size += 38.0 * dt
                                p.y -= thermal_lift * dt

                    # Renderizado por capas
                    bg_tex.draw(dstrect=(0, 0, W, H))

                    for cx, cy, ref_r, c_delay in ms["centers"]:
                        t_c = t - c_delay
                        if 0.0 <= t_c < 0.58:
                            sw_u = t_c / 0.58
                            sw_alpha = int(235.0 * ((1.0 - sw_u) ** 1.7))
                            if sw_alpha > 2:
                                shock_tex.alpha = sw_alpha
                                diam = ref_r * (0.25 + 2.45 * (1.0 - (1.0 - sw_u) ** 2.2))
                                shock_tex.draw(
                                    dstrect=(cx - diam * 0.5 + shake_x, cy - diam * 0.5 + shake_y, diam, diam)
                                )

                    for p in ms["back_puffs"]:
                        a = self._compute_smoke_alpha(p, t, blast_total)
                        if a <= 1:
                            continue
                        tex = smoke_texs[p.sprite_idx]
                        tex.alpha = a
                        tex.color = self._compute_smoke_color(p, t, style.smoke_warm_rgb)
                        half = p.size * 0.5
                        tex.draw(
                            dstrect=(p.x - half + shake_x * 0.35, p.y - half + shake_y * 0.35, p.size, p.size),
                            angle=p.angle,
                        )

                    for f in ms["fragments"]:
                        sw, sh = f.w * f.scale, f.h * f.scale
                        ox, oy = f.origin_x * f.scale, f.origin_y * f.scale
                        f.tex.draw(
                            dstrect=(f.x - ox + shake_x, f.y - oy + shake_y, sw, sh),
                            angle=f.angle,
                            origin=(ox, oy),
                        )

                    for s in ms["sparks"]:
                        if t < s.delay:
                            continue
                        u = s.life / s.max_life
                        sa = int(255.0 * ((1.0 - u) ** 1.4))
                        if sa <= 2:
                            continue
                        if s.streak:
                            spark_streak_tex.alpha = sa
                            ang_deg = math.degrees(math.atan2(s.vy, s.vx))
                            sw, sh = 42.0 * s.size, 11.0 * s.size
                            spark_streak_tex.draw(
                                dstrect=(s.x - sw * 0.5, s.y - sh * 0.5, sw, sh),
                                angle=ang_deg,
                            )
                        else:
                            spark_dot_tex.alpha = sa
                            sz = 20.0 * s.size
                            spark_dot_tex.draw(dstrect=(s.x - sz * 0.5, s.y - sz * 0.5, sz, sz))

                    for p in ms["front_puffs"]:
                        a = self._compute_smoke_alpha(p, t, blast_total)
                        if a <= 1:
                            continue
                        tex = smoke_texs[p.sprite_idx]
                        tex.alpha = a
                        tex.color = self._compute_smoke_color(p, t, style.smoke_warm_rgb)
                        half = p.size * 0.5
                        tex.draw(
                            dstrect=(p.x - half + shake_x * 0.5, p.y - half + shake_y * 0.5, p.size, p.size),
                            angle=p.angle,
                        )

                    # Flash de cada monitor sincronizado con su propio retardo
                    m_delay = ms["centers"][0][3]
                    t_f = t - m_delay
                    if 0.0 <= t_f < flash_end:
                        fu = t_f / flash_end
                        flash_a = int(255.0 * ((1.0 - fu) ** 1.65))
                        if flash_a > 0:
                            r0, g0, b0 = style.flash_start
                            r1, g1, b1 = style.flash_end
                            ren.draw_color = (
                                int(r0 + (r1 - r0) * fu),
                                int(g0 + (g1 - g0) * fu),
                                int(b0 + (b1 - b0) * fu),
                                flash_a,
                            )
                            ren.fill_rect((0, 0, W, H))

                    ren.present()

                frame_count += 1
                clock.tick(self.TARGET_FPS)

            elapsed = max(time.perf_counter() - t_start, 1e-3)
            self.last_avg_fps = frame_count / elapsed
            self._log(f"[macOS Metal] Secuencia finalizada ({frame_count} frames, {self.last_avg_fps:.1f} FPS)")

        finally:
            if aborted and pygame.mixer.get_init():
                pygame.mixer.fadeout(150)

            # 1. Retirar inmediatamente las NSWindow del compositor WindowServer
            titles = {slot["title"] for slot in slots if "title" in slot}
            for slot in slots:
                win = slot.get("window")
                if win is not None:
                    try:
                        win.hide()
                    except Exception:
                        pass
            if _pmac is not None:
                _pmac.hide_overlay_nswindows(titles)

            # 2. Liberar todas las referencias de GPU/fragmentos y destruir ventanas SDL2
            for ms in mon_states:
                ms["fragments"].clear()
            mon_states.clear()
            for slot in slots:
                slot["bg_tex"] = None
                slot["smoke_texs"] = []
                slot["spark_dot_tex"] = None
                slot["spark_streak_tex"] = None
                slot["shock_tex"] = None
                slot["renderer"] = None
                win = slot.get("window")
                slot["window"] = None
                if win is not None:
                    try:
                        win.destroy()
                    except Exception as exc:
                        self._log(f"Aviso destruyendo ventana macOS: {exc}")
            slots.clear()
            gc.collect()

            # 3. Vaciar eventos SDL y RunLoop de Cocoa para garantizar cierre instantáneo
            pygame.event.clear()
            pygame.event.pump()
            if _pmac is not None:
                _pmac.flush_cocoa_events(ticks=5)

    # -----------------------------------------------------------------------
    # Backend 2: Fallback software (entornos sin aceleración D3D/OpenGL)
    # -----------------------------------------------------------------------

    def _run_software_sequence(
        self,
        layout: DesktopLayout,
        bg_surf: pygame.Surface,
        centers: Sequence[Tuple[float, float, float, float]],
        profile: BlastProfile,
        t_trigger: float,
    ) -> None:
        os.environ["SDL_VIDEO_WINDOW_POS"] = f"{layout.left},{layout.top}"
        screen = pygame.display.set_mode((layout.width, layout.height), pygame.NOFRAME)
        aborted = False

        try:
            if _IS_WINDOWS:
                try:
                    hwnd = int(pygame.display.get_wm_info().get("window", 0))
                    _force_window_topmost(hwnd, layout.left, layout.top, layout.width, layout.height)
                except Exception:
                    pass

            style = profile.style
            pre_shake = profile.pre_shake_sec if profile.pre_shake_sec > 0.02 else 0.0
            suspense_pause = profile.suspense_pause_sec if pre_shake > 0.0 else 0.0
            blast_start_t = pre_shake + suspense_pause
            blast_triggered = blast_start_t == 0.0
            blast_sound = (
                self._blast_sounds[profile.blast_sound_idx]
                if 0 <= profile.blast_sound_idx < len(self._blast_sounds)
                else None
            )

            bg_conv = bg_surf.convert()
            flash_surf = pygame.Surface((layout.width, layout.height))
            flash_surf.fill(style.flash_start)
            screen.blit(bg_conv, (0, 0))
            if blast_triggered:
                screen.blit(flash_surf, (0, 0))
            pygame.display.flip()

            t_first_frame = time.perf_counter()
            self.last_latency_ms = (t_first_frame - t_trigger) * 1000.0
            self._log(f"[SW] Latencia disparo -> primer frame: {self.last_latency_ms:.2f} ms")

            # Pre-escalar y tintar sprites de humo según el color de humo del perfil
            avg_smoke_rgb = (
                (profile.smoke_rgb_min[0] + profile.smoke_rgb_max[0]) // 2,
                (profile.smoke_rgb_min[1] + profile.smoke_rgb_max[1]) // 2,
                (profile.smoke_rgb_min[2] + profile.smoke_rgb_max[2]) // 2,
            )
            smoke_cache = []
            for s in self._smoke_surfs:
                sc = s.convert_alpha()
                sc.fill((*avg_smoke_rgb, 255), special_flags=pygame.BLEND_RGBA_MULT)
                smoke_cache.append([
                    pygame.transform.smoothscale(sc, (sz, sz))
                    for sz in (220, 380, 560, 760)
                ])

            fragments = self._build_fragments(bg_surf, centers, profile, renderer=None)
            puffs, sparks = self._build_particles(layout, centers, profile)
            back_puffs = [p for p in puffs if p.layer == 0]
            front_puffs = [p for p in puffs if p.layer == 1]

            clock = pygame.time.Clock()
            t_start = t_first_frame
            t_prev = t_start
            fragments_purged = False
            frame_count = 0
            rng = random.Random()
            gravity = profile.gravity
            drag_coeff = profile.drag
            flash_end = profile.flash_end
            blast_total = profile.total_duration
            total_dur = blast_start_t + blast_total
            W, H = layout.width, layout.height

            def _pick_smoke(idx: int, size: float) -> pygame.Surface:
                bucket = 0 if size < 300 else (1 if size < 470 else (2 if size < 660 else 3))
                return smoke_cache[idx][bucket]

            while True:
                for ev in pygame.event.get():
                    if ev.type == pygame.QUIT:
                        aborted = True
                    elif ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE:
                        aborted = True
                if aborted or _is_escape_pressed():
                    aborted = True
                    break

                now = time.perf_counter()
                t_raw = now - t_start
                dt = min(now - t_prev, 0.05)
                t_prev = now

                if t_raw >= total_dur:
                    break

                if t_raw < blast_start_t:
                    if t_raw < pre_shake:
                        u = _clamp(t_raw / pre_shake, 0.0, 1.0)
                        amp = 2.0 + 24.0 * (u ** 2.05)
                        vib_x = int((math.sin(t_raw * 270.0) * 0.55 + rng.uniform(-1.0, 1.0) * 0.45) * amp)
                        vib_y = int((math.cos(t_raw * 340.0) * 0.55 + rng.uniform(-1.0, 1.0) * 0.45) * amp)
                    else:
                        u = 1.0
                        vib_x = 0
                        vib_y = 0

                    screen.blit(bg_conv, (0, 0))
                    screen.blit(bg_conv, (vib_x, vib_y))
                    if u > 0.78 and t_raw < pre_shake:
                        tu = (u - 0.78) / 0.22
                        glow_a = int(42.0 * (tu ** 2.0))
                        if glow_a > 0:
                            flash_surf.fill(style.preshake_glow)
                            flash_surf.set_alpha(glow_a)
                            screen.blit(flash_surf, (0, 0))
                    pygame.display.flip()
                    frame_count += 1
                    clock.tick(self.TARGET_FPS)
                    continue

                if not blast_triggered:
                    blast_triggered = True
                    if blast_sound is not None:
                        try:
                            blast_sound.play()
                        except pygame.error:
                            pass

                t = t_raw - blast_start_t

                shake_x = 0.0
                shake_y = 0.0
                if t < 0.36:
                    amp = 26.0 * ((1.0 - t / 0.36) ** 1.8)
                    shake_x = rng.uniform(-amp, amp)
                    shake_y = rng.uniform(-amp, amp)

                if not fragments_purged and t >= self.T_FRAGMENT_PURGE:
                    fragments.clear()
                    fragments_purged = True

                if fragments and t >= 0.02:
                    drag = math.exp(-drag_coeff * dt)
                    alive_frags: List[Fragment] = []
                    for f in fragments:
                        if t > f.crack_delay:
                            step = dt if t >= self.T_STATE1_END else dt * 0.65
                            if t >= self.T_STATE1_END:
                                f.vy += gravity * dt
                                f.vx *= drag
                                f.vy *= drag
                            f.x += f.vx * step
                            f.y += f.vy * step
                            f.angle += f.omega * step
                        margin = f.diag + 40.0
                        if -margin <= f.x <= W + margin and -margin <= f.y <= H + margin:
                            alive_frags.append(f)
                    fragments = alive_frags

                if sparks:
                    alive_sparks: List[Spark] = []
                    for s in sparks:
                        if t < s.delay:
                            alive_sparks.append(s)
                            continue
                        s.life += dt
                        if s.life < s.max_life:
                            s.vy += (gravity * 0.66) * dt
                            s.x += s.vx * dt
                            s.y += s.vy * dt
                            alive_sparks.append(s)
                    sparks = alive_sparks

                thermal_lift = 36.0 if profile.dissipation_mode == "bottom_to_top" else 14.0
                for p in puffs:
                    if t >= p.spawn_t:
                        p.x += p.vx * dt
                        p.y += p.vy * dt
                        p.size += (p.target_size - p.size) * min(1.0, dt * 1.45)
                        if t > self.T_STATE3_END:
                            p.y -= thermal_lift * dt

                # Capa 1: Fondo intacto
                screen.blit(bg_conv, (0, 0))

                # Humo trasero
                for p in back_puffs:
                    a = self._compute_smoke_alpha(p, t, blast_total)
                    if a <= 2:
                        continue
                    s_img = _pick_smoke(p.sprite_idx, p.size)
                    s_img.set_alpha(a)
                    screen.blit(s_img, (int(p.x - s_img.get_width() * 0.5), int(p.y - s_img.get_height() * 0.5)))

                # Fragmentos
                for f in fragments:
                    if f.base_surf is None:
                        continue
                    rot = pygame.transform.rotate(f.base_surf, -f.angle) if abs(f.angle) > 1.5 else f.base_surf
                    rrect = rot.get_rect(center=(int(f.x + shake_x), int(f.y + shake_y)))
                    screen.blit(rot, rrect)

                # Chispas
                sr, sg, sb = style.spark_tint
                for s in sparks:
                    if t < s.delay:
                        continue
                    u = s.life / s.max_life
                    fade = 1.0 - u
                    col = (int(sr * fade), int(sg * fade), int(sb * fade))
                    pygame.draw.circle(screen, col, (int(s.x), int(s.y)), max(2, int(4 * s.size)))

                # Humo frontal
                for p in front_puffs:
                    a = self._compute_smoke_alpha(p, t, blast_total)
                    if a <= 2:
                        continue
                    s_img = _pick_smoke(p.sprite_idx, p.size)
                    s_img.set_alpha(a)
                    screen.blit(s_img, (int(p.x - s_img.get_width() * 0.5), int(p.y - s_img.get_height() * 0.5)))

                # Flash de alta intensidad según paleta
                if t < flash_end:
                    fu = t / flash_end
                    flash_a = int(255.0 * ((1.0 - fu) ** 1.65))
                    if flash_a > 0:
                        r0, g0, b0 = style.flash_start
                        r1, g1, b1 = style.flash_end
                        flash_surf.fill((
                            int(r0 + (r1 - r0) * fu),
                            int(g0 + (g1 - g0) * fu),
                            int(b0 + (b1 - b0) * fu),
                        ))
                        flash_surf.set_alpha(flash_a)
                        screen.blit(flash_surf, (0, 0))

                pygame.display.flip()
                frame_count += 1
                clock.tick(self.TARGET_FPS)

            elapsed = max(time.perf_counter() - t_start, 1e-3)
            self.last_avg_fps = frame_count / elapsed
            self._log(f"[SW] Secuencia finalizada ({frame_count} frames, {self.last_avg_fps:.1f} FPS)")

        finally:
            if aborted and pygame.mixer.get_init():
                pygame.mixer.fadeout(150)
            if _IS_MACOS and _pmac is not None:
                _pmac.hide_overlay_nswindows()
            pygame.display.quit()
            if _IS_MACOS and _pmac is not None:
                _pmac.flush_cocoa_events(ticks=5)
            pygame.display.init()

    def shutdown(self) -> None:
        """Cierra limpiamente la ventana en espera y todos los subsistemas de pygame."""
        self._dispose_standby_gpu()
        try:
            if pygame.mixer.get_init():
                pygame.mixer.stop()
            pygame.quit()
        except Exception:
            pass
