"""
assets_proc.py - Generador procedural en memoria de sprites de humo, chispas,
onda expansiva, sonido de explosión e icono discreto de bandeja del sistema.

Cero archivos externos obligatorios: todo se sintetiza al arrancar usando
numpy + pygame + Pillow, con soporte opcional para cargar 'explosion.wav'
desde la carpeta del ejecutable o del script.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional, Tuple

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import numpy as np
import pygame
from PIL import Image, ImageDraw


def get_app_dir() -> Path:
    """
    Devuelve el directorio del ejecutable o del script Python.
    En un bundle macOS (`Nuke.app/Contents/MacOS/Nuke`), apunta a la carpeta
    que contiene `Nuke.app` para que el usuario pueda soltar `explosion.wav`
    justo al lado de la aplicación.
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if sys.platform == "darwin" and exe_dir.name == "MacOS" and exe_dir.parent.name == "Contents":
            return exe_dir.parent.parent.parent
        return exe_dir
    return Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Ruido procedural suave multi-escala (FBM 2D vectorizado en NumPy)
# ---------------------------------------------------------------------------

def _value_noise_2d(
    height: int,
    width: int,
    grid_y: int,
    grid_x: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """Genera ruido de valor 2D con interpolación suavizada (quintic smoothstep)."""
    lattice = rng.random((grid_y + 1, grid_x + 1), dtype=np.float32)

    y = np.linspace(0.0, float(grid_y), height, endpoint=False, dtype=np.float32)
    x = np.linspace(0.0, float(grid_x), width, endpoint=False, dtype=np.float32)

    yi = np.floor(y).astype(np.int32)
    xi = np.floor(x).astype(np.int32)
    yf = y - yi
    xf = x - xi

    # Curva quintic smoothstep: 6t^5 - 15t^4 + 10t^3
    u = xf * xf * xf * (xf * (xf * 6.0 - 15.0) + 10.0)
    v = yf * yf * yf * (yf * (yf * 6.0 - 15.0) + 10.0)

    c00 = lattice[yi[:, None], xi[None, :]]
    c10 = lattice[yi[:, None], xi[None, :] + 1]
    c01 = lattice[yi[:, None] + 1, xi[None, :]]
    c11 = lattice[yi[:, None] + 1, xi[None, :] + 1]

    nx0 = c00 + (c10 - c00) * u[None, :]
    nx1 = c01 + (c11 - c01) * u[None, :]
    return nx0 + (nx1 - nx0) * v[:, None]


def _fbm_2d(
    size: int,
    rng: np.random.Generator,
    octaves: Tuple[Tuple[int, float], ...] = (
        (3, 0.45),
        (6, 0.27),
        (12, 0.16),
        (24, 0.08),
        (48, 0.04),
    ),
) -> np.ndarray:
    """Fractal Brownian Motion 2D normalizado a [0, 1]."""
    acc = np.zeros((size, size), dtype=np.float32)
    weight_sum = 0.0
    for freq, amp in octaves:
        acc += _value_noise_2d(size, size, freq, freq, rng) * amp
        weight_sum += amp
    acc /= max(weight_sum, 1e-6)
    lo, hi = float(acc.min()), float(acc.max())
    if hi > lo:
        acc = (acc - lo) / (hi - lo)
    return acc


def generate_smoke_sprites(
    count: int = 5,
    size: int = 320,
    seed: int = 42,
) -> List[pygame.Surface]:
    """
    Genera `count` sprites procedurales de humo volumétrico con:
      - Contorno orgánico irregular (deformación radial por FBM)
      - Degradado alfa radial suave (0 garantizado en el borde para evitar cortes)
      - Sombreado interno tridimensional (iluminación superior suave + núcleo denso)
    """
    rng = np.random.default_rng(seed)
    sprites: List[pygame.Surface] = []

    lin = np.linspace(-1.0, 1.0, size, dtype=np.float32)
    xx, yy = np.meshgrid(lin, lin)
    dist = np.sqrt(xx * xx + yy * yy)

    # Sombreado direccional sutil para sensación volumétrica 3D
    light_grad = np.clip(0.55 - 0.30 * yy - 0.18 * xx, 0.15, 0.95)

    for idx in range(count):
        fbm_main = _fbm_2d(size, rng)
        fbm_detail = _fbm_2d(
            size,
            rng,
            octaves=((5, 0.5), (11, 0.3), (22, 0.2)),
        )

        # Deformación orgánica del contorno circular para crear volutas reales
        warped_dist = dist + (fbm_detail - 0.5) * 0.46
        # Máscara radial suave que llega exactamente a 0 antes del borde (r = 0.96)
        edge_t = np.clip((0.96 - warped_dist) / 0.62, 0.0, 1.0)
        radial_mask = edge_t * edge_t * (3.0 - 2.0 * edge_t)

        # Borde de seguridad absoluto para garantizar 0 alfa en el perímetro
        outer_clamp = np.clip((0.99 - dist) / 0.12, 0.0, 1.0)
        outer_clamp = outer_clamp * outer_clamp * (3.0 - 2.0 * outer_clamp)

        # Densidad de humo con núcleo denso y bordes algodonosos
        density = radial_mask * outer_clamp * (0.68 + 0.56 * fbm_main)
        # Empuje suave en el núcleo para asegurar cobertura del 100 % en Estado 3
        core_boost = np.clip((0.64 - dist) / 0.64, 0.0, 1.0) ** 1.45 * 0.48
        alpha = np.clip(density + core_boost * outer_clamp, 0.0, 1.0)

        # Base blanca luminosa con relieve volumétrico 3D (180..255)
        # para que tex.color en GPU pueda tintar fielmente desde carbón hasta vapor blanco
        raw_tone = 0.65 * fbm_main * light_grad + 0.35 * fbm_detail
        t_lo, t_hi = float(raw_tone.min()), float(raw_tone.max())
        if t_hi > t_lo:
            raw_tone = (raw_tone - t_lo) / (t_hi - t_lo)
        base_lum = np.clip((0.70 + 0.30 * raw_tone) * 255.0, 178.0, 255.0)

        rgba = np.empty((size, size, 4), dtype=np.uint8)
        rgba[:, :, 0] = base_lum.astype(np.uint8)
        rgba[:, :, 1] = base_lum.astype(np.uint8)
        rgba[:, :, 2] = base_lum.astype(np.uint8)
        rgba[:, :, 3] = (alpha * 255.0).astype(np.uint8)

        surf = pygame.image.frombuffer(rgba.tobytes(), (size, size), "RGBA").copy()
        sprites.append(surf)

    return sprites


def generate_spark_surfaces() -> Tuple[pygame.Surface, pygame.Surface]:
    """
    Genera dos sprites de chispas incandescentes para render aditivo:
      1. Chispa circular brillante (32x32)
      2. Estela/chispa alargada por velocidad (56x14)
    """
    # 1. Chispa circular con halo cálido
    sz = 32
    lin = np.linspace(-1.0, 1.0, sz, dtype=np.float32)
    xx, yy = np.meshgrid(lin, lin)
    r = np.sqrt(xx * xx + yy * yy)

    core = np.clip(1.0 - r / 0.38, 0.0, 1.0) ** 1.5
    halo = np.clip(1.0 - r / 0.98, 0.0, 1.0) ** 2.4

    rgba = np.zeros((sz, sz, 4), dtype=np.uint8)
    rgba[:, :, 0] = np.clip((halo * 1.15 + core) * 255.0, 0, 255).astype(np.uint8)
    rgba[:, :, 1] = np.clip((halo * 0.55 + core * 0.95) * 255.0, 0, 255).astype(np.uint8)
    rgba[:, :, 2] = np.clip((halo * 0.10 + core * 0.85) * 255.0, 0, 255).astype(np.uint8)
    rgba[:, :, 3] = np.clip(np.maximum(halo, core) * 255.0, 0, 255).astype(np.uint8)
    dot_surf = pygame.image.frombuffer(rgba.tobytes(), (sz, sz), "RGBA").copy()

    # 2. Estela direccional para chispas rápidas
    sw, sh = 56, 14
    lx = np.linspace(-1.0, 1.0, sw, dtype=np.float32)
    ly = np.linspace(-1.0, 1.0, sh, dtype=np.float32)
    sx, sy = np.meshgrid(lx, ly)
    # Cabeza brillante a la derecha (x > 0), cola que se estrecha hacia la izquierda
    rx = np.where(sx > 0.0, sx / 0.45, -sx / 0.98)
    ry = sy / (0.65 + 0.35 * np.clip(sx, -1.0, 1.0))
    d = np.sqrt(rx * rx + ry * ry)

    glow = np.clip(1.0 - d, 0.0, 1.0) ** 1.8
    hot = np.clip(1.0 - np.sqrt((sx - 0.15) ** 2 * 5.0 + sy * sy * 3.0), 0.0, 1.0)

    srgba = np.zeros((sh, sw, 4), dtype=np.uint8)
    srgba[:, :, 0] = np.clip((glow * 1.1 + hot) * 255.0, 0, 255).astype(np.uint8)
    srgba[:, :, 1] = np.clip((glow * 0.58 + hot * 0.92) * 255.0, 0, 255).astype(np.uint8)
    srgba[:, :, 2] = np.clip((glow * 0.12 + hot * 0.80) * 255.0, 0, 255).astype(np.uint8)
    srgba[:, :, 3] = np.clip(np.maximum(glow, hot) * 255.0, 0, 255).astype(np.uint8)
    streak_surf = pygame.image.frombuffer(srgba.tobytes(), (sw, sh), "RGBA").copy()

    return dot_surf, streak_surf


def generate_shockwave_surface(size: int = 256) -> pygame.Surface:
    """Genera un anillo de onda expansiva cálida con degradado suave."""
    lin = np.linspace(-1.0, 1.0, size, dtype=np.float32)
    xx, yy = np.meshgrid(lin, lin)
    r = np.sqrt(xx * xx + yy * yy)

    # Anillo centrado en r = 0.78 con estela interior
    ring = np.exp(-((r - 0.78) ** 2) / (2.0 * 0.065 ** 2))
    inner_glow = np.exp(-((r - 0.66) ** 2) / (2.0 * 0.14 ** 2)) * 0.35
    outer_cut = np.clip((0.99 - r) / 0.08, 0.0, 1.0)
    intensity = np.clip((ring + inner_glow) * outer_cut, 0.0, 1.0)

    rgba = np.zeros((size, size, 4), dtype=np.uint8)
    rgba[:, :, 0] = np.clip(intensity * 255.0, 0, 255).astype(np.uint8)
    rgba[:, :, 1] = np.clip(intensity * 195.0, 0, 255).astype(np.uint8)
    rgba[:, :, 2] = np.clip(intensity * 115.0, 0, 255).astype(np.uint8)
    rgba[:, :, 3] = np.clip(intensity * 210.0, 0, 255).astype(np.uint8)

    return pygame.image.frombuffer(rgba.tobytes(), (size, size), "RGBA").copy()


# ---------------------------------------------------------------------------
# Sintetizador procedural de explosión (NumPy -> pygame.mixer.Sound)
# ---------------------------------------------------------------------------

def _fft_filter(
    signal: np.ndarray,
    sample_rate: int,
    low_hz: float = 0.0,
    high_hz: float = 20000.0,
) -> np.ndarray:
    """Filtro pasa-banda / pasa-bajos suave en el dominio de la frecuencia."""
    spec = np.fft.rfft(signal)
    freqs = np.fft.rfftfreq(len(signal), d=1.0 / sample_rate)

    mask = np.ones_like(freqs, dtype=np.float32)
    if high_hz < sample_rate * 0.5:
        # Caída suave tipo Butterworth de 2º orden
        mask *= 1.0 / np.sqrt(1.0 + (freqs / max(high_hz, 1.0)) ** 4)
    if low_hz > 0.0:
        safe_f = np.maximum(freqs, 1e-3)
        mask *= 1.0 / np.sqrt(1.0 + (low_hz / safe_f) ** 4)
        mask[0] = 0.0

    return np.fft.irfft(spec * mask, n=len(signal)).astype(np.float32)


def generate_explosion_sound(
    custom_wav_name: Optional[str] = "explosion.wav",
    sample_rate: int = 44100,
    duration: float = 4.2,
    seed: int = 1337,
    sub_end_hz: float = 24.0,
    debris_count: int = 48,
    fire_cutoff_hz: float = 1350.0,
) -> Optional[pygame.mixer.Sound]:
    """
    Carga `explosion.wav` si existe junto al ejecutable/script; de lo contrario,
    sintetiza proceduralmente en memoria un efecto cinematográfico estéreo
    (golpe subgrave + cuerpo de detonación + estallido de escombros + retumbo).
    """
    if not pygame.mixer.get_init():
        return None

    # 1. Soporte opcional para archivo personalizado
    if custom_wav_name:
        wav_path = get_app_dir() / custom_wav_name
        if wav_path.is_file():
            try:
                return pygame.mixer.Sound(str(wav_path))
            except pygame.error:
                pass  # Fallback automático al sintetizador procedural

    # 2. Síntesis procedural multicapa en memoria
    rng = np.random.default_rng(seed)
    n_samples = int(sample_rate * duration)
    t = np.linspace(0.0, duration, n_samples, endpoint=False, dtype=np.float32)

    # Capa A: Transitorio explosivo instantáneo (crack de choque en los primeros 90 ms)
    crack_noise_l = rng.standard_normal(n_samples).astype(np.float32)
    crack_noise_r = rng.standard_normal(n_samples).astype(np.float32)
    crack_env = np.exp(-t / 0.032) * (1.0 - np.exp(-t / 0.0015))
    crack_l = _fft_filter(crack_noise_l, sample_rate, low_hz=180.0, high_hz=6800.0) * crack_env * 1.15
    crack_r = _fft_filter(crack_noise_r, sample_rate, low_hz=180.0, high_hz=6800.0) * crack_env * 1.15

    # Capa B: Impacto subgrave con caída de frecuencia (115 Hz -> sub_end_hz)
    freq_drop = sub_end_hz + (115.0 - sub_end_hz) * np.exp(-t / 0.11)
    phase = 2.0 * np.pi * np.cumsum(freq_drop) / sample_rate
    sub_env = np.exp(-t / 0.58) * (1.0 - np.exp(-t / 0.003))
    sub_boom = (np.sin(phase) + 0.35 * np.sin(2.0 * phase)) * sub_env * 1.35

    # Capa C: Cuerpo medio-grave de la explosión (retumbo profundo estéreo)
    rumble_l = _fft_filter(
        rng.standard_normal(n_samples).astype(np.float32),
        sample_rate,
        low_hz=26.0,
        high_hz=240.0,
    )
    rumble_r = _fft_filter(
        rng.standard_normal(n_samples).astype(np.float32),
        sample_rate,
        low_hz=26.0,
        high_hz=240.0,
    )
    # Normalizar nivel RMS del filtro antes de aplicar envolvente
    rumble_scale = 1.0 / max(float(np.std(rumble_l)), 1e-5)
    rumble_env = np.exp(-t / 1.18) * (1.0 - np.exp(-t / 0.015))
    # Modulación orgánica lenta para efecto de oleadas de humo y fuego
    billow_mod = 0.78 + 0.22 * np.sin(2.0 * np.pi * 3.1 * t + 0.4) * np.exp(-t / 2.2)
    rumble_l = rumble_l * rumble_scale * rumble_env * billow_mod * 0.68
    rumble_r = rumble_r * rumble_scale * rumble_env * billow_mod * 0.68

    # Capa D: Rugido medio de bola de fuego (220 Hz – fire_cutoff_hz)
    fire_l = _fft_filter(
        rng.standard_normal(n_samples).astype(np.float32),
        sample_rate,
        low_hz=220.0,
        high_hz=fire_cutoff_hz,
    )
    fire_r = _fft_filter(
        rng.standard_normal(n_samples).astype(np.float32),
        sample_rate,
        low_hz=220.0,
        high_hz=fire_cutoff_hz,
    )
    fire_scale = 1.0 / max(float(np.std(fire_l)), 1e-5)
    fire_env = np.exp(-t / 0.55) * (1.0 - np.exp(-t / 0.008))
    fire_l = fire_l * fire_scale * fire_env * 0.42
    fire_r = fire_r * fire_scale * fire_env * 0.42

    # Capa E: Estallido y lluvia de fragmentos / cristales rotos (0.04 s – 1.35 s)
    debris_l = np.zeros(n_samples, dtype=np.float32)
    debris_r = np.zeros(n_samples, dtype=np.float32)
    n_bursts = max(12, int(debris_count))
    burst_times = rng.exponential(scale=0.30, size=n_bursts) + 0.04
    for bt in burst_times:
        if bt >= 1.55:
            continue
        start = int(bt * sample_rate)
        length = int(rng.uniform(0.008, 0.032) * sample_rate)
        end = min(start + length, n_samples)
        seg_len = end - start
        if seg_len <= 4:
            continue
        pan = float(rng.uniform(0.15, 0.85))
        amp = float(rng.uniform(0.12, 0.42)) * float(np.exp(-bt / 0.65))
        burst = rng.standard_normal(seg_len).astype(np.float32)
        b_env = np.exp(-np.linspace(0.0, 5.5, seg_len, dtype=np.float32))
        debris_l[start:end] += burst * b_env * amp * (1.0 - pan)
        debris_r[start:end] += burst * b_env * amp * pan

    debris_l = _fft_filter(debris_l, sample_rate, low_hz=1400.0, high_hz=8500.0)
    debris_r = _fft_filter(debris_r, sample_rate, low_hz=1400.0, high_hz=8500.0)

    # Mezcla estéreo + saturación cálida cinematográfica
    mix_l = crack_l + sub_boom + rumble_l + fire_l + debris_l
    mix_r = crack_r + sub_boom + rumble_r + fire_r + debris_r

    mix_l = np.tanh(mix_l * 1.15)
    mix_r = np.tanh(mix_r * 1.15)

    # Fade-out limpio al final para evitar clics
    fade_out_samples = int(0.30 * sample_rate)
    if fade_out_samples < n_samples:
        fade_curve = np.linspace(1.0, 0.0, fade_out_samples, dtype=np.float32)
        mix_l[-fade_out_samples:] *= fade_curve
        mix_r[-fade_out_samples:] *= fade_curve

    peak = max(float(np.max(np.abs(mix_l))), float(np.max(np.abs(mix_r))), 1e-6)
    norm = 0.92 / peak
    stereo = np.stack((mix_l * norm, mix_r * norm), axis=-1)
    pcm16 = np.ascontiguousarray(np.clip(stereo * 32767.0, -32767, 32767).astype(np.int16))

    return pygame.sndarray.make_sound(pcm16)


def generate_explosion_variants(
    custom_wav_name: Optional[str] = "explosion.wav",
    sample_rate: int = 44100,
) -> List[pygame.mixer.Sound]:
    """
    Devuelve un pool de 3 variantes de explosión pre-sintetizadas en memoria
    (subgrave profundo, balanceado y seco/cristalino) para evitar monotonía
    acústica sin añadir latencia al disparar. Si existe `explosion.wav`, lo usa.
    """
    if not pygame.mixer.get_init():
        return []

    if custom_wav_name:
        wav_path = get_app_dir() / custom_wav_name
        if wav_path.is_file():
            try:
                return [pygame.mixer.Sound(str(wav_path))]
            except pygame.error:
                pass

    specs = (
        # (seed, sub_end_hz, debris_count, fire_cutoff_hz, duration)
        (1337, 20.0, 40, 1150.0, 4.35),  # Muy grave / sísmica
        (2718, 25.0, 56, 1450.0, 4.15),  # Equilibrada / cinematográfica
        (3141, 32.0, 72, 1850.0, 3.95),  # Seca / mucho crujido de cristal
    )
    sounds: List[pygame.mixer.Sound] = []
    for seed, sub_hz, debris_n, fire_hz, dur in specs:
        snd = generate_explosion_sound(
            custom_wav_name=None,
            sample_rate=sample_rate,
            duration=dur,
            seed=seed,
            sub_end_hz=sub_hz,
            debris_count=debris_n,
            fire_cutoff_hz=fire_hz,
        )
        if snd is not None:
            sounds.append(snd)
    return sounds


def generate_preshake_sound(
    duration: float = 1.0,
    sample_rate: int = 44100,
    seed: int = 777,
    base_hz: float = 38.0,
) -> Optional[pygame.mixer.Sound]:
    """
    Sintetiza proceduralmente un sonido de vibración / retumbo sísmico creciente
    de `duration` segundos justo antes de la detonación (subgrave ascendente +
    trémolo de sobrecarga + micro-crujido final antes del estallido).
    """
    if not pygame.mixer.get_init() or duration <= 0.02:
        return None

    rng = np.random.default_rng(seed)
    # Pequeño solape de 60 ms al final para fundirse sin cortes con la explosión
    total_dur = duration + 0.06
    n_samples = int(sample_rate * total_dur)
    t = np.linspace(0.0, total_dur, n_samples, endpoint=False, dtype=np.float32)
    u = np.clip(t / max(duration, 1e-3), 0.0, 1.0)

    # Envolvente creciente suave al inicio y muy intensa al final
    ramp = (u ** 1.55) * (1.0 - np.exp(-t / 0.04))
    # Pequeño fade-out en los últimos 60 ms de solape
    tail_mask = np.where(t > duration, np.clip(1.0 - (t - duration) / 0.06, 0.0, 1.0), 1.0)
    env = ramp * tail_mask

    # 1. Retumbo sísmico estéreo filtrado en graves (28 – 165 Hz)
    rumble_l = _fft_filter(
        rng.standard_normal(n_samples).astype(np.float32),
        sample_rate,
        low_hz=28.0,
        high_hz=165.0,
    )
    rumble_r = _fft_filter(
        rng.standard_normal(n_samples).astype(np.float32),
        sample_rate,
        low_hz=28.0,
        high_hz=165.0,
    )
    r_scale = 1.0 / max(float(np.std(rumble_l)), 1e-5)
    # Modulación tipo vibración mecánica rápida (18 -> 34 Hz)
    trem_freq = 18.0 + 16.0 * u
    trem_phase = 2.0 * np.pi * np.cumsum(trem_freq) / sample_rate
    trem = 0.72 + 0.28 * np.sin(trem_phase)
    rumble_l = rumble_l * r_scale * env * trem * 0.65
    rumble_r = rumble_r * r_scale * env * trem * 0.65

    # 2. Tono subgrave ascendente de tensión / sobrecarga (base_hz -> base_hz + 58 Hz)
    sub_freq = base_hz + 58.0 * (u ** 1.8)
    sub_phase = 2.0 * np.pi * np.cumsum(sub_freq) / sample_rate
    sub_tone = (np.sin(sub_phase) + 0.35 * np.sin(2.0 * sub_phase)) * env * 0.55

    # 3. Micro-crujido de tensión en los últimos 220 ms (u > 0.78)
    crackle_l = np.zeros(n_samples, dtype=np.float32)
    crackle_r = np.zeros(n_samples, dtype=np.float32)
    for _ in range(14):
        ct = float(rng.uniform(max(0.0, duration - 0.24), max(0.02, duration - 0.01)))
        s_idx = int(ct * sample_rate)
        seg = int(rng.uniform(0.004, 0.014) * sample_rate)
        e_idx = min(s_idx + seg, n_samples)
        if e_idx - s_idx <= 4:
            continue
        burst = rng.standard_normal(e_idx - s_idx).astype(np.float32)
        b_env = np.exp(-np.linspace(0.0, 6.0, e_idx - s_idx, dtype=np.float32))
        pan = float(rng.uniform(0.2, 0.8))
        amp = float(rng.uniform(0.10, 0.28))
        crackle_l[s_idx:e_idx] += burst * b_env * amp * (1.0 - pan)
        crackle_r[s_idx:e_idx] += burst * b_env * amp * pan

    crackle_l = _fft_filter(crackle_l, sample_rate, low_hz=1200.0, high_hz=6500.0)
    crackle_r = _fft_filter(crackle_r, sample_rate, low_hz=1200.0, high_hz=6500.0)

    mix_l = np.tanh((rumble_l + sub_tone + crackle_l) * 1.15)
    mix_r = np.tanh((rumble_r + sub_tone + crackle_r) * 1.15)

    peak = max(float(np.max(np.abs(mix_l))), float(np.max(np.abs(mix_r))), 1e-6)
    # Algo más bajo que el boom principal (-3.5 dB) para que la explosión golpee mucho más fuerte
    norm = 0.66 / peak
    stereo = np.stack((mix_l * norm, mix_r * norm), axis=-1)
    pcm16 = np.ascontiguousarray(np.clip(stereo * 32767.0, -32767, 32767).astype(np.int16))

    return pygame.sndarray.make_sound(pcm16)


def generate_preshake_variants(
    base_duration: float = 1.0,
    sample_rate: int = 44100,
) -> List[Tuple[float, Optional[pygame.mixer.Sound]]]:
    """
    Pre-sintetiza 3 duraciones distintas de vibración previa (corta, media y larga)
    alrededor de `base_duration` para que el audio encaje siempre al milisegundo
    con la variación de ritmo elegida en cada disparo.
    """
    if base_duration <= 0.02:
        return []

    specs = (
        (max(0.45, round(base_duration * 0.62, 2)), 777, 44.0),   # Corta y tensa (~0.62 s)
        (round(base_duration, 2), 888, 38.0),                     # Media estándar (~1.00 s)
        (min(1.60, round(base_duration * 1.32, 2)), 999, 32.0),   # Larga y grave (~1.32 s)
    )
    variants: List[Tuple[float, Optional[pygame.mixer.Sound]]] = []
    for dur, seed, hz in specs:
        snd = generate_preshake_sound(duration=dur, sample_rate=sample_rate, seed=seed, base_hz=hz)
        variants.append((dur, snd))
    return variants


# ---------------------------------------------------------------------------
# Icono procedural discreto para la bandeja del sistema (pystray)
# ---------------------------------------------------------------------------

def generate_tray_icon(paused: bool = False, size: int = 64) -> Image.Image:
    """
    Genera un icono limpio y discreto (64x64 RGBA) para la bandeja de Windows:
      - Activo: círculo oscuro minimalista con pequeño núcleo naranja/ámbar.
      - Pausado: círculo gris apagado con barras de pausa.
    """
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = 4
    bg_color = (42, 44, 48, 255) if not paused else (56, 58, 62, 235)
    ring_color = (235, 118, 38, 255) if not paused else (140, 145, 152, 255)

    # Base circular discreta
    draw.ellipse((pad, pad, size - pad, size - pad), fill=bg_color, outline=ring_color, width=4)

    if paused:
        # Dos barras de pausa
        draw.rounded_rectangle((21, 19, 28, 45), radius=2, fill=(195, 200, 208, 255))
        draw.rounded_rectangle((36, 19, 43, 45), radius=2, fill=(195, 200, 208, 255))
    else:
        # Trébol minimalista estilizado (símbolo sutil de "Nuke")
        cx, cy = size // 2, size // 2
        r_outer = 18
        for start_deg in (30, 150, 270):
            draw.pieslice(
                (cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer),
                start=start_deg,
                end=start_deg + 60,
                fill=ring_color,
            )
        # Anillo separador y punto central
        draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill=bg_color)
        draw.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), fill=(255, 196, 92, 255))

    return img


def generate_mac_menubar_icon(paused: bool = False, size: int = 44) -> str:
    """
    Genera y guarda en caché un icono PNG monocromo (template image @2x) para
    la barra de menú de macOS (`rumps`), adaptándose automáticamente a modo claro/oscuro.
    """
    cache_dir = Path.home() / "Library" / "Caches" / "NukeIcons"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path = cache_dir / ("nuke_paused.png" if paused else "nuke_active.png")

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    ink = (0, 0, 0, 255)
    pad = 4
    draw.ellipse((pad, pad, size - pad, size - pad), outline=ink, width=3)

    if paused:
        draw.rounded_rectangle((14, 13, 19, 31), radius=1, fill=ink)
        draw.rounded_rectangle((25, 13, 30, 31), radius=1, fill=ink)
    else:
        cx, cy = size // 2, size // 2
        r_outer = 12
        for start_deg in (30, 150, 270):
            draw.pieslice(
                (cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer),
                start=start_deg,
                end=start_deg + 60,
                fill=ink,
            )
        draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=(0, 0, 0, 0))
        draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=ink)

    img.save(out_path, format="PNG")
    return str(out_path)
