#!/usr/bin/env python3
"""
PocketCam Scientific Astrophotography Processing Engine (Laptop-Side).

Consumes dumb-sensor RAW Bayer (.rawz / .dng / .tiff) or manual fallback (.jpg / .png)
frames streamed over USB from the smartphone and runs a full linear 32-bit float
observatory-grade pipeline:

  1. Radiometric Calibration: 4-phase dynamic black level subtraction, reusable
     Master Dark library subtraction, pre-demosaic Bayer cosmetic hot-pixel
     rejection, HAL LensShadingMap flat-field correction, unbiased edge-aware
     linear Bayer demosaicing.
  2. Lucky-Imaging Quality Grading: DoG star detection, sub-pixel centroiding,
     FWHM & eccentricity metrics, automated rejection of clouds, wind blur, dawn,
     and tracking trails, plus Overnight Best-Window selection.
  3. Astrometric Registration: Rotation/scale-invariant star-triangle asterisms
     indexed via scipy.spatial.cKDTree + RANSAC projective homography +
     least-squares sub-pixel refinement + Lanczos-3 resampling.
  4. Out-of-Core Stacking: Photometric scale/offset normalization + 256-row strip
     3-iteration Winsorized Kappa-Sigma Clipped quality-weighted stacking (< 2 GB RAM).
  5. City Light-Pollution Removal: Linear-space 16x12 star-masked grid + 2D
     Thin-Plate Spline (RBFInterpolator) skyglow dome subtraction.
  6. Color Calibration & Stretch: Camera CCM + photometric star-field WB,
     background-masked SCNR, empirical-PSF damped Richardson-Lucy deconvolution,
     Lupton color-preserving arcsinh stretch, and CIELAB chroma-only denoise.
  7. City-Clean 4K Timelapse & Star-Trails: Mini-burst sigma-stacking, Savitzky-Golay
     temporally smoothed linear ABE (zero flicker), optional Star-Trails composite,
     and NVIDIA NVENC / VAAPI / libx264 4K MP4 mastering.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import ctypes
import itertools
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import zlib
from collections import Counter
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
from PIL import Image, ImageFilter
from scipy import ndimage
from scipy.interpolate import RBFInterpolator
from scipy.signal import savgol_filter
from scipy.spatial import cKDTree
import tifffile

# OpenCV Bayer naming maps to the 2nd row/col; verified explicitly for all 4 CFAs.
CFA_TO_CV_EA = {
    "RGGB": getattr(cv2, "COLOR_BAYER_RGGB2RGB_EA", cv2.COLOR_BAYER_BG2RGB_EA),
    "GRBG": getattr(cv2, "COLOR_BAYER_GRBG2RGB_EA", cv2.COLOR_BAYER_GB2RGB_EA),
    "GBRG": getattr(cv2, "COLOR_BAYER_GBRG2RGB_EA", cv2.COLOR_BAYER_GR2RGB_EA),
    "BGGR": getattr(cv2, "COLOR_BAYER_BGGR2RGB_EA", cv2.COLOR_BAYER_RG2RGB_EA),
}

# Spatial (row_off, col_off) for each CFA in (R, Geven, Godd, B) order
CFA_PHASE_OFFSETS = {
    "RGGB": ((0, 0), (0, 1), (1, 0), (1, 1)),
    "GRBG": ((0, 1), (0, 0), (1, 1), (1, 0)),
    "GBRG": ((1, 0), (0, 0), (1, 1), (0, 1)),
    "BGGR": ((1, 1), (0, 1), (1, 0), (0, 0)),
}

CFA_TO_CODE = {"RGGB": 0, "GRBG": 1, "GBRG": 2, "BGGR": 3}
_MASK_UNSET = object()


class CudaAstroEngine:
    """Thread-safe wrapper around custom CUDA astro kernels (libpocketcam_cuda.so)."""

    def __init__(self, so_path: Path):
        self.lib = ctypes.CDLL(str(so_path))
        self.lock = threading.Lock()
        self._dark_key: Optional[tuple[int, int, int]] = None

        self.lib.pc_cuda_init.argtypes = [
            ctypes.c_char_p, ctypes.c_int,
            ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t),
        ]
        self.lib.pc_cuda_init.restype = ctypes.c_int

        self.lib.pc_cuda_mem_info.argtypes = [
            ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t),
        ]
        self.lib.pc_cuda_mem_info.restype = ctypes.c_int

        self.lib.pc_cuda_set_master_dark.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        self.lib.pc_cuda_set_master_dark.restype = ctypes.c_int

        self.lib.pc_cuda_calibrate_bayer.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_float, ctypes.c_void_p,
        ]
        self.lib.pc_cuda_calibrate_bayer.restype = ctypes.c_int

        self.lib.pc_cuda_winsorized_stack_strip.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_float,
            ctypes.c_void_p, ctypes.c_void_p,
        ]
        self.lib.pc_cuda_winsorized_stack_strip.restype = ctypes.c_int

        self.lib.pc_cuda_reset_trails.argtypes = []
        self.lib.pc_cuda_reset_trails.restype = ctypes.c_int

        self.lib.pc_cuda_postprocess_timelapse.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_float, ctypes.c_float, ctypes.c_float,
            ctypes.c_void_p, ctypes.c_int,
            ctypes.c_float, ctypes.c_float, ctypes.c_float,
            ctypes.c_float, ctypes.c_float,
            ctypes.c_float, ctypes.c_float,
            ctypes.c_float, ctypes.c_float, ctypes.c_float,
            ctypes.c_int, ctypes.c_void_p,
        ]
        self.lib.pc_cuda_postprocess_timelapse.restype = ctypes.c_int

        self.lib.pc_cuda_get_trails.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        self.lib.pc_cuda_get_trails.restype = ctypes.c_int

        name_buf = ctypes.create_string_buffer(256)
        fv, tv = ctypes.c_size_t(), ctypes.c_size_t()
        if self.lib.pc_cuda_init(name_buf, 256, ctypes.byref(fv), ctypes.byref(tv)) != 1:
            raise RuntimeError("CUDA device initialization failed")
        self.device_name = name_buf.value.decode("utf-8", errors="ignore") or "NVIDIA CUDA GPU"
        self.free_vram = int(fv.value)
        self.total_vram = int(tv.value)

    def mem_info(self) -> tuple[int, int]:
        fv, tv = ctypes.c_size_t(), ctypes.c_size_t()
        with self.lock:
            if self.lib.pc_cuda_mem_info(ctypes.byref(fv), ctypes.byref(tv)) == 1:
                return int(fv.value), int(tv.value)
        return self.free_vram, self.total_vram

    def _sync_dark_locked(self, master_dark: Optional[np.ndarray], h: int, w: int) -> None:
        if master_dark is None or master_dark.shape != (h, w):
            if self._dark_key is not None:
                self.lib.pc_cuda_set_master_dark(None, 0, 0)
                self._dark_key = None
            return
        key = (id(master_dark), h, w)
        if self._dark_key != key:
            md_c = np.ascontiguousarray(master_dark, dtype=np.float32)
            self.lib.pc_cuda_set_master_dark(md_c.ctypes.data, h, w)
            self._dark_key = key

    def calibrate_bayer(
        self,
        raw_u16: np.ndarray,
        cfa: str,
        bl4: list[float],
        white_level: float,
        lsm_dict: Optional[dict[str, Any]],
        master_dark: Optional[np.ndarray],
        sigma_thresh: float = 6.0,
    ) -> Optional[np.ndarray]:
        raw_c = np.ascontiguousarray(raw_u16, dtype=np.uint16)
        h, w = raw_c.shape
        cfa_code = CFA_TO_CODE.get(cfa.upper(), 2)
        bl_arr = np.asarray([float(bl4[i]) for i in range(4)], dtype=np.float32)

        lsm_ptr = None
        lsm_w, lsm_h = 0, 0
        lsm_arr = None
        if isinstance(lsm_dict, dict):
            try:
                lsm_w = int(lsm_dict["gridW"])
                lsm_h = int(lsm_dict["gridH"])
                lsm_arr = np.ascontiguousarray(lsm_dict["gains"], dtype=np.float32)
                if lsm_arr.size >= lsm_w * lsm_h * 4:
                    lsm_ptr = lsm_arr.ctypes.data
            except Exception:
                lsm_w, lsm_h, lsm_ptr = 0, 0, None

        out_rgb = np.empty((h, w, 3), dtype=np.float32)
        with self.lock:
            self._sync_dark_locked(master_dark, h, w)
            ok = self.lib.pc_cuda_calibrate_bayer(
                raw_c.ctypes.data, h, w, cfa_code,
                bl_arr.ctypes.data, ctypes.c_float(float(white_level)),
                lsm_ptr, lsm_w, lsm_h, ctypes.c_float(float(sigma_thresh)),
                out_rgb.ctypes.data,
            )
        return out_rgb if ok == 1 else None

    def winsorized_stack_strip(
        self,
        strip_fp16: np.ndarray,
        mask_u8: np.ndarray,
        weights: np.ndarray,
        scales: np.ndarray,
        offsets: np.ndarray,
        kappa: float,
    ) -> Optional[tuple[np.ndarray, np.ndarray]]:
        n, sh, w, _ = strip_fp16.shape
        s_u16 = np.ascontiguousarray(strip_fp16, dtype=np.float16).view(np.uint16)
        m_c = np.ascontiguousarray(mask_u8, dtype=np.uint8)
        w_c = np.ascontiguousarray(weights, dtype=np.float32)
        sc_c = np.ascontiguousarray(scales, dtype=np.float32)
        of_c = np.ascontiguousarray(offsets, dtype=np.float32)

        out_rgb = np.empty((sh, w, 3), dtype=np.float32)
        out_cov = np.empty((sh, w), dtype=np.int32)
        with self.lock:
            ok = self.lib.pc_cuda_winsorized_stack_strip(
                s_u16.ctypes.data, m_c.ctypes.data, n, sh, w,
                w_c.ctypes.data, sc_c.ctypes.data, of_c.ctypes.data,
                ctypes.c_float(float(kappa)),
                out_rgb.ctypes.data, out_cov.ctypes.data,
            )
        return (out_rgb, out_cov) if ok == 1 else None

    def reset_trails(self) -> None:
        with self.lock:
            self.lib.pc_cuda_reset_trails()

    def postprocess_timelapse(
        self,
        tl_lin: np.ndarray,
        bg_coarse: np.ndarray,
        dst_h: int,
        dst_w: int,
        ng3: tuple[float, float, float],
        ccm9: Optional[np.ndarray],
        sky3: tuple[float, float, float],
        wb_r: float,
        wb_b: float,
        y_med: float,
        y_sig: float,
        black_pt: float,
        beta: float,
        white_pt: float,
        update_trails: bool,
    ) -> Optional[np.ndarray]:
        tl_c = np.ascontiguousarray(tl_lin, dtype=np.float32)
        bg_c = np.ascontiguousarray(bg_coarse, dtype=np.float32)
        h, w, _ = tl_c.shape
        bg_h, bg_w, _ = bg_c.shape
        use_ccm = 1 if ccm9 is not None else 0
        ccm_c = np.ascontiguousarray(ccm9, dtype=np.float32) if ccm9 is not None else None
        out_4k = np.empty((dst_h, dst_w, 3), dtype=np.uint8)
        with self.lock:
            ok = self.lib.pc_cuda_postprocess_timelapse(
                tl_c.ctypes.data, bg_c.ctypes.data, bg_h, bg_w,
                h, w, dst_h, dst_w,
                ctypes.c_float(ng3[0]), ctypes.c_float(ng3[1]), ctypes.c_float(ng3[2]),
                ccm_c.ctypes.data if ccm_c is not None else None, use_ccm,
                ctypes.c_float(sky3[0]), ctypes.c_float(sky3[1]), ctypes.c_float(sky3[2]),
                ctypes.c_float(wb_r), ctypes.c_float(wb_b),
                ctypes.c_float(y_med), ctypes.c_float(y_sig),
                ctypes.c_float(black_pt), ctypes.c_float(beta), ctypes.c_float(white_pt),
                1 if update_trails else 0,
                out_4k.ctypes.data,
            )
        return out_4k if ok == 1 else None

    def get_trails(self, h: int, w: int) -> Optional[np.ndarray]:
        out = np.empty((h, w, 3), dtype=np.uint8)
        with self.lock:
            ok = self.lib.pc_cuda_get_trails(out.ctypes.data, h, w)
        return out if ok == 1 else None


_CUDA_ENGINE_LOCK = threading.Lock()
_CUDA_ENGINE: Optional[CudaAstroEngine] = None
_CUDA_PROBED = False


def get_cuda_engine() -> Optional[CudaAstroEngine]:
    global _CUDA_ENGINE, _CUDA_PROBED
    if _CUDA_PROBED:
        return _CUDA_ENGINE
    with _CUDA_ENGINE_LOCK:
        if _CUDA_PROBED:
            return _CUDA_ENGINE
        _CUDA_PROBED = True
        root = Path(__file__).resolve().parent.parent
        for cand in (root / "bin" / "libpocketcam_cuda.so", root / "dist" / "libpocketcam_cuda.so"):
            if cand.exists():
                try:
                    _CUDA_ENGINE = CudaAstroEngine(cand)
                    print(
                        f"[cuda] Active: {_CUDA_ENGINE.device_name} "
                        f"({_CUDA_ENGINE.free_vram / (1024 ** 2):.0f} MiB free VRAM)",
                        flush=True,
                    )
                    break
                except Exception as e:
                    print(f"[cuda] Disabled ({e}); using CPU/OpenCV fallback.", flush=True)
                    _CUDA_ENGINE = None
        return _CUDA_ENGINE


def get_system_free_ram_bytes() -> int:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                kb = int(line.split()[1])
                return kb * 1024
    except Exception:
        pass
    return 2 * (1024 ** 3)


def compute_dynamic_strip_rows(n_frames: int, w: int, h: int, cuda_engine: Optional[CudaAstroEngine]) -> int:
    free_ram = get_system_free_ram_bytes()
    ram_budget = int(0.20 * free_ram)
    if cuda_engine is not None:
        free_vram, _ = cuda_engine.mem_info()
        vram_budget = int(0.40 * free_vram)
        budget = min(ram_budget, vram_budget)
        bytes_per_row = max(1, n_frames * w * 7) # fp16 RGB (6B) + u8 mask (1B)
    else:
        budget = ram_budget
        bytes_per_row = max(1, n_frames * w * 40) # float32 staging + nanmedian temporaries
    rows = budget // bytes_per_row
    return int(max(16, min(64, rows, h)))


def emit_progress(pct: int, msg: str) -> None:
    print(f"PROGRESS {max(0, min(100, int(pct)))} {msg}", flush=True)


def select_hw_encoder() -> str:
    """Detect fastest available hardware H.264 encoder for 4K mastering."""
    candidates = [
        ("h264_nvenc", ["-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1", "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-"]),
        ("h264_vaapi", ["-vaapi_device", "/dev/dri/renderD128", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1", "-frames:v", "1", "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-f", "null", "-"]),
    ]
    for name, probe_args in candidates:
        try:
            res = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error"] + probe_args,
                                 capture_output=True, timeout=4.0)
            if res.returncode == 0:
                return name
        except Exception:
            pass
    return "libx264"


# ---------------------------------------------------------------------------
# Stage 1: Raw I/O & Radiometric Linear Bayer Calibration
# ---------------------------------------------------------------------------

def load_frame_meta(frame_path: Path, session_meta: dict[str, Any]) -> dict[str, Any]:
    json_path = frame_path.with_suffix(".json")
    meta = dict(session_meta)
    if json_path.exists():
        try:
            meta.update(json.loads(json_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    return meta


def load_raw_2d(frame_path: Path, meta: dict[str, Any]) -> np.ndarray:
    """Load 2D Bayer sensor image as float32 without calibration yet."""
    suf = frame_path.suffix.lower()
    if suf == ".rawz":
        w = int(meta["width"])
        h = int(meta["height"])
        raw_bytes = zlib.decompress(frame_path.read_bytes())
        return np.frombuffer(raw_bytes, dtype=np.uint16).reshape((h, w)).astype(np.float32)
    elif suf in (".dng", ".tif", ".tiff"):
        arr = tifffile.imread(str(frame_path))
        if arr.ndim == 2:
            return arr.astype(np.float32)
    raise ValueError(f"Unsupported 2D raw frame format: {frame_path}")


def srgb_to_linear(img: np.ndarray) -> np.ndarray:
    """Invert sRGB EOTF cleanly into linear float32 [0, 1]."""
    img = np.clip(img.astype(np.float32), 0.0, 1.0)
    return np.where(img <= 0.04045, img / 12.92, np.power((img + 0.055) / 1.055, 2.4)).astype(np.float32)


def linear_to_srgb(img: np.ndarray) -> np.ndarray:
    """Apply sRGB OETF to linear float32 [0, 1]."""
    img = np.clip(img.astype(np.float32), 0.0, 1.0)
    return np.where(img <= 0.0031308, img * 12.92, 1.055 * np.power(np.maximum(img, 0.0), 1.0 / 2.4) - 0.055).astype(np.float32)


def subtract_bayer_black_level(bayer: np.ndarray, meta: dict[str, Any]) -> np.ndarray:
    """Subtract 4-channel dynamic black level per 2x2 Bayer phase and normalize to whiteLevel."""
    wl = float(meta.get("whiteLevel", 1023))
    bl = meta.get("dynamicBlackLevel") or meta.get("blackLevelPattern") or [64.0, 64.0, 64.0, 64.0]
    if len(bl) < 4:
        bl = [float(bl[0])] * 4
    out = bayer.astype(np.float32, copy=True)
    idx = 0
    for r in (0, 1):
        for c in (0, 1):
            b_val = float(bl[idx])
            denom = max(1.0, wl - b_val)
            out[r::2, c::2] = (out[r::2, c::2] - b_val) / denom
            idx += 1
    return out


def remove_bayer_hot_pixels(bayer: np.ndarray, sigma_thresh: float = 6.0) -> np.ndarray:
    """
    Pre-demosaic statistical cosmetic hot/cold pixel filter.
    Evaluates each Bayer phase independently AND checks cross-color neighbor support
    so stuck sensor defects vanish completely without softening pinpoint star cores.
    """
    out = bayer.astype(np.float32, copy=True)
    # Luminance proxy from local 3x3 cross-channel average for star-core preservation
    cross_mean = cv2.blur(out, (3, 3))
    for r in (0, 1):
        for c in (0, 1):
            sub = out[r::2, c::2]
            med = ndimage.median_filter(sub, size=3)
            diff = sub - med
            mad = float(1.4826 * np.median(np.abs(diff[::2, ::2])))
            thresh = max(sigma_thresh * mad, 0.015)
            cross_sub = cross_mean[r::2, c::2] - med
            # Hot pixel if residual is extreme AND neighboring Bayer phases have < 25% of the spike
            outlier = (diff > thresh) & (cross_sub < 0.25 * diff)
            cold = diff < -thresh
            bad = outlier | cold
            if np.any(bad):
                sub[bad] = med[bad]
                out[r::2, c::2] = sub
    return out


def apply_lens_shading_bayer(bayer: np.ndarray, cfa: str, lsm: dict[str, Any]) -> np.ndarray:
    """Apply Camera2 HAL factory LensShadingMap flat-field correction per Bayer phase."""
    try:
        gw = int(lsm["gridW"])
        gh = int(lsm["gridH"])
        gains = np.asarray(lsm["gains"], dtype=np.float32).reshape((gh, gw, 4))
    except Exception:
        return bayer

    h, w = bayer.shape
    half_h, half_w = h // 2, w // 2
    offsets = CFA_PHASE_OFFSETS.get(cfa.upper(), CFA_PHASE_OFFSETS["GBRG"])
    out = bayer.astype(np.float32, copy=True)

    # Normalize relative to center gain of Green so global exposure scale stays consistent
    center_g = max(1e-3, float(0.5 * (gains[gh // 2, gw // 2, 1] + gains[gh // 2, gw // 2, 2])))
    for ch_idx, (ry, rx) in enumerate(offsets):
        plane = gains[:, :, ch_idx] / center_g
        gain_map = cv2.resize(plane, (half_w, half_h), interpolation=cv2.INTER_CUBIC)
        gain_map = np.clip(gain_map, 0.5, 4.0)
        sub_h = out[ry::2, rx::2].shape[0]
        sub_w = out[ry::2, rx::2].shape[1]
        out[ry::2, rx::2] *= gain_map[:sub_h, :sub_w]
    return out


def demosaic_bayer_linear(bayer: np.ndarray, cfa: str) -> np.ndarray:
    """
    Edge-aware linear demosaicing preserving unbiased zero-mean sky noise.
    Shifts by a small positive bias before uint16 cv2.cvtColor and subtracts it back.
    """
    cfa_u = cfa.upper()
    cv_code = CFA_TO_CV_EA.get(cfa_u, CFA_TO_CV_EA["GBRG"])

    bias = 0.05
    shifted = bayer.astype(np.float32) + bias
    peak = max(1.05, float(np.percentile(shifted, 99.99)))
    peak = max(peak, float(np.max(shifted)))

    u16 = np.clip(np.round((shifted / peak) * 65535.0), 0, 65535).astype(np.uint16)
    rgb_u16 = cv2.cvtColor(u16, cv_code)
    rgb_lin = (rgb_u16.astype(np.float32) / 65535.0) * peak - bias
    return rgb_lin


def winsorized_sigma_clip_stack(arr: np.ndarray, kappa: float = 2.5,
                                weights: Optional[np.ndarray] = None) -> np.ndarray:
    """
    3-iteration Winsorized Kappa-Sigma Clipped mean across axis=0.
    Ignores NaN elements cleanly.
    """
    if arr.shape[0] == 1:
        return np.nan_to_num(arr[0], nan=0.0)

    work = arr.astype(np.float32, copy=True)
    valid = ~np.isnan(work)
    med = np.nanmedian(work, axis=0)
    # Estimate robust sigma via 2 iterations of Winsorization
    w_tmp = work.copy()
    for _ in range(2):
        diff = w_tmp - med[None, ...]
        sig = 1.4826 * np.nanmedian(np.abs(diff), axis=0)
        sig = np.maximum(sig, 1e-6)
        lo = med - 1.5 * sig
        hi = med + 1.5 * sig
        w_tmp = np.where(valid, np.clip(w_tmp, lo[None, ...], hi[None, ...]), np.nan)
        med = np.nanmedian(w_tmp, axis=0)

    sig = 1.4826 * np.nanmedian(np.abs(w_tmp - med[None, ...]), axis=0)
    sig = np.maximum(sig, 1e-6)
    keep = valid & (np.abs(work - med[None, ...]) <= kappa * sig[None, ...])

    if weights is None:
        w = np.ones((work.shape[0],), dtype=np.float32)
    else:
        w = weights.astype(np.float32)

    w_broad = w.reshape((-1,) + (1,) * (work.ndim - 1)) * keep
    w_sum = np.sum(w_broad, axis=0)
    val_sum = np.sum(np.where(keep, work, 0.0) * w_broad, axis=0)

    fallback = np.nan_to_num(med, nan=0.0)
    out = np.where(w_sum > 1e-12, val_sum / np.maximum(w_sum, 1e-12), fallback)
    return out.astype(np.float32)


def get_dark_library_path(out_dir: Path, meta: dict[str, Any], shape: tuple[int, ...]) -> Path:
    lib_dir = out_dir / ".dark_library"
    lib_dir.mkdir(parents=True, exist_ok=True)
    dev = "".join(ch if ch.isalnum() else "_" for ch in str(meta.get("deviceModel", "phone")))
    iso = int(meta.get("iso", 1600))
    exp_ms = int(meta.get("exposureMs", round(float(meta.get("exposureNs", 6e9)) / 1e6)))
    dim_tag = "x".join(str(x) for x in shape)
    return lib_dir / f"{dev}_iso{iso}_exp{exp_ms}_{dim_tag}.npy"


def build_or_load_master_dark(dark_paths: list[Path], session_meta: dict[str, Any],
                              out_dir: Path, tier: int) -> Optional[np.ndarray]:
    if dark_paths:
        frames = []
        first_meta = load_frame_meta(dark_paths[0], session_meta)
        for dp in dark_paths[:30]:
            dm = load_frame_meta(dp, session_meta)
            try:
                if tier == 1:
                    raw2d = load_raw_2d(dp, dm)
                    frames.append(subtract_bayer_black_level(raw2d, dm))
                else:
                    bgr = cv2.imread(str(dp), cv2.IMREAD_COLOR)
                    if bgr is not None:
                        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
                        frames.append(srgb_to_linear(rgb))
            except Exception as e:
                print(f"[dark] Skipping {dp.name}: {e}", flush=True)
        if frames:
            master_dark = winsorized_sigma_clip_stack(np.stack(frames, axis=0), kappa=2.2)
            lib_file = get_dark_library_path(out_dir, first_meta, master_dark.shape)
            np.save(lib_file, master_dark.astype(np.float32))
            return master_dark

    # Try reusable Master Dark library match
    iso = int(session_meta.get("iso", 1600))
    exp_ms = int(session_meta.get("exposureMs", 6000))
    w = int(session_meta.get("width", 0))
    h = int(session_meta.get("height", 0))
    shape = (h, w) if tier == 1 else (h, w, 3)
    lib_file = get_dark_library_path(out_dir, session_meta, shape)
    if lib_file.exists():
        try:
            return np.load(lib_file).astype(np.float32)
        except Exception:
            pass
    return None


def calibrate_frame(frame_path: Path, session_meta: dict[str, Any],
                    master_dark: Optional[np.ndarray],
                    cuda_engine: Optional[CudaAstroEngine] = None) -> tuple[np.ndarray, dict[str, Any]]:
    """Produce calibrated 32-bit linear float RGB image [approx 0..1+] from raw or fallback file."""
    meta = load_frame_meta(frame_path, session_meta)
    tier = int(meta.get("tier", 1 if frame_path.suffix.lower() in (".rawz", ".dng", ".tif", ".tiff") else 2))

    if tier == 1:
        eng = cuda_engine if cuda_engine is not None else get_cuda_engine()
        cfa = str(meta.get("cfa", "GBRG")).upper()
        if eng is not None and frame_path.suffix.lower() == ".rawz":
            w = int(meta["width"])
            h = int(meta["height"])
            raw_bytes = zlib.decompress(frame_path.read_bytes())
            raw_u16 = np.frombuffer(raw_bytes, dtype=np.uint16).reshape((h, w))
            wl = float(meta.get("whiteLevel", 1023))
            bl = meta.get("dynamicBlackLevel") or meta.get("blackLevelPattern") or [64.0, 64.0, 64.0, 64.0]
            if len(bl) < 4:
                bl = [float(bl[0])] * 4
            lsm = meta.get("lensShadingMap") if isinstance(meta.get("lensShadingMap"), dict) else None
            rgb_gpu = eng.calibrate_bayer(raw_u16, cfa, bl, wl, lsm, master_dark, sigma_thresh=6.0)
            if rgb_gpu is not None:
                return rgb_gpu, meta

        raw2d = load_raw_2d(frame_path, meta)
        lin_bayer = subtract_bayer_black_level(raw2d, meta)
        if master_dark is not None and master_dark.shape == lin_bayer.shape:
            lin_bayer = lin_bayer - master_dark
        lin_bayer = remove_bayer_hot_pixels(lin_bayer)
        if isinstance(meta.get("lensShadingMap"), dict):
            lin_bayer = apply_lens_shading_bayer(lin_bayer, cfa, meta["lensShadingMap"])
        rgb_lin = demosaic_bayer_linear(lin_bayer, cfa)
        return rgb_lin, meta
    else:
        bgr = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
        if bgr is None:
            raise ValueError(f"Failed reading fallback image: {frame_path}")
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        rgb_lin = srgb_to_linear(rgb)
        if master_dark is not None and master_dark.shape == rgb_lin.shape:
            rgb_lin = np.maximum(rgb_lin - master_dark, -0.02)
        return rgb_lin, meta


# ---------------------------------------------------------------------------
# Stage 2: Star Detection & Lucky-Imaging Quality Grading
# ---------------------------------------------------------------------------

def compute_static_foreground_mask(
    light_paths: list[Path],
    session_meta: dict[str, Any],
    master_dark: Optional[np.ndarray],
    cuda_engine: Optional[CudaAstroEngine] = None,
) -> Optional[np.ndarray]:
    """
    Detect stationary bright/edged foreground obstructions (roofs, balconies, trees,
    streetlights) via temporal median across sampled frames so they never hijack star
    alignment, background modeling, or histogram stretch.
    Returns boolean mask (True = open sky, False = foreground) or None if whole frame is clear.
    """
    n = len(light_paths)
    if n < 4:
        return None

    eng = cuda_engine if cuda_engine is not None else get_cuda_engine()
    sample_idxs = sorted(set(np.linspace(0, n - 1, min(12, n), dtype=int).tolist()))
    lums = []
    full_h, full_w = 0, 0
    for idx in sample_idxs:
        rgb_lin, _ = calibrate_frame(light_paths[idx], session_meta, master_dark, cuda_engine=eng)
        full_h, full_w, _ = rgb_lin.shape
        Y = 0.2126 * rgb_lin[::4, ::4, 0] + 0.7152 * rgb_lin[::4, ::4, 1] + 0.0722 * rgb_lin[::4, ::4, 2]
        lums.append(Y.astype(np.float32))

    if len(lums) < 3 or full_h <= 0:
        return None

    med_4x = np.median(np.stack(lums, axis=0), axis=0)
    h4, w4 = med_4x.shape
    mid = med_4x[h4 // 4 : (3 * h4) // 4, :]
    s_med = float(np.median(mid))
    s_mad = max(1e-5, float(1.4826 * np.median(np.abs(mid - s_med))))

    gx = cv2.Sobel(med_4x, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(med_4x, cv2.CV_32F, 0, 1, ksize=3)
    grad = np.hypot(gx, gy)

    fg4 = (med_4x > s_med + max(4.5 * s_mad, 0.045)) | (grad > max(8.0 * s_mad, 0.03))
    if s_med > 0.015:
        # Mask dark silhouettes (trees, hills, walls, buildings) against glowing city night sky
        fg4 |= (med_4x < s_med - max(4.5 * s_mad, 0.015))
    fg4 = cv2.dilate(fg4.astype(np.uint8), np.ones((17, 17), dtype=np.uint8)) > 0

    # Sweep top/bottom horizontal and left/right vertical obstructions cleanly
    row_frac = np.mean(fg4, axis=1)
    top_band = np.nonzero(row_frac[: h4 // 3] > 0.35)[0]
    if len(top_band) > 0:
        fg4[: min(h4, int(top_band.max()) + 10), :] = True
    bot_offset = (2 * h4) // 3
    bot_band = np.nonzero(row_frac[bot_offset:] > 0.35)[0]
    if len(bot_band) > 0:
        fg4[max(0, bot_offset + int(bot_band.min()) - 10) :, :] = True

    col_frac = np.mean(fg4, axis=0)
    left_band = np.nonzero(col_frac[: w4 // 4] > 0.45)[0]
    if len(left_band) > 0:
        fg4[:, : min(w4, int(left_band.max()) + 10)] = True
    right_offset = (3 * w4) // 4
    right_band = np.nonzero(col_frac[right_offset:] > 0.45)[0]
    if len(right_band) > 0:
        fg4[:, max(0, right_offset + int(right_band.min()) - 10) :] = True

    if float(np.mean(fg4)) < 0.015:
        return None

    sky4 = (~fg4).astype(np.uint8)
    sky_mask = cv2.resize(sky4, (full_w, full_h), interpolation=cv2.INTER_NEAREST) > 0
    sky_frac = float(np.mean(sky_mask))
    if sky_frac < 0.25:
        return None
    print(f"[sky_mask] Auto-masked static foreground: {100.0 * (1.0 - sky_frac):.1f}% excluded", flush=True)
    return sky_mask


def detect_stars_and_metrics(rgb_lin: np.ndarray, max_stars: int = 120,
                             sky_mask: Optional[np.ndarray] = None) -> dict[str, Any]:
    """
    Detect pinpoint stars via Difference-of-Gaussians on linear luminance,
    extract sub-pixel intensity-weighted centroids, FWHM, and eccentricity.
    """
    Y = (0.2126 * rgb_lin[:, :, 0] + 0.7152 * rgb_lin[:, :, 1] + 0.0722 * rgb_lin[:, :, 2]).astype(np.float32)
    h, w = Y.shape

    sub = Y[::2, ::2]
    if sky_mask is not None and sky_mask.shape == Y.shape:
        sub_m = sky_mask[::2, ::2]
        sub_vals = sub[sub_m] if np.any(sub_m) else sub.ravel()
    else:
        sub_m = None
        sub_vals = sub.ravel()
    bg_med = float(np.median(sub_vals))
    bg_sigma = max(1e-6, float(1.4826 * np.median(np.abs(sub_vals - bg_med))))

    g1 = cv2.GaussianBlur(Y, (0, 0), 1.3)
    g2 = cv2.GaussianBlur(Y, (0, 0), 4.0)
    dog = g1 - g2

    dog_sub = dog[::2, ::2]
    dog_vals = dog_sub[sub_m] if (sub_m is not None and np.any(sub_m)) else dog_sub.ravel()
    dog_med = float(np.median(dog_vals))
    dog_mad = max(1e-6, float(1.4826 * np.median(np.abs(dog_vals - dog_med))))
    thresh = max(4.2 * dog_mad, 3.0 * bg_sigma, 1e-4)

    # Suppress saturated cores, static foreground & edges
    local_max = cv2.dilate(dog, np.ones((9, 9), dtype=np.float32))
    max_y = float(np.max(Y[sky_mask])) if (sky_mask is not None and np.any(sky_mask)) else float(np.max(Y))
    mask = (dog == local_max) & (dog > (dog_med + thresh)) & (Y < 0.96 * max(1.0, max_y))
    if sky_mask is not None and sky_mask.shape == Y.shape:
        mask &= sky_mask
    mask[:16, :] = False
    mask[-16:, :] = False
    mask[:, :16] = False
    mask[:, -16:] = False

    ys, xs = np.nonzero(mask)
    if len(ys) == 0:
        return {
            "stars": np.zeros((0, 3), dtype=np.float32),
            "star_count": 0,
            "median_fwhm": 99.0,
            "median_ecc": 1.0,
            "bg_med": bg_med,
            "bg_sigma": bg_sigma,
            "quality_weight": 0.0,
        }

    peaks = dog[ys, xs]
    order = np.argsort(peaks)[::-1][: max_stars * 2]
    ys = ys[order]
    xs = xs[order]

    stars = []
    fwhms = []
    eccs = []
    rad = 6
    grid = np.arange(-rad, rad + 1, dtype=np.float32)
    gx, gy = np.meshgrid(grid, grid)

    for y0, x0 in zip(ys, xs):
        patch = Y[y0 - rad : y0 + rad + 1, x0 - rad : x0 + rad + 1]
        # Ring perimeter median as local sky background
        perim = np.concatenate([patch[0, :], patch[-1, :], patch[1:-1, 0], patch[1:-1, -1]])
        local_bg = float(np.median(perim))
        sig_patch = np.maximum(patch - local_bg, 0.0)
        flux = float(np.sum(sig_patch))
        if flux <= 0.0:
            continue

        # Weight within inner core slightly for clean centroid & second moments
        dx = float(np.sum(gx * sig_patch) / flux)
        dy = float(np.sum(gy * sig_patch) / flux)
        if abs(dx) > 3.2 or abs(dy) > 3.2:
            continue

        mxx = float(np.sum(((gx - dx) ** 2) * sig_patch) / flux)
        myy = float(np.sum(((gy - dy) ** 2) * sig_patch) / flux)
        mxy = float(np.sum((gx - dx) * (gy - dy) * sig_patch) / flux)

        tr = mxx + myy
        if tr <= 0.05:
            continue
        fwhm = 2.35482 * math.sqrt(0.5 * tr)
        if fwhm < 1.0 or fwhm > 18.0:
            continue

        det_term = math.sqrt(max(0.0, (mxx - myy) ** 2 + 4.0 * (mxy ** 2)))
        lam1 = max(1e-6, 0.5 * (tr + det_term))
        lam2 = max(1e-6, 0.5 * (tr - det_term))
        ecc = math.sqrt(max(0.0, 1.0 - lam2 / lam1))

        stars.append((x0 + dx, y0 + dy, flux))
        fwhms.append(fwhm)
        eccs.append(ecc)
        if len(stars) >= max_stars:
            break

    star_arr = np.asarray(stars, dtype=np.float32) if stars else np.zeros((0, 3), dtype=np.float32)
    med_fwhm = float(np.median(fwhms)) if fwhms else 99.0
    med_ecc = float(np.median(eccs)) if eccs else 1.0
    cnt = len(stars)
    weight = float(cnt) / ((max(bg_sigma, 1e-5) ** 2) * (max(med_fwhm, 1.0) ** 2)) if cnt >= 1 else 0.0

    return {
        "stars": star_arr,
        "star_count": cnt,
        "median_fwhm": med_fwhm,
        "median_ecc": med_ecc,
        "bg_med": bg_med,
        "bg_sigma": bg_sigma,
        "quality_weight": weight,
    }


def grade_and_filter_frames(metrics_list: list[dict[str, Any]], mode: str = "photo") -> tuple[list[int], list[dict[str, Any]]]:
    """
    Automatically reject cloud-covered, wind-shaken, trailed, and dawn/headlight frames.
    In 'overnight' mode, selects the clearest 60-minute contiguous sky window for photo stacking.
    """
    n = len(metrics_list)
    if n == 0:
        return [], []

    counts = np.array([m["star_count"] for m in metrics_list], dtype=np.float32)
    fwhms = np.array([m["median_fwhm"] for m in metrics_list], dtype=np.float32)
    eccs = np.array([m["median_ecc"] for m in metrics_list], dtype=np.float32)
    bgs = np.array([m["bg_med"] for m in metrics_list], dtype=np.float32)

    has_stars = counts >= 1
    valid_fwhms = fwhms[has_stars]
    valid_eccs = eccs[has_stars]
    p85_stars = float(np.percentile(counts, 85)) if n >= 3 else float(np.max(counts))
    min_stars = max(1, int(round(0.40 * p85_stars))) if p85_stars < 10.0 else max(4, int(round(0.40 * p85_stars)))
    p25_fwhm = float(np.percentile(valid_fwhms, 25)) if len(valid_fwhms) > 0 else float(np.median(fwhms))
    p25_ecc = float(np.percentile(valid_eccs, 25)) if len(valid_eccs) > 0 else 0.85
    max_ecc_gate = min(0.94, max(0.82, p25_ecc + 0.14))
    med_bg = float(np.median(bgs))
    mad_bg = float(1.4826 * np.median(np.abs(bgs - med_bg)))

    kept_indices = []
    decisions = []
    for idx, m in enumerate(metrics_list):
        reasons = []
        if m["star_count"] < min_stars:
            reasons.append("clouds_or_low_stars")
        if m["median_fwhm"] > max(7.5, 1.50 * p25_fwhm):
            reasons.append("wind_blur")
        if m["median_ecc"] > max_ecc_gate and m["star_count"] > 0:
            reasons.append("star_trailing")
        if m["bg_med"] > med_bg + max(4.0 * mad_bg, 0.08):
            reasons.append("dawn_or_glare_surge")

        keep = len(reasons) == 0
        decisions.append({
            "index": idx,
            "keep": keep,
            "reasons": reasons,
            "star_count": int(m["star_count"]),
            "fwhm": round(float(m["median_fwhm"]), 3),
            "ecc": round(float(m["median_ecc"]), 3),
            "bg_med": round(float(m["bg_med"]), 5),
            "weight": round(float(m["quality_weight"]), 4),
        })
        if keep:
            kept_indices.append(idx)

    # Failsafe: if strict thresholds kept < 2 frames on a noisy session, keep top 50% by weight
    if len(kept_indices) < min(2, n):
        ranked = sorted(range(n), key=lambda i: metrics_list[i]["quality_weight"], reverse=True)
        kept_indices = sorted(ranked[: max(1, (n + 1) // 2)])

    # Overnight Dual Mode best contiguous 60-minute sky window selector
    if mode == "overnight" and len(kept_indices) > 10:
        ts_sec = [float(metrics_list[i].get("timestampNs", i * 10e9)) / 1e9 for i in kept_indices]
        span_sec = ts_sec[-1] - ts_sec[0]
        if span_sec > 75.0 * 60.0:
            win_sec = 60.0 * 60.0
            best_sum = -1.0
            best_window = kept_indices
            for start_pos, idx0 in enumerate(kept_indices):
                t0 = ts_sec[start_pos]
                sub_win = []
                w_sum = 0.0
                for pos in range(start_pos, len(kept_indices)):
                    if ts_sec[pos] - t0 > win_sec:
                        break
                    ki = kept_indices[pos]
                    sub_win.append(ki)
                    w_sum += metrics_list[ki]["quality_weight"]
                if len(sub_win) >= 4 and w_sum > best_sum:
                    best_sum = w_sum
                    best_window = sub_win
            kept_indices = best_window

        if len(kept_indices) > 120:
            top_set = set(sorted(kept_indices, key=lambda i: metrics_list[i]["quality_weight"], reverse=True)[:120])
            kept_indices = [i for i in kept_indices if i in top_set]

    return kept_indices, decisions


# ---------------------------------------------------------------------------
# Stage 3: Geometric Star-Triangle Asterism Registration + Homography
# ---------------------------------------------------------------------------

def build_triangle_descriptors(stars_xy: np.ndarray, k_stars: int = 60, n_nbrs: int = 10,
                               max_tris: int = 1600) -> tuple[np.ndarray, list[tuple[int, int, int]]]:
    """
    Build similarity-invariant triangle descriptors (b/a, c/a, chirality) from local
    star triplets. Returns descriptor matrix (M, 3) and vertex indices [(i, j, k)].
    """
    pts = stars_xy[:k_stars, :2]
    n = len(pts)
    if n < 3:
        return np.zeros((0, 3), dtype=np.float32), []

    tree = cKDTree(pts)
    k_q = min(n, n_nbrs + 1)
    _, nbr_mat = tree.query(pts, k=k_q)

    seen = set()
    descs = []
    tris = []

    for i in range(n):
        nbrs = [int(x) for x in nbr_mat[i] if x != i]
        for a_idx, b_idx in itertools.combinations(nbrs, 2):
            tri_key = tuple(sorted((i, a_idx, b_idx)))
            if tri_key in seen:
                continue
            seen.add(tri_key)

            ia, ib, ic = tri_key
            pa, pb, pc = pts[ia], pts[ib], pts[ic]
            dab = float(np.hypot(pb[0] - pa[0], pb[1] - pa[1]))
            dbc = float(np.hypot(pc[0] - pb[0], pc[1] - pb[1]))
            dca = float(np.hypot(pa[0] - pc[0], pa[1] - pc[1]))

            # Order vertices deterministically opposite sorted side lengths: longest >= mid >= shortest
            sides = [(dbc, ia), (dca, ib), (dab, ic)]
            sides.sort(key=lambda t: t[0], reverse=True)
            s_max, v0 = sides[0]
            s_mid, v1 = sides[1]
            s_min, v2 = sides[2]

            if s_min < 14.0 or s_max < 25.0 or (s_mid / s_max) > 0.985 or (s_min / s_mid) > 0.985:
                continue

            p0, p1, p2 = pts[v0], pts[v1], pts[v2]
            cross = (p1[0] - p0[0]) * (p2[1] - p0[1]) - (p1[1] - p0[1]) * (p2[0] - p0[0])
            chirality = 1.0 if cross >= 0.0 else -1.0

            descs.append((s_mid / s_max, s_min / s_max, chirality * 0.5))
            tris.append((v0, v1, v2))
            if len(tris) >= max_tris:
                return np.asarray(descs, dtype=np.float32), tris

    if not descs:
        return np.zeros((0, 3), dtype=np.float32), []
    return np.asarray(descs, dtype=np.float32), tris


def _align_low_star_fallback(ref_stars: np.ndarray, tgt_stars: np.ndarray,
                             max_shift: float = 650.0) -> tuple[Optional[np.ndarray], float, int]:
    """Rigid/translation fallback when heavy city haze leaves only 1-5 bright sky stars."""
    n_ref = len(ref_stars)
    n_tgt = len(tgt_stars)
    if n_ref < 1 or n_tgt < 1:
        return None, 99.0, 0

    ref_k = ref_stars[:15]
    tgt_k = tgt_stars[:15]

    cands = []
    for ti in range(len(tgt_k)):
        tx, ty, tf = float(tgt_k[ti, 0]), float(tgt_k[ti, 1]), float(tgt_k[ti, 2])
        for ri in range(len(ref_k)):
            rx, ry, rf = float(ref_k[ri, 0]), float(ref_k[ri, 1]), float(ref_k[ri, 2])
            if rf <= 0 or tf <= 0:
                continue
            ratio = tf / rf
            if ratio < 0.20 or ratio > 5.0:
                continue
            dx, dy = rx - tx, ry - ty
            dist = math.hypot(dx, dy)
            if dist <= max_shift:
                cands.append((ti, ri, dx, dy, abs(math.log(ratio)), dist))

    if not cands:
        return None, 99.0, 0

    best_cluster: list[tuple[int, int, float, float, float, float]] = []
    for c0 in cands:
        cluster = []
        used_t = set()
        used_r = set()
        # Sort matches closest to candidate shift vector
        sorted_c = sorted(cands, key=lambda c: (math.hypot(c[2] - c0[2], c[3] - c0[3]), c[4]))
        for c in sorted_c:
            if c[0] in used_t or c[1] in used_r:
                continue
            if math.hypot(c[2] - c0[2], c[3] - c0[3]) <= 8.0:
                used_t.add(c[0])
                used_r.add(c[1])
                cluster.append(c)
        if len(cluster) > len(best_cluster):
            best_cluster = cluster

    if not best_cluster:
        c0 = min(cands, key=lambda c: (c[4], c[5]))
        H = np.array([[1.0, 0.0, c0[2]], [0.0, 1.0, c0[3]], [0.0, 0.0, 1.0]], dtype=np.float64)
        return H, 0.5, 1

    if len(best_cluster) >= 3:
        src = np.asarray([tgt_k[c[0], :2] for c in best_cluster], dtype=np.float32)
        dst = np.asarray([ref_k[c[1], :2] for c in best_cluster], dtype=np.float32)
        M, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.LMEDS)
        if M is not None:
            sc = math.hypot(float(M[0, 0]), float(M[0, 1]))
            if 0.96 <= sc <= 1.04:
                H = np.vstack([M, [0.0, 0.0, 1.0]]).astype(np.float64)
                proj = cv2.perspectiveTransform(src.reshape(-1, 1, 2), H).reshape(-1, 2)
                rms = float(np.sqrt(np.mean(np.sum((proj - dst) ** 2, axis=1))))
                return H, rms, len(best_cluster)

    if len(best_cluster) == 2:
        p0, p1 = tgt_k[best_cluster[0][0], :2], tgt_k[best_cluster[1][0], :2]
        q0, q1 = ref_k[best_cluster[0][1], :2], ref_k[best_cluster[1][1], :2]
        vp = p1 - p0
        vq = q1 - q0
        lp = float(np.hypot(vp[0], vp[1]))
        lq = float(np.hypot(vq[0], vq[1]))
        if lp > 20.0 and abs(lp - lq) <= 6.0:
            ang = math.atan2(float(vq[1]), float(vq[0])) - math.atan2(float(vp[1]), float(vp[0]))
            ca, sa = math.cos(ang), math.sin(ang)
            pm = 0.5 * (p0 + p1)
            qm = 0.5 * (q0 + q1)
            tx = float(qm[0]) - (ca * float(pm[0]) - sa * float(pm[1]))
            ty = float(qm[1]) - (sa * float(pm[0]) + ca * float(pm[1]))
            H = np.array([[ca, -sa, tx], [sa, ca, ty], [0.0, 0.0, 1.0]], dtype=np.float64)
            src = np.vstack([p0, p1]).astype(np.float32)
            dst = np.vstack([q0, q1]).astype(np.float32)
            proj = cv2.perspectiveTransform(src.reshape(-1, 1, 2), H).reshape(-1, 2)
            rms = float(np.sqrt(np.mean(np.sum((proj - dst) ** 2, axis=1))))
            return H, rms, 2

    dx_m = float(np.median([c[2] for c in best_cluster]))
    dy_m = float(np.median([c[3] for c in best_cluster]))
    H = np.array([[1.0, 0.0, dx_m], [0.0, 1.0, dy_m], [0.0, 0.0, 1.0]], dtype=np.float64)
    return H, 0.5, 1


def align_star_fields(ref_stars: np.ndarray, tgt_stars: np.ndarray) -> tuple[Optional[np.ndarray], float, int]:
    """
    Match star-triangle asterisms via cKDTree, fit RANSAC projective homography,
    and refine via least-squares on all matched inlier centroids. Falls back to
    rigid/translation tracking when city haze leaves only 1-5 stars.
    Maps tgt_xy -> ref_xy. Returns (H_3x3, rms_px, n_inliers).
    """
    if len(ref_stars) >= 4 and len(tgt_stars) >= 4:
        ref_desc, ref_tris = build_triangle_descriptors(ref_stars)
        tgt_desc, tgt_tris = build_triangle_descriptors(tgt_stars)
        if len(ref_desc) >= 2 and len(tgt_desc) >= 2:
            tree = cKDTree(ref_desc)
            dists, idxs = tree.query(tgt_desc, k=1, distance_upper_bound=0.022)

            votes: Counter[tuple[int, int]] = Counter()
            for t_i, (d, r_i) in enumerate(zip(dists, idxs)):
                if not np.isfinite(d) or r_i >= len(ref_tris):
                    continue
                tv0, tv1, tv2 = tgt_tris[t_i]
                rv0, rv1, rv2 = ref_tris[r_i]
                votes[(tv0, rv0)] += 1
                votes[(tv1, rv1)] += 1
                votes[(tv2, rv2)] += 1

            if votes:
                used_tgt = set()
                used_ref = set()
                src_pts = []
                dst_pts = []
                for (ti, ri), cnt in votes.most_common(120):
                    if cnt < 2 and len(src_pts) >= 12:
                        break
                    if ti in used_tgt or ri in used_ref:
                        continue
                    used_tgt.add(ti)
                    used_ref.add(ri)
                    src_pts.append(tgt_stars[ti, :2])
                    dst_pts.append(ref_stars[ri, :2])

                if len(src_pts) >= 4:
                    src_arr = np.asarray(src_pts, dtype=np.float32)
                    dst_arr = np.asarray(dst_pts, dtype=np.float32)

                    if len(src_arr) >= 6:
                        H, mask = cv2.findHomography(src_arr, dst_arr, cv2.RANSAC, 2.8)
                    else:
                        M, mask = cv2.estimateAffinePartial2D(src_arr, dst_arr, method=cv2.RANSAC, ransacReprojThreshold=2.8)
                        H = np.vstack([M, [0.0, 0.0, 1.0]]) if M is not None else None

                    if H is not None and mask is not None:
                        inl = mask.ravel().astype(bool)
                        n_inl = int(np.sum(inl))
                        if n_inl >= 4:
                            tgt_xy = tgt_stars[:, :2]
                            ref_xy = ref_stars[:, :2]
                            proj = cv2.perspectiveTransform(tgt_xy.reshape(-1, 1, 2), H).reshape(-1, 2)
                            ref_tree = cKDTree(ref_xy)
                            d2, r2 = ref_tree.query(proj, k=1, distance_upper_bound=2.5)
                            valid_pairs = np.isfinite(d2)
                            if int(np.sum(valid_pairs)) >= 6:
                                src_ref = tgt_xy[valid_pairs]
                                dst_ref = ref_xy[r2[valid_pairs]]
                                H2, _ = cv2.findHomography(src_ref, dst_ref, 0)
                                if H2 is not None:
                                    H = H2
                                    proj2 = cv2.perspectiveTransform(src_ref.reshape(-1, 1, 2), H).reshape(-1, 2)
                                    errs = np.linalg.norm(proj2 - dst_ref, axis=1)
                                    keep2 = errs <= max(1.5, float(np.median(errs) * 2.5))
                                    if int(np.sum(keep2)) >= 6:
                                        H3, _ = cv2.findHomography(src_ref[keep2], dst_ref[keep2], 0)
                                        if H3 is not None:
                                            H = H3
                                            proj3 = cv2.perspectiveTransform(src_ref[keep2].reshape(-1, 1, 2), H).reshape(-1, 2)
                                            rms = float(np.sqrt(np.mean(np.sum((proj3 - dst_ref[keep2]) ** 2, axis=1))))
                                            return H.astype(np.float64), rms, int(np.sum(keep2))
                                    rms = float(np.sqrt(np.mean(errs ** 2)))
                                    return H.astype(np.float64), rms, int(np.sum(valid_pairs))

                            proj_in = cv2.perspectiveTransform(src_arr[inl].reshape(-1, 1, 2), H).reshape(-1, 2)
                            rms = float(np.sqrt(np.mean(np.sum((proj_in - dst_arr[inl]) ** 2, axis=1))))
                            return H.astype(np.float64), rms, n_inl

    return _align_low_star_fallback(ref_stars, tgt_stars)


# ---------------------------------------------------------------------------
# Stage 4: Out-of-Core Photometric Normalization & Winsorized Stacking
# ---------------------------------------------------------------------------

def compute_overlap_photometry(ref_rgb: np.ndarray, tgt_rgb: np.ndarray, mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Match target per-channel median & MAD sky scale cleanly to reference."""
    sub_m = mask[::4, ::4] > 0
    if int(np.sum(sub_m)) < 200:
        return np.ones(3, dtype=np.float32), np.zeros(3, dtype=np.float32)

    r_sub = ref_rgb[::4, ::4, :][sub_m]
    t_sub = tgt_rgb[::4, ::4, :][sub_m]
    scales = np.ones(3, dtype=np.float32)
    offsets = np.zeros(3, dtype=np.float32)
    for c in range(3):
        mr = float(np.median(r_sub[:, c]))
        mt = float(np.median(t_sub[:, c]))
        sr = max(1e-6, float(1.4826 * np.median(np.abs(r_sub[:, c] - mr))))
        st = max(1e-6, float(1.4826 * np.median(np.abs(t_sub[:, c] - mt))))
        sc = float(np.clip(sr / st, 0.35, 3.0))
        scales[c] = sc
        offsets[c] = mr - sc * mt
    return scales, offsets


def stack_aligned_out_of_core(
    aligned_paths: list[tuple[Path, Path]],
    weights: list[float],
    scales: list[np.ndarray],
    offsets: list[np.ndarray],
    shape_hw: tuple[int, int],
    kappa: float = 2.5,
    strip_rows: Optional[int] = None,
    cuda_engine: Optional[CudaAstroEngine] = None,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Stack N aligned frames in dynamically sized horizontal strips (CUDA GPU when available,
    zero-swap CPU fallback otherwise).
    """
    h, w = shape_hw
    n = len(aligned_paths)
    eng = cuda_engine if cuda_engine is not None else get_cuda_engine()
    if strip_rows is None:
        strip_rows = compute_dynamic_strip_rows(n, w, h, eng)

    w_arr = np.asarray(weights, dtype=np.float32)
    w_arr = w_arr / max(1e-6, float(np.mean(w_arr)))
    scales_mat = np.asarray(scales, dtype=np.float32).reshape((n, 3))
    offsets_mat = np.asarray(offsets, dtype=np.float32).reshape((n, 3))

    img_mmaps = [np.load(str(ip), mmap_mode="r") for ip, _ in aligned_paths]
    msk_mmaps = [np.load(str(mp), mmap_mode="r") for _, mp in aligned_paths]

    stacked = np.zeros((h, w, 3), dtype=np.float32)
    coverage = np.zeros((h, w), dtype=np.int32)
    use_cuda = (eng is not None and n <= 256)
    total_strips = (h + strip_rows - 1) // strip_rows

    for strip_idx, y0 in enumerate(range(0, h, strip_rows), 1):
        y1 = min(h, y0 + strip_rows)
        sh = y1 - y0
        pct = 70 + int(11.0 * strip_idx / max(1, total_strips))
        emit_progress(pct, f"Stacking strip {strip_idx}/{total_strips} ({'CUDA GPU' if use_cuda else 'CPU'})...")

        if use_cuda:
            strip_fp16 = np.empty((n, sh, w, 3), dtype=np.float16)
            mask_u8 = np.empty((n, sh, w), dtype=np.uint8)
            for i in range(n):
                mask_u8[i] = (msk_mmaps[i][y0:y1, :] > 0)
                strip_fp16[i] = img_mmaps[i][y0:y1, :, :]
            res = eng.winsorized_stack_strip(strip_fp16, mask_u8, w_arr, scales_mat, offsets_mat, kappa)
            if res is not None:
                stacked[y0:y1, :, :], coverage[y0:y1, :] = res
                continue

        buf = np.empty((n, sh, w, 3), dtype=np.float32)
        valid_mask = np.empty((n, sh, w), dtype=bool)

        for i in range(n):
            m_slice = msk_mmaps[i][y0:y1, :] > 0
            valid_mask[i] = m_slice
            tile = np.asarray(img_mmaps[i][y0:y1, :, :], dtype=np.float32)
            tile = tile * scales[i].reshape(1, 1, 3) + offsets[i].reshape(1, 1, 3)
            buf[i] = np.where(m_slice[:, :, None], tile, np.nan)

        coverage[y0:y1, :] = np.sum(valid_mask, axis=0)
        stacked[y0:y1, :, :] = winsorized_sigma_clip_stack(buf, kappa=kappa, weights=w_arr)

    return stacked, coverage


def crop_high_coverage_core(img: np.ndarray, coverage: np.ndarray, min_cov: int,
                            sky_mask: Optional[np.ndarray] = None) -> tuple[np.ndarray, Optional[np.ndarray]]:
    valid = coverage >= max(1, min_cov)
    if sky_mask is not None and sky_mask.shape == valid.shape:
        comb = valid & sky_mask
        if int(np.sum(comb)) >= 10000:
            valid = comb
    ys, xs = np.nonzero(valid)
    if len(ys) < 100:
        return img, sky_mask
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    # Ensure even dimensions for downstream video/mosaic ops
    if (y1 - y0) % 2 == 1 and y1 > y0 + 2:
        y1 -= 1
    if (x1 - x0) % 2 == 1 and x1 > x0 + 2:
        x1 -= 1
    cropped_mask = sky_mask[y0:y1, x0:x1] if (sky_mask is not None and sky_mask.shape[:2] == img.shape[:2]) else None
    return img[y0:y1, x0:x1, :], cropped_mask


# ---------------------------------------------------------------------------
# Stage 5: Linear-Space 2D City Light-Pollution Background Extraction (ABE)
# ---------------------------------------------------------------------------

def fit_city_background_grid(rgb_lin: np.ndarray, grid_nx: int = 16, grid_ny: int = 12,
                             sky_mask: Optional[np.ndarray] = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Sample local sky background per box using iterative +2.0 sigma upper clipping,
    automatically rejecting bright nebula/Milky Way boxes and masked foreground cells.
    Returns (pts_yx_norm, vals_rgb, box_grid_rgb).
    """
    h, w, _ = rgb_lin.shape
    xs_edges = np.linspace(0, w, grid_nx + 1, dtype=int)
    ys_edges = np.linspace(0, h, grid_ny + 1, dtype=int)

    grid_vals = np.zeros((grid_ny, grid_nx, 3), dtype=np.float32)
    pts = []
    vals = []
    has_mask = sky_mask is not None and sky_mask.shape == (h, w)

    for gy in range(grid_ny):
        y0, y1 = ys_edges[gy], ys_edges[gy + 1]
        for gx in range(grid_nx):
            x0, x1 = xs_edges[gx], xs_edges[gx + 1]
            cell_2d = rgb_lin[y0:y1:2, x0:x1:2, :]
            if has_mask:
                m_cell = sky_mask[y0:y1:2, x0:x1:2]
                if float(np.mean(m_cell)) < 0.50:
                    continue
                cell = cell_2d[m_cell]
            else:
                cell = cell_2d.reshape(-1, 3)
            if len(cell) < 16:
                continue
            cell_bg = np.zeros(3, dtype=np.float32)
            for c in range(3):
                v = cell[:, c]
                for _ in range(3):
                    med = float(np.median(v))
                    mad = max(1e-6, float(1.4826 * np.median(np.abs(v - med))))
                    kept = v[v <= med + 2.0 * mad]
                    if len(kept) < max(12, len(v) // 8):
                        break
                    v = kept
                cell_bg[c] = float(np.median(v))
            grid_vals[gy, gx] = cell_bg
            pts.append(((y0 + y1) * 0.5 / h, (x0 + x1) * 0.5 / w))
            vals.append(cell_bg)

    if len(pts) < 12:
        return fit_city_background_grid(rgb_lin, grid_nx=grid_nx, grid_ny=grid_ny, sky_mask=None)

    pts_arr = np.asarray(pts, dtype=np.float32)
    vals_arr = np.asarray(vals, dtype=np.float32)

    # Protect bright Milky Way core / nebula structures: discard grid cells > global med + 3.0*MAD
    lum = 0.2126 * vals_arr[:, 0] + 0.7152 * vals_arr[:, 1] + 0.0722 * vals_arr[:, 2]
    l_med = float(np.median(lum))
    l_mad = max(1e-6, float(1.4826 * np.median(np.abs(lum - l_med))))
    keep = lum <= l_med + 3.0 * l_mad
    if int(np.sum(keep)) >= min(16, len(pts_arr) // 2):
        pts_arr = pts_arr[keep]
        vals_arr = vals_arr[keep]

    return pts_arr, vals_arr, grid_vals


def evaluate_tps_coarse(pts_arr: np.ndarray, vals_arr: np.ndarray, h: int, w: int,
                        smoothing: float = 0.08) -> np.ndarray:
    """Evaluate 2D Thin-Plate Spline background dome on a compact coarse grid."""
    gh_eval = max(32, h // 12)
    gw_eval = max(32, w // 12)
    gy = np.linspace(0.0, 1.0, gh_eval, dtype=np.float32)
    gx = np.linspace(0.0, 1.0, gw_eval, dtype=np.float32)
    yy, xx = np.meshgrid(gy, gx, indexing="ij")
    query = np.stack([yy.ravel(), xx.ravel()], axis=1)

    bg_coarse = np.zeros((gh_eval, gw_eval, 3), dtype=np.float32)
    for c in range(3):
        rbf = RBFInterpolator(pts_arr, vals_arr[:, c], kernel="thin_plate_spline", degree=1, smoothing=smoothing)
        bg_coarse[:, :, c] = rbf(query).reshape((gh_eval, gw_eval))
    return bg_coarse


def evaluate_tps_background(pts_arr: np.ndarray, vals_arr: np.ndarray, h: int, w: int,
                            smoothing: float = 0.08) -> np.ndarray:
    """Evaluate 2D Thin-Plate Spline background dome on a fast coarse grid & bicubic-upsample."""
    bg_coarse = evaluate_tps_coarse(pts_arr, vals_arr, h, w, smoothing=smoothing)
    return cv2.resize(bg_coarse, (w, h), interpolation=cv2.INTER_CUBIC).astype(np.float32)


def _extract_color_matrices(meta: dict[str, Any]) -> tuple[tuple[float, float, float], Optional[np.ndarray]]:
    """Extract validated (ng_r, ng_g, ng_b) gains and row-normalized 3x3 CCM from Camera2 metadata."""
    ng3 = (1.0, 1.0, 1.0)
    neutral = meta.get("asShotNeutral")
    if isinstance(neutral, (list, tuple)) and len(neutral) >= 3:
        try:
            r_n, g_n, b_n = float(neutral[0]), float(neutral[1]), float(neutral[2])
            if 0.1 < r_n < 4.0 and 0.1 < g_n < 4.0 and 0.1 < b_n < 4.0:
                ng3 = (g_n / r_n, 1.0, g_n / b_n)
        except Exception:
            pass

    ccm_mat: Optional[np.ndarray] = None
    ccm = meta.get("colorCorrectionTransform")
    if isinstance(ccm, (list, tuple)) and len(ccm) == 9:
        try:
            M = np.asarray(ccm, dtype=np.float32).reshape((3, 3))
            if abs(float(np.linalg.det(M))) > 0.15 and np.max(np.abs(M)) < 6.0:
                row_sums = np.sum(M, axis=1, keepdims=True)
                if np.all(np.abs(row_sums) > 0.2):
                    ccm_mat = (M / row_sums).astype(np.float32)
        except Exception:
            pass
    return ng3, ccm_mat


def extract_city_background(rgb_lin: np.ndarray, pedestal: float = 0.0015,
                            sky_mask: Optional[np.ndarray] = None) -> tuple[np.ndarray, np.ndarray]:
    """Remove 2D additive city light-pollution dome cleanly in linear photon space."""
    h, w, _ = rgb_lin.shape
    pts, vals, _ = fit_city_background_grid(rgb_lin, sky_mask=sky_mask)
    bg_model = evaluate_tps_background(pts, vals, h, w)
    cleaned = np.maximum(rgb_lin - bg_model + pedestal, 0.0).astype(np.float32)
    return cleaned, bg_model


# ---------------------------------------------------------------------------
# Stage 6: Color Calibration, PSF Deconvolution, Lupton asinh Stretch & Denoise
# ---------------------------------------------------------------------------

def photometric_color_calibration(rgb_lin: np.ndarray, meta: dict[str, Any],
                                  sky_mask: Optional[np.ndarray] = None) -> np.ndarray:
    """
    Apply sensor white-balance / CCM transform if valid, neutralize sky background,
    balance gains using unsaturated stars, and apply background-masked SCNR.
    """
    out = rgb_lin.astype(np.float32, copy=True)

    # Apply HAL asShotNeutral gains & Camera2 CCM
    ng3, ccm_mat = _extract_color_matrices(meta)
    if ng3 != (1.0, 1.0, 1.0):
        out *= np.asarray(ng3, dtype=np.float32).reshape(1, 1, 3)
    if ccm_mat is not None:
        out = np.maximum(out @ ccm_mat.T, 0.0)

    # Sky background neutralization (equalize RGB sky floor while preserving bright signals)
    pedestal = 0.0015
    sub = out[::2, ::2, :]
    if sky_mask is not None and sky_mask.shape == out.shape[:2]:
        m_sub = sky_mask[::2, ::2]
        bg_rgb = np.median(sub[m_sub], axis=0) if np.any(m_sub) else np.median(sub, axis=(0, 1))
    else:
        bg_rgb = np.median(sub, axis=(0, 1))
    out = np.maximum(out - bg_rgb.reshape(1, 1, 3) + pedestal, 0.0)

    # Star-field photometric white balance from mid-bright unsaturated stars
    info = detect_stars_and_metrics(out, max_stars=80, sky_mask=sky_mask)
    stars = info["stars"]
    if len(stars) >= 8:
        ratios_r = []
        ratios_b = []
        h, w, _ = out.shape
        for x, y, _ in stars:
            ix, iy = int(round(x)), int(round(y))
            if 3 <= ix < w - 3 and 3 <= iy < h - 3:
                patch = out[iy - 2 : iy + 3, ix - 2 : ix + 3, :] - pedestal
                s_rgb = np.maximum(np.mean(patch, axis=(0, 1)), 0.0)
                if s_rgb[1] > 0.01 and np.max(s_rgb) < 0.8:
                    ratios_r.append(float(s_rgb[0] / s_rgb[1]))
                    ratios_b.append(float(s_rgb[2] / s_rgb[1]))
        if len(ratios_r) >= 5:
            gr = float(np.clip(1.0 / max(0.3, np.median(ratios_r)), 0.72, 1.38))
            gb = float(np.clip(1.0 / max(0.3, np.median(ratios_b)), 0.72, 1.38))
            out[:, :, 0] = np.maximum((out[:, :, 0] - pedestal) * gr + pedestal, 0.0)
            out[:, :, 2] = np.maximum((out[:, :, 2] - pedestal) * gb + pedestal, 0.0)

    # Background-masked SCNR (removes residual green shot noise in dark sky without altering stars)
    Y = 0.2126 * out[:, :, 0] + 0.7152 * out[:, :, 1] + 0.0722 * out[:, :, 2]
    y_sub = Y[::2, ::2]
    y_vals = y_sub[sky_mask[::2, ::2]] if (sky_mask is not None and sky_mask.shape == Y.shape and np.any(sky_mask[::2, ::2])) else y_sub.ravel()
    y_med = float(np.median(y_vals))
    y_sig = max(1e-6, float(1.4826 * np.median(np.abs(y_vals - y_med))))
    bg_weight = np.exp(-np.maximum(0.0, Y - y_med) / (3.0 * y_sig)).astype(np.float32)
    scnr_g = np.minimum(out[:, :, 1], 0.5 * (out[:, :, 0] + out[:, :, 2]))
    out[:, :, 1] = out[:, :, 1] * (1.0 - 0.75 * bg_weight) + scnr_g * (0.75 * bg_weight)
    return out.astype(np.float32)


def extract_empirical_psf(rgb_lin: np.ndarray, size: int = 15,
                          sky_mask: Optional[np.ndarray] = None) -> Optional[np.ndarray]:
    """Measure true optical PSF kernel directly by median-stacking isolated stars."""
    info = detect_stars_and_metrics(rgb_lin, max_stars=40, sky_mask=sky_mask)
    stars = info["stars"]
    if len(stars) < 4:
        return None
    Y = 0.2126 * rgb_lin[:, :, 0] + 0.7152 * rgb_lin[:, :, 1] + 0.0722 * rgb_lin[:, :, 2]
    h, w = Y.shape
    r = size // 2
    cutouts = []
    for x, y, _ in stars:
        ix, iy = int(round(x)), int(round(y))
        if r + 2 <= ix < w - r - 2 and r + 2 <= iy < h - r - 2:
            patch = Y[iy - r : iy + r + 1, ix - r : ix + r + 1].copy()
            perim = np.concatenate([patch[0, :], patch[-1, :], patch[:, 0], patch[:, -1]])
            patch = np.maximum(patch - float(np.median(perim)), 0.0)
            s = float(np.sum(patch))
            if s > 1e-4:
                cutouts.append(patch / s)
        if len(cutouts) >= 24:
            break
    if not cutouts:
        return None
    psf = np.median(np.stack(cutouts, axis=0), axis=0)
    psf = np.maximum(psf, 0.0)
    psf_sum = float(np.sum(psf))
    if psf_sum <= 1e-6:
        return None
    return (psf / psf_sum).astype(np.float32)


def richardson_lucy_masked(rgb_lin: np.ndarray, psf: np.ndarray, iterations: int = 5) -> np.ndarray:
    """Apply subtle noise-protected Richardson-Lucy deconvolution strictly to high-SNR stars."""
    Y = (0.2126 * rgb_lin[:, :, 0] + 0.7152 * rgb_lin[:, :, 1] + 0.0722 * rgb_lin[:, :, 2]).astype(np.float32)
    y_med = float(np.median(Y[::2, ::2]))
    y_sig = max(1e-6, float(1.4826 * np.median(np.abs(Y[::2, ::2] - y_med))))
    snr = np.maximum(0.0, (Y - y_med) / y_sig)
    detail_mask = np.clip((snr - 4.5) / 6.0, 0.0, 0.75).astype(np.float32)
    if float(np.max(detail_mask)) < 0.05:
        return rgb_lin

    y_pos = np.maximum(Y, 1e-6)
    est = y_pos.copy()
    psf_flip = psf[::-1, ::-1].copy()

    for _ in range(iterations):
        conv = np.maximum(cv2.filter2D(est, -1, psf, borderType=cv2.BORDER_REFLECT), 1e-6)
        rel_blur = y_pos / conv
        est = est * cv2.filter2D(rel_blur, -1, psf_flip, borderType=cv2.BORDER_REFLECT)

    y_sharp = Y * (1.0 - detail_mask) + est * detail_mask
    ratio = np.clip(y_sharp / np.maximum(Y, 1e-6), 0.7, 1.8)
    return (rgb_lin * ratio[:, :, None]).astype(np.float32)


def lupton_asinh_stretch(rgb_lin: np.ndarray, black_point: Optional[float] = None,
                        beta: Optional[float] = None, white_point: Optional[float] = None,
                        sky_mask: Optional[np.ndarray] = None) -> tuple[np.ndarray, dict[str, float]]:
    """
    Color-preserving astronomical Lupton arcsinh stretch followed by sRGB encoding.
    Preserves exact star & nebula RGB chromaticity instead of washing cores white.
    """
    Y = 0.2126 * rgb_lin[:, :, 0] + 0.7152 * rgb_lin[:, :, 1] + 0.0722 * rgb_lin[:, :, 2]
    sub = Y[::2, ::2]
    sub_vals = sub[sky_mask[::2, ::2]] if (sky_mask is not None and sky_mask.shape == Y.shape and np.any(sky_mask[::2, ::2])) else sub.ravel()
    med = float(np.median(sub_vals))
    sig = max(1e-6, float(1.4826 * np.median(np.abs(sub_vals - med))))

    if black_point is None:
        black_point = max(0.0, med - 0.55 * sig)
    if white_point is None:
        p999 = float(np.percentile(sub_vals, 99.95))
        white_point = max(black_point + 0.06, p999 - black_point)
    if beta is None:
        span = max(sig * 65.0, 0.005)
        beta = float(np.clip(4.5 / span, 6.0, 95.0))

    rgb_sub = np.maximum(rgb_lin - black_point, 0.0)
    I = 0.2126 * rgb_sub[:, :, 0] + 0.7152 * rgb_sub[:, :, 1] + 0.0722 * rgb_sub[:, :, 2]
    norm_denom = max(1e-6, math.asinh(beta * white_point))
    I_stretch = np.arcsinh(beta * I) / norm_denom

    ratio = I_stretch / np.maximum(I, 1e-7)
    rgb_stretched = rgb_sub * ratio[:, :, None]

    # Soft highlight rolloff if a single channel slightly exceeds 1.0 (preserves hue gracefully)
    max_ch = np.max(rgb_stretched, axis=2)
    over = max_ch > 1.0
    if np.any(over):
        # Compress saturation smoothly toward stretched luminance only on clipped highlights
        rgb_stretched = np.where(over[:, :, None], rgb_stretched / np.maximum(max_ch[:, :, None], 1.0), rgb_stretched)

    srgb = linear_to_srgb(np.clip(rgb_stretched, 0.0, 1.0))
    return srgb, {"black_point": float(black_point), "beta": float(beta), "white_point": float(white_point)}


def lab_chroma_denoise(srgb: np.ndarray) -> np.ndarray:
    """Gentle bilateral smoothing strictly on CIELAB a* and b* chroma channels (star-sharpness untouched)."""
    u8 = np.clip(np.round(srgb * 255.0), 0, 255).astype(np.uint8)
    lab = cv2.cvtColor(u8, cv2.COLOR_RGB2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    a_dn = cv2.bilateralFilter(a_ch, d=7, sigmaColor=16, sigmaSpace=9)
    b_dn = cv2.bilateralFilter(b_ch, d=7, sigmaColor=16, sigmaSpace=9)
    merged = cv2.merge([l_ch, a_dn, b_dn])
    rgb_dn = cv2.cvtColor(merged, cv2.COLOR_LAB2RGB)
    return rgb_dn.astype(np.float32) / 255.0


# ---------------------------------------------------------------------------
# Stage 7: End-to-End Photo & City-Clean 4K Timelapse Orchestrators
# ---------------------------------------------------------------------------

def run_deep_sky_photo(
    light_paths: list[Path],
    dark_paths: list[Path],
    session_meta: dict[str, Any],
    out_dir: Path,
    work_dir: Path,
    session_id: str,
    mode: str = "photo",
    psf_sharpen: bool = True,
    sky_mask: Any = _MASK_UNSET,
) -> dict[str, Any]:
    """Execute full scientific Deep-Sky stacking pipeline on selected light frames."""
    t_start = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    aligned_dir = work_dir / "aligned"
    shutil.rmtree(aligned_dir, ignore_errors=True)
    aligned_dir.mkdir(parents=True, exist_ok=True)

    tier = int(session_meta.get("tier", 1))
    cuda_engine = get_cuda_engine()
    emit_progress(5, f"Building calibration master dark ({len(dark_paths)} dark frames)...")
    master_dark = build_or_load_master_dark(dark_paths, session_meta, out_dir, tier)
    if sky_mask is _MASK_UNSET:
        sky_mask = compute_static_foreground_mask(light_paths, session_meta, master_dark, cuda_engine=cuda_engine)

    n_total = len(light_paths)
    max_workers = min(6, os.cpu_count() or 4)
    graded_cache: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}

    def _grade_one(idx: int) -> tuple[int, dict[str, Any], dict[str, Any]]:
        rgb_lin, fm = calibrate_frame(light_paths[idx], session_meta, master_dark, cuda_engine=cuda_engine)
        m = detect_stars_and_metrics(rgb_lin, sky_mask=sky_mask)
        m["timestampNs"] = fm.get("timestampNs", idx * 10_000_000_000)
        m["exposureNs"] = fm.get("exposureNs", session_meta.get("exposureMs", 6000) * 1_000_000)
        return idx, m, fm

    # Fast coarse scan on huge overnight sessions (>400 frames) to isolate the clearest 60-min window without 250 GB disk bloat
    eval_indices = list(range(n_total))
    if n_total > 400 and mode == "overnight":
        step = max(2, n_total // 250)
        coarse_idxs = list(range(0, n_total, step))
        emit_progress(8, f"Fast sky-quality survey ({len(coarse_idxs)} samples across {n_total} frames)...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for done_c, (gi, m, fm) in enumerate(pool.map(_grade_one, coarse_idxs), 1):
                graded_cache[gi] = (m, fm)
                if done_c % 20 == 0 or done_c == len(coarse_idxs):
                    pct = 8 + int(12.0 * done_c / len(coarse_idxs))
                    emit_progress(pct, f"Sky survey {done_c}/{len(coarse_idxs)} samples...")

        coarse_kept, _ = grade_and_filter_frames([graded_cache[i][0] for i in coarse_idxs], mode="overnight")
        if coarse_kept:
            sel_ts = [float(graded_cache[coarse_idxs[k]][0]["timestampNs"]) for k in coarse_kept]
            t_lo = min(sel_ts) - 120.0 * 1e9
            t_hi = max(sel_ts) + 120.0 * 1e9
            win_idxs = []
            for idx, lp in enumerate(light_paths):
                fm_fast = graded_cache[idx][1] if idx in graded_cache else load_frame_meta(lp, session_meta)
                ts_val = float(fm_fast.get("timestampNs", idx * 10_000_000_000))
                if t_lo <= ts_val <= t_hi:
                    win_idxs.append(idx)
            if len(win_idxs) >= 12:
                eval_indices = win_idxs[:500]
            else:
                lo_i = coarse_idxs[min(coarse_kept)]
                hi_i = coarse_idxs[max(coarse_kept)]
                eval_indices = list(range(max(0, lo_i - step), min(n_total, hi_i + step + 1)))[:500]

    remaining_to_grade = [i for i in eval_indices if i not in graded_cache]
    if remaining_to_grade:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for done_i, (gi, m, fm) in enumerate(pool.map(_grade_one, remaining_to_grade), 1):
                graded_cache[gi] = (m, fm)
                if done_i % 10 == 0 or done_i == len(remaining_to_grade):
                    pct = 20 + int(18.0 * done_i / max(1, len(remaining_to_grade)))
                    emit_progress(pct, f"Grading sky frames {done_i}/{len(remaining_to_grade)}...")

    metrics_map: dict[int, dict[str, Any]] = {i: graded_cache[i][0] for i in eval_indices}
    metas_map: dict[int, dict[str, Any]] = {i: graded_cache[i][1] for i in eval_indices}
    eval_metrics = [metrics_map[i] for i in eval_indices]

    kept_local, local_decisions = grade_and_filter_frames(eval_metrics, mode=mode)
    kept_idxs = [eval_indices[k] for k in kept_local]
    decision_by_orig: dict[int, dict[str, Any]] = {}
    for k_loc, dec in enumerate(local_decisions):
        orig_i = eval_indices[k_loc]
        d_copy = dict(dec)
        d_copy["index"] = orig_i
        decision_by_orig[orig_i] = d_copy

    emit_progress(40, f"Quality grader selected {len(kept_idxs)} sharpest frames from {n_total} captured...")

    # Choose best frame near the temporal midpoint (preferring highest sky star count) as reference
    mid_lo = len(kept_idxs) // 3
    mid_hi = max(mid_lo + 1, (2 * len(kept_idxs)) // 3 + 1)
    ref_candidates = kept_idxs[mid_lo:mid_hi]
    ref_idx = max(ref_candidates, key=lambda i: (metrics_map[i]["star_count"], metrics_map[i]["quality_weight"]))

    ref_rgb, _ = calibrate_frame(light_paths[ref_idx], session_meta, master_dark, cuda_engine=cuda_engine)
    h, w, _ = ref_rgb.shape
    ref_stars = metrics_map[ref_idx]["stars"]
    max_rms = 2.4 if metrics_map[ref_idx]["median_fwhm"] > 4.2 else 1.5
    min_req_inliers = 1 if len(ref_stars) < 6 else 4

    def _align_and_save(ki: int):
        tgt_rgb = ref_rgb if ki == ref_idx else calibrate_frame(light_paths[ki], session_meta, master_dark, cuda_engine=cuda_engine)[0]
        if ki == ref_idx:
            warped = tgt_rgb
            mask = np.ones((h, w), dtype=np.uint8)
            rms = 0.0
        else:
            H, rms, n_inl = align_star_fields(ref_stars, metrics_map[ki]["stars"])
            if H is None or rms > max_rms or n_inl < min_req_inliers:
                return ki, False, rms, None
            warped = cv2.warpPerspective(
                tgt_rgb, H, (w, h),
                flags=cv2.INTER_LANCZOS4,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=(0.0, 0.0, 0.0),
            )
            # Suppress negative Lanczos ringing below the read-noise envelope
            warped = np.maximum(warped, -0.02).astype(np.float32)
            mask = cv2.warpPerspective(
                np.ones((h, w), dtype=np.uint8), H, (w, h),
                flags=cv2.INTER_NEAREST,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=0,
            )

        sc, off = compute_overlap_photometry(ref_rgb, warped, mask)
        ap_img = aligned_dir / f"aln_{ki:06d}.npy"
        ap_msk = aligned_dir / f"msk_{ki:06d}.npy"
        np.save(ap_img, warped.astype(np.float16))
        np.save(ap_msk, mask)
        return ki, True, rms, (ap_img, ap_msk, sc, off)

    aligned_pairs = []
    aligned_weights = []
    aligned_scales = []
    aligned_offsets = []
    reg_rms_list = []
    kept_exp_ns = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, max_workers)) as pool:
        for step_i, (ki, ok, rms, res_tup) in enumerate(pool.map(_align_and_save, kept_idxs), 1):
            pct = 42 + int(24.0 * step_i / max(1, len(kept_idxs)))
            emit_progress(pct, f"Astrometric star-triangle alignment {step_i}/{len(kept_idxs)}...")
            if not ok or res_tup is None:
                if ki in decision_by_orig:
                    decision_by_orig[ki]["keep"] = False
                    decision_by_orig[ki]["reasons"].append(f"align_failed_rms_{rms:.2f}")
                continue
            if ki != ref_idx:
                reg_rms_list.append(rms)
            ap_img, ap_msk, sc, off = res_tup
            aligned_pairs.append((ap_img, ap_msk))
            aligned_weights.append(max(1e-4, metrics_map[ki]["quality_weight"]))
            aligned_scales.append(sc)
            aligned_offsets.append(off)
            kept_exp_ns += int(metrics_map[ki].get("exposureNs", 0))

    if not aligned_pairs:
        mask = np.ones((h, w), dtype=np.uint8)
        ap_img = aligned_dir / f"aln_{ref_idx:06d}.npy"
        ap_msk = aligned_dir / f"msk_{ref_idx:06d}.npy"
        np.save(ap_img, ref_rgb.astype(np.float16))
        np.save(ap_msk, mask)
        aligned_pairs.append((ap_img, ap_msk))
        aligned_weights.append(max(1e-4, metrics_map[ref_idx]["quality_weight"]))
        aligned_scales.append(np.ones(3, dtype=np.float32))
        aligned_offsets.append(np.zeros(3, dtype=np.float32))
        kept_exp_ns += int(metrics_map[ref_idx].get("exposureNs", 0))

    emit_progress(70, f"Winsorized Kappa-Sigma stacking {len(aligned_pairs)} registered frames...")
    stacked, coverage = stack_aligned_out_of_core(
        aligned_pairs, aligned_weights, aligned_scales, aligned_offsets, (h, w),
        kappa=2.5, cuda_engine=cuda_engine,
    )
    min_cov = max(1, int(math.floor(0.45 * len(aligned_pairs))))
    stacked, sky_mask_crop = crop_high_coverage_core(stacked, coverage, min_cov, sky_mask=sky_mask)

    emit_progress(82, "Removing 2D city light-pollution skyglow dome in linear space...")
    clean_lin, bg_dome = extract_city_background(stacked, sky_mask=sky_mask_crop)
    bg_dome_mean = [round(float(x), 6) for x in np.mean(bg_dome, axis=(0, 1))]

    emit_progress(88, "Photometric star-field white balance & SCNR...")
    cal_lin = photometric_color_calibration(clean_lin, metas_map[ref_idx], sky_mask=sky_mask_crop)

    if psf_sharpen:
        psf = extract_empirical_psf(cal_lin, sky_mask=sky_mask_crop)
        if psf is not None:
            emit_progress(91, "Applying masked empirical-PSF Richardson-Lucy deconvolution...")
            cal_lin = richardson_lucy_masked(cal_lin, psf, iterations=5)

    # Measure SNR & FWHM on final calibrated linear master
    final_metrics = detect_stars_and_metrics(cal_lin, sky_mask=sky_mask_crop)
    single_sigma = max(1e-6, float(metrics_map[ref_idx]["bg_sigma"]))
    final_sigma = max(1e-6, float(final_metrics["bg_sigma"]))
    snr_gain = single_sigma / final_sigma
    grade_decisions = [decision_by_orig[k] for k in sorted(decision_by_orig.keys())]

    # Save 32-bit Linear Master TIFF (before non-linear stretch)
    lin_tiff_path = out_dir / f"PocketCam_Astro_{session_id}_linear.tiff"
    tifffile.imwrite(str(lin_tiff_path), cal_lin.astype(np.float32))

    emit_progress(95, "Lupton arcsinh color stretch & CIELAB chroma denoise...")
    srgb_stretched, stretch_params = lupton_asinh_stretch(cal_lin, sky_mask=sky_mask_crop)
    srgb_final = lab_chroma_denoise(srgb_stretched)

    # Save 16-bit lossless PNG (RGB -> BGR uint16) & high-quality JPG
    png16_path = out_dir / f"PocketCam_Astro_{session_id}_16bit.png"
    u16_bgr = cv2.cvtColor(np.clip(np.round(srgb_stretched * 65535.0), 0, 65535).astype(np.uint16), cv2.COLOR_RGB2BGR)
    cv2.imwrite(str(png16_path), u16_bgr)

    jpg_path = out_dir / f"PocketCam_Astro_{session_id}_final.jpg"
    u8_rgb = np.clip(np.round(srgb_final * 255.0), 0, 255).astype(np.uint8)
    Image.fromarray(u8_rgb, mode="RGB").save(str(jpg_path), quality=97, subsampling=0)

    report = {
        "sessionId": session_id,
        "mode": mode,
        "tier": tier,
        "framesCaptured": n_total,
        "framesDark": len(dark_paths),
        "framesStacked": len(aligned_pairs),
        "totalIntegrationSec": round(kept_exp_ns / 1e9, 2),
        "referenceFrameIndex": int(ref_idx),
        "alignmentRmsPx": round(float(np.mean(reg_rms_list)) if reg_rms_list else 0.0, 4),
        "medianFwhmPx": round(float(final_metrics["median_fwhm"]), 3),
        "skyNoiseSingle": round(single_sigma, 6),
        "skyNoiseStacked": round(final_sigma, 6),
        "measuredSnrGain": round(float(snr_gain), 3),
        "skyglowDomeRemovedMean": bg_dome_mean,
        "stretchParams": stretch_params,
        "processingTimeSec": round(time.time() - t_start, 2),
        "outputs": {
            "png16": str(png16_path),
            "jpg": str(jpg_path),
            "linearTiff": str(lin_tiff_path),
        },
        "frameDecisions": grade_decisions,
    }
    report_path = out_dir / f"PocketCam_Astro_{session_id}_report.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["outputs"]["report"] = str(report_path)

    shutil.rmtree(aligned_dir, ignore_errors=True)
    return report


def run_timelapse_and_trails(
    light_paths: list[Path],
    dark_paths: list[Path],
    session_meta: dict[str, Any],
    out_dir: Path,
    session_id: str,
    star_trails: bool = True,
    sky_mask: Any = _MASK_UNSET,
    write_video: bool = True,
) -> dict[str, Any]:
    """
    City-Clean 4K Night-Sky Timelapse & cumulative Star-Trails generator.
    Groups mini-bursts cleanly, excludes static foreground obstructions when present,
    performs linear 2D city glow extraction with temporal EMA smoothing, rejects sudden
    glare surges from Star-Trails, and encodes via h264_nvenc / h264_vaapi / libx264.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    tier = int(session_meta.get("tier", 1))
    cuda_engine = get_cuda_engine()
    if cuda_engine is not None:
        cuda_engine.reset_trails()
    master_dark = build_or_load_master_dark(dark_paths, session_meta, out_dir, tier)
    if sky_mask is _MASK_UNSET:
        sky_mask = compute_static_foreground_mask(light_paths, session_meta, master_dark, cuda_engine=cuda_engine)

    # Group frames by burstGroup (or sequential burstSize chunks)
    burst_size = max(1, int(session_meta.get("burstSize", 1)))
    groups: list[list[Path]] = []
    cur_grp: list[Path] = []
    cur_gid = None
    for lp in light_paths:
        fm = load_frame_meta(lp, session_meta)
        gid = fm.get("burstGroup")
        if gid is not None and burst_size > 1:
            if cur_gid is None or gid == cur_gid:
                cur_gid = gid
                cur_grp.append(lp)
            else:
                groups.append(cur_grp)
                cur_grp = [lp]
                cur_gid = gid
        else:
            cur_grp.append(lp)
            if len(cur_grp) >= burst_size:
                groups.append(cur_grp)
                cur_grp = []
    if cur_grp:
        groups.append(cur_grp)

    n_tl = len(groups)
    max_workers = min(6, os.cpu_count() or 4)
    emit_progress(10, f"Surveying {n_tl} timelapse bursts for flicker-free exposure scaling...")

    def _calibrate_burst(g_paths: list[Path]) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
        burst_arrs = []
        last_fm = session_meta
        for p in g_paths:
            rgb_lin, fm = calibrate_frame(p, session_meta, master_dark, cuda_engine=cuda_engine)
            burst_arrs.append(rgb_lin)
            last_fm = fm
        if len(burst_arrs) == 2:
            tl_lin = (0.5 * (burst_arrs[0] + burst_arrs[1])).astype(np.float32)
        elif len(burst_arrs) > 2:
            tl_lin = winsorized_sigma_clip_stack(np.stack(burst_arrs, axis=0), kappa=2.3)
        else:
            tl_lin = burst_arrs[0]
        _, _, grid_vals = fit_city_background_grid(tl_lin)
        return tl_lin, grid_vals, last_fm

    sky_mask_4x = sky_mask[::4, ::4] if (sky_mask is not None) else None
    sky_mask_8x = sky_mask[::8, ::8] if (sky_mask is not None) else None

    # Fast calibration pass on <= 16 sampled bursts to lock stable stretch gain & glare baseline
    sample_indices = sorted(set(np.linspace(0, n_tl - 1, min(16, n_tl), dtype=int).tolist()))
    sky_sigs = []
    sky_meds = []
    src_h, src_w = 0, 0
    ref_meta = load_frame_meta(light_paths[0], session_meta)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for tl_lin, _grid_vals, fm in pool.map(_calibrate_burst, [groups[i] for i in sample_indices]):
            src_h, src_w, _ = tl_lin.shape
            ref_meta = fm
            Y = 0.2126 * tl_lin[:, :, 0] + 0.7152 * tl_lin[:, :, 1] + 0.0722 * tl_lin[:, :, 2]
            y_4 = Y[::4, ::4]
            y_vals = y_4[sky_mask_4x] if (sky_mask_4x is not None and sky_mask_4x.shape == y_4.shape and np.any(sky_mask_4x)) else y_4.ravel()
            med = float(np.median(y_vals))
            sig = max(1e-6, float(1.4826 * np.median(np.abs(y_vals - med))))
            sky_meds.append(med)
            sky_sigs.append(sig)

    med_night_bg = float(np.median(sky_meds)) if sky_meds else 0.02
    mad_night_bg = max(1e-5, float(1.4826 * np.median(np.abs(np.asarray(sky_meds) - med_night_bg)))) if len(sky_meds) >= 2 else 0.01

    out_w = 3840 if src_w >= src_h else 2160
    out_h = int(round((out_w * src_h / src_w) / 2.0) * 2)

    cal_temp_dir = out_dir / f".tl_tmp_{session_id}"
    shutil.rmtree(cal_temp_dir, ignore_errors=True)
    cal_temp_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = out_dir / f"PocketCam_AstroTimelapse_{session_id}.mp4"
    tmp_mp4 = cal_temp_dir / "render.mp4"
    encoder = select_hw_encoder() if write_video else "none"

    proc = None
    if write_video:
        ff_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{out_w}x{out_h}", "-r", "24", "-i", "pipe:0",
        ]
        if encoder == "h264_nvenc":
            ff_cmd += ["-c:v", "h264_nvenc", "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", "17", "-b:v", "0", "-pix_fmt", "yuv420p"]
        elif encoder == "h264_vaapi":
            ff_cmd += ["-vaapi_device", "/dev/dri/renderD128", "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "18"]
        else:
            ff_cmd += ["-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p"]
        ff_cmd += ["-movflags", "+faststart", str(tmp_mp4)]
        proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    trails_accum = None
    med_sig = max(1e-5, float(np.median(sky_sigs))) if sky_sigs else 0.008
    stable_beta = float(np.clip(4.5 / max(med_sig * 65.0, 0.005), 6.0, 140.0))
    ng3, ccm9 = _extract_color_matrices(ref_meta)
    ng_vec = np.asarray(ng3, dtype=np.float32).reshape((1, 1, 3))

    # Fixed normalized (y, x) center grid matching fit_city_background_grid (16x12)
    grid_nx, grid_ny = 16, 12
    xs_edges = np.linspace(0, src_w, grid_nx + 1, dtype=int)
    ys_edges = np.linspace(0, src_h, grid_ny + 1, dtype=int)
    pts_full = np.asarray(
        [
            ((ys_edges[gy] + ys_edges[gy + 1]) * 0.5 / src_h, (xs_edges[gx] + xs_edges[gx + 1]) * 0.5 / src_w)
            for gy in range(grid_ny)
            for gx in range(grid_nx)
        ],
        dtype=np.float32,
    )
    sky_cell_flat = np.ones((grid_ny * grid_nx,), dtype=bool)
    if sky_mask is not None and sky_mask.shape == (src_h, src_w):
        idx_c = 0
        for gy in range(grid_ny):
            y0, y1 = ys_edges[gy], ys_edges[gy + 1]
            for gx in range(grid_nx):
                x0, x1 = xs_edges[gx], xs_edges[gx + 1]
                sky_cell_flat[idx_c] = float(np.mean(sky_mask[y0:y1:2, x0:x1:2])) >= 0.50
                idx_c += 1
        if int(np.sum(sky_cell_flat)) < 16:
            sky_cell_flat[:] = True

    ema_grid: Optional[np.ndarray] = None
    batch_size = 12
    global_idx = 0
    action_word = "timelapse" if write_video else "Star-Trails"

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for b_start in range(0, n_tl, batch_size):
                batch_groups = groups[b_start : b_start + batch_size]
                for tl_lin, grid_vals, _fm in pool.map(_calibrate_burst, batch_groups):
                    global_idx += 1
                    pct = 15 + int(80.0 * global_idx / max(1, n_tl))
                    emit_progress(
                        pct,
                        f"Rendering {action_word} frame {global_idx}/{n_tl} ({'CUDA GPU' if cuda_engine else 'CPU'})...",
                    )

                    ema_grid = grid_vals if ema_grid is None else (0.75 * ema_grid + 0.25 * grid_vals)
                    vals_flat = ema_grid.reshape(-1, 3)
                    lum = 0.2126 * vals_flat[:, 0] + 0.7152 * vals_flat[:, 1] + 0.0722 * vals_flat[:, 2]
                    sky_lums = lum[sky_cell_flat]
                    l_med = float(np.median(sky_lums))
                    l_mad = max(1e-6, float(1.4826 * np.median(np.abs(sky_lums - l_med))))
                    keep = (lum <= l_med + 3.0 * l_mad) & sky_cell_flat
                    if int(np.sum(keep)) >= max(16, int(np.sum(sky_cell_flat)) // 3):
                        pts_use = pts_full[keep]
                        vals_use = vals_flat[keep]
                    else:
                        pts_use = pts_full[sky_cell_flat]
                        vals_use = vals_flat[sky_cell_flat]

                    bg_coarse = evaluate_tps_coarse(pts_use, vals_use, src_h, src_w)

                    Y_cur = 0.2126 * tl_lin[::4, ::4, 0] + 0.7152 * tl_lin[::4, ::4, 1] + 0.0722 * tl_lin[::4, ::4, 2]
                    y_cur_vals = Y_cur[sky_mask_4x] if (sky_mask_4x is not None and sky_mask_4x.shape == Y_cur.shape and np.any(sky_mask_4x)) else Y_cur.ravel()
                    cur_bg = float(np.median(y_cur_vals))
                    use_trails_frame = bool(star_trails and (cur_bg <= med_night_bg + max(3.5 * mad_night_bg, 0.03)))

                    if cuda_engine is not None:
                        sub_lin = tl_lin[::4, ::4, :]
                        sh_s, sw_s, _ = sub_lin.shape
                        sub_bg = cv2.resize(bg_coarse, (sw_s, sh_s), interpolation=cv2.INTER_LINEAR)
                        sub_cal = np.maximum(sub_lin - sub_bg + 0.0015, 0.0) * ng_vec
                        if ccm9 is not None:
                            sub_cal = np.maximum(sub_cal @ ccm9.T, 0.0)
                        s_cal2 = sub_cal[::2, ::2, :]
                        has_m8 = sky_mask_8x is not None and sky_mask_8x.shape == s_cal2.shape[:2] and np.any(sky_mask_8x)
                        sky3_arr = np.median(s_cal2[sky_mask_8x], axis=0) if has_m8 else np.median(s_cal2, axis=(0, 1))
                        sky3 = (float(sky3_arr[0]), float(sky3_arr[1]), float(sky3_arr[2]))
                        sub_cal = np.maximum(sub_cal - sky3_arr.reshape(1, 1, 3) + 0.0015, 0.0)
                        s_cal3 = sub_cal[::2, ::2, :]
                        Y_sub = 0.2126 * s_cal3[:, :, 0] + 0.7152 * s_cal3[:, :, 1] + 0.0722 * s_cal3[:, :, 2]
                        y_sub_vals = Y_sub[sky_mask_8x] if has_m8 else Y_sub.ravel()
                        y_med = float(np.median(y_sub_vals))
                        y_sig = max(1e-6, float(1.4826 * np.median(np.abs(y_sub_vals - y_med))))
                        u8_4k = cuda_engine.postprocess_timelapse(
                            tl_lin, bg_coarse, out_h, out_w, ng3, ccm9, sky3,
                            1.0, 1.0, y_med, y_sig, 0.0010, stable_beta, 0.65, use_trails_frame,
                        )
                        if u8_4k is not None:
                            if proc is not None and proc.stdin is not None:
                                proc.stdin.write(u8_4k.tobytes())
                            continue

                    bg_model = cv2.resize(bg_coarse, (src_w, src_h), interpolation=cv2.INTER_CUBIC).astype(np.float32)
                    clean_lin = np.maximum(tl_lin - bg_model + 0.0015, 0.0).astype(np.float32)
                    cal_lin = photometric_color_calibration(clean_lin, ref_meta, sky_mask=sky_mask)

                    srgb, _ = lupton_asinh_stretch(cal_lin, black_point=0.0010, beta=stable_beta, white_point=0.65, sky_mask=sky_mask)
                    srgb_dn = lab_chroma_denoise(srgb)
                    u8_full = np.clip(np.round(srgb_dn * 255.0), 0, 255).astype(np.uint8)

                    if use_trails_frame:
                        trails_accum = u8_full.copy() if trails_accum is None else np.maximum(trails_accum, u8_full)

                    if proc is not None and proc.stdin is not None:
                        u8_4k = cv2.resize(u8_full, (out_w, out_h), interpolation=cv2.INTER_AREA)
                        proc.stdin.write(u8_4k.tobytes())
    finally:
        if proc is not None:
            if proc.stdin:
                proc.stdin.close()
                proc.stdin = None
            _, stderr_bytes = proc.communicate()
        else:
            stderr_bytes = b""

    res_info: dict[str, Any] = {}
    if write_video:
        if proc is None or proc.returncode != 0 or not tmp_mp4.exists():
            err_msg = stderr_bytes.decode("utf-8", errors="ignore").strip()
            shutil.rmtree(cal_temp_dir, ignore_errors=True)
            raise RuntimeError(f"Timelapse FFmpeg encode failed: {err_msg}")
        shutil.move(str(tmp_mp4), str(out_mp4))
        res_info["timelapseMp4"] = str(out_mp4)
        res_info["timelapseFrames"] = n_tl
        res_info["encoder"] = encoder

    if star_trails:
        if trails_accum is None and cuda_engine is not None:
            trails_accum = cuda_engine.get_trails(src_h, src_w)
        if trails_accum is not None:
            trails_path = out_dir / f"PocketCam_StarTrails_{session_id}.jpg"
            Image.fromarray(trails_accum, mode="RGB").save(str(trails_path), quality=96, subsampling=0)
            res_info["starTrailsJpg"] = str(trails_path)

    shutil.rmtree(cal_temp_dir, ignore_errors=True)
    return res_info


def restretch_linear_tiff(tiff_path: Path, out_dir: Path, beta: Optional[float] = None) -> dict[str, Any]:
    """Re-stretch an existing 32-bit linear master TIFF with custom stretch strength."""
    lin = tifffile.imread(str(tiff_path)).astype(np.float32)
    srgb, params = lupton_asinh_stretch(lin, beta=beta)
    srgb_dn = lab_chroma_denoise(srgb)
    stem = tiff_path.stem.replace("_linear", "")
    jpg_path = out_dir / f"{stem}_restretched.jpg"
    Image.fromarray(np.clip(np.round(srgb_dn * 255.0), 0, 255).astype(np.uint8), mode="RGB").save(str(jpg_path), quality=97)
    return {"jpg": str(jpg_path), "stretchParams": params}


def collect_session_files(session_dir: Path) -> tuple[dict[str, Any], list[Path], list[Path]]:
    sess_file = session_dir / "session.json"
    session_meta = json.loads(sess_file.read_text(encoding="utf-8")) if sess_file.exists() else {}

    all_imgs = sorted(
        [
            p for p in session_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".rawz", ".dng", ".tif", ".tiff", ".jpg", ".jpeg", ".png")
        ],
        key=lambda p: p.name,
    )
    light_paths = []
    dark_paths = []
    for p in all_imgs:
        fm = load_frame_meta(p, session_meta)
        if fm.get("isDark") or p.name.startswith("dark_"):
            dark_paths.append(p)
        else:
            light_paths.append(p)
    return session_meta, light_paths, dark_paths


def export_social_image(src_path: Path, dst_path: Path, max_long_edge: int = 1440) -> Path:
    """
    Re-encode high-res Astro image for Instagram/LinkedIn/X without platform crunch:
    Lanczos downscale to max 1440 px long edge, micro star-preserving sharpen,
    and progressive 4:4:4 JPEG q=88 so social CDNs keep crisp stars with minimal blocking.
    """
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        long_edge = max(w, h)
        if long_edge > max_long_edge:
            scale = max_long_edge / float(long_edge)
            nw = max(2, int(round(w * scale / 2.0) * 2))
            nh = max(2, int(round(h * scale / 2.0) * 2))
            rgb = rgb.resize((nw, nh), Image.Resampling.LANCZOS)
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=0.8, percent=45, threshold=2))
        rgb.save(str(dst_path), format="JPEG", quality=88, subsampling=0, optimize=True, progressive=True)
    return dst_path


def export_social_video(src_mp4: Path, dst_mp4: Path) -> Path:
    """
    Master 4K Astro timelapse into compact, visually lossless 1080p-fit MP4 using
    dark-scene adaptive quantization (aq-mode=3) and strict H.264 High@4.1 BT.709 specs
    so Instagram Reels & social platforms keep stars clean without heavy re-encoding.
    """
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dst_mp4.with_name(f".tmp_{dst_mp4.name}")
    vf = (
        "scale=w='min(1920,iw)':h='min(1080,ih)':"
        "force_original_aspect_ratio=decrease:flags=lanczos,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src_mp4),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-map", "0:v:0", "-map", "1:a:0", "-shortest",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "slow", "-crf", "18",
        "-maxrate", "12M", "-bufsize", "24M",
        "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
        "-x264-params", "aq-mode=3:aq-strength=1.1:deblock=-1,-1",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(tmp_out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not tmp_out.exists():
        if tmp_out.exists():
            tmp_out.unlink()
        raise RuntimeError(f"Social video encode failed: {res.stderr.strip() or 'ffmpeg error'}")
    shutil.move(str(tmp_out), str(dst_mp4))
    return dst_mp4


def export_social_package(outputs: dict[str, Any], social_dir: Path, session_id: str) -> dict[str, str]:
    """Generate compressed, upload-ready Photo, Star-Trails, and Video inside social_upload/."""
    social_dir.mkdir(parents=True, exist_ok=True)
    emit_progress(98, f"Mastering social-media ready exports in {social_dir.name}/...")
    social_outs: dict[str, str] = {}

    jpg_p = outputs.get("jpg")
    if jpg_p and Path(jpg_p).exists():
        out_jpg = export_social_image(Path(jpg_p), social_dir / f"PocketCam_Astro_{session_id}_social.jpg")
        social_outs["socialPhoto"] = str(out_jpg)

    trails_p = outputs.get("starTrailsJpg")
    if trails_p and Path(trails_p).exists():
        out_tr = export_social_image(Path(trails_p), social_dir / f"PocketCam_StarTrails_{session_id}_social.jpg")
        social_outs["socialTrails"] = str(out_tr)

    vid_p = outputs.get("timelapseMp4")
    if vid_p and Path(vid_p).exists():
        out_vid = export_social_video(Path(vid_p), social_dir / f"PocketCam_AstroTimelapse_{session_id}_social.mp4")
        social_outs["socialVideo"] = str(out_vid)

    return social_outs


def process_session(
    session_dir: Path,
    out_dir: Path,
    mode_override: str = "auto",
    keep_raw: Optional[bool] = None,
    star_trails: Optional[bool] = None,
    psf_sharpen: Optional[bool] = None,
    social_dir: Optional[Path] = None,
    skip_social: bool = False,
) -> dict[str, Any]:
    session_meta, light_paths, dark_paths = collect_session_files(session_dir)
    session_id = str(session_meta.get("sessionId") or time.strftime("%Y%m%d_%H%M%S"))
    mode = str(session_meta.get("astroMode", "overnight")).lower() if mode_override == "auto" else mode_override.lower()

    if keep_raw is None:
        keep_raw = bool(session_meta.get("keepRaw", False))
    if star_trails is None:
        star_trails = bool(session_meta.get("starTrails", True))
    if psf_sharpen is None:
        psf_sharpen = bool(session_meta.get("psfSharpen", True))

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = out_dir / f".work_{session_id}"
    work_dir.mkdir(parents=True, exist_ok=True)

    summary: dict[str, Any] = {"sessionId": session_id, "mode": mode, "outputs": {}}

    try:
        if mode == "darks" or (len(light_paths) == 0 and len(dark_paths) > 0):
            emit_progress(30, f"Building reusable Master Dark from {len(dark_paths)} frames...")
            tier = int(session_meta.get("tier", 1))
            md = build_or_load_master_dark(dark_paths, session_meta, out_dir, tier)
            if md is None:
                raise RuntimeError("No valid dark frames captured")
            lib_path = get_dark_library_path(out_dir, session_meta, md.shape)
            summary["outputs"]["masterDark"] = str(lib_path)
            emit_progress(100, f"Saved Master Dark ({len(dark_paths)} frames) -> {lib_path.name}")
        else:
            tier = int(session_meta.get("tier", 1))
            cuda_engine = get_cuda_engine()
            master_dark_pre = build_or_load_master_dark(dark_paths, session_meta, out_dir, tier)
            shared_sky_mask = compute_static_foreground_mask(light_paths, session_meta, master_dark_pre, cuda_engine=cuda_engine)

            if mode == "photo":
                rep = run_deep_sky_photo(
                    light_paths, dark_paths, session_meta, out_dir, work_dir, session_id,
                    mode="photo", psf_sharpen=psf_sharpen, sky_mask=shared_sky_mask,
                )
                summary.update(rep)
                if star_trails and len(light_paths) >= 4:
                    tl_tr = run_timelapse_and_trails(
                        light_paths, dark_paths, session_meta, out_dir, session_id,
                        star_trails=True, sky_mask=shared_sky_mask, write_video=False,
                    )
                    summary["outputs"].update(tl_tr)
                    rep_path_str = summary.get("outputs", {}).get("report")
                    if rep_path_str and Path(rep_path_str).exists():
                        Path(rep_path_str).write_text(json.dumps(summary, indent=2), encoding="utf-8")
                emit_progress(100, f"Astro Photo & Star-Trails ready in {out_dir}")
            elif mode == "overnight_photo":
                rep = run_deep_sky_photo(
                    light_paths, dark_paths, session_meta, out_dir, work_dir, session_id,
                    mode="overnight", psf_sharpen=psf_sharpen, sky_mask=shared_sky_mask,
                )
                summary.update(rep)
                emit_progress(100, f"Overnight Photo ready: {Path(rep['outputs']['jpg']).name}")
            elif mode == "timelapse":
                tl = run_timelapse_and_trails(
                    light_paths, dark_paths, session_meta, out_dir, session_id,
                    star_trails=star_trails, sky_mask=shared_sky_mask, write_video=True,
                )
                summary["outputs"].update(tl)
                emit_progress(100, f"Astro Timelapse & Star-Trails ready: {Path(tl['timelapseMp4']).name}")
            else:
                # Overnight Triple Mode: Best clear window -> Photo, Full night -> 4K Timelapse + Star-Trails
                rep = run_deep_sky_photo(
                    light_paths, dark_paths, session_meta, out_dir, work_dir, session_id,
                    mode="overnight", psf_sharpen=psf_sharpen, sky_mask=shared_sky_mask,
                )
                summary.update(rep)
                tl = run_timelapse_and_trails(
                    light_paths, dark_paths, session_meta, out_dir, session_id,
                    star_trails=True if star_trails is None else star_trails,
                    sky_mask=shared_sky_mask, write_video=True,
                )
                summary["outputs"].update(tl)
                rep_path_str = summary.get("outputs", {}).get("report")
                if rep_path_str and Path(rep_path_str).exists():
                    Path(rep_path_str).write_text(json.dumps(summary, indent=2), encoding="utf-8")
                emit_progress(100, f"Overnight Photo, 4K Timelapse & Star-Trails ready in {out_dir}")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    # Auto-clean incoming raw sub-frames only after outputs exist and are valid
    if not skip_social and mode != "darks":
        target_social = social_dir if social_dir is not None else (Path(__file__).resolve().parent.parent / "social_upload")
        try:
            social_outs = export_social_package(summary.get("outputs", {}), target_social, session_id)
            if social_outs:
                summary["outputs"].update(social_outs)
                rep_path_str = summary.get("outputs", {}).get("report")
                if rep_path_str and Path(rep_path_str).exists():
                    Path(rep_path_str).write_text(json.dumps(summary, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"[social] Warning: social mastering failed ({e})", flush=True)

    if not keep_raw:
        valid_keys = ("masterDark",) if mode == "darks" else ("jpg", "png16", "timelapseMp4")
        has_valid_out = any(
            Path(p).exists() and Path(p).stat().st_size > 1024
            for k, p in summary.get("outputs", {}).items()
            if isinstance(p, str) and (k in valid_keys)
        )
        if has_valid_out and session_dir.exists() and session_dir.name.startswith(".incoming_"):
            shutil.rmtree(session_dir, ignore_errors=True)

    return summary


def main() -> int:
    default_social = Path(__file__).resolve().parent.parent / "social_upload"
    parser = argparse.ArgumentParser(description="PocketCam Scientific Astrophotography Processor")
    parser.add_argument("--session-dir", type=Path, help="Incoming raw session directory")
    parser.add_argument("--out-dir", type=Path, default=Path.cwd() / "videos" / "astro", help="Output directory")
    parser.add_argument("--social-dir", type=Path, default=default_social, help="Social-media upload export directory")
    parser.add_argument("--mode", default="auto", choices=["auto", "photo", "overnight_photo", "timelapse", "overnight", "darks"])
    parser.add_argument("--keep-raw", action="store_true", help="Keep incoming raw frames after processing")
    parser.add_argument("--no-star-trails", action="store_true", help="Skip bonus Star-Trails composite")
    parser.add_argument("--no-psf", action="store_true", help="Skip subtle empirical PSF sharpening")
    parser.add_argument("--no-social", action="store_true", help="Skip automatic social_upload mastering stage")
    parser.add_argument("--restretch", type=Path, help="Re-stretch an existing *_linear.tiff file")
    parser.add_argument("--beta", type=float, default=None, help="Custom asinh beta for --restretch")
    parser.add_argument("--export-social-session", help="Export social-media copies of an existing rendered session ID")
    args = parser.parse_args()

    if args.restretch:
        res = restretch_linear_tiff(args.restretch, args.out_dir, beta=args.beta)
        print(json.dumps(res, indent=2))
        return 0

    if args.export_social_session:
        sid = args.export_social_session.strip()
        outs: dict[str, Any] = {}
        p_jpg = args.out_dir / f"PocketCam_Astro_{sid}_final.jpg"
        p_tr = args.out_dir / f"PocketCam_StarTrails_{sid}.jpg"
        p_vid = args.out_dir / f"PocketCam_AstroTimelapse_{sid}.mp4"
        if p_jpg.exists():
            outs["jpg"] = str(p_jpg)
        if p_tr.exists():
            outs["starTrailsJpg"] = str(p_tr)
        if p_vid.exists():
            outs["timelapseMp4"] = str(p_vid)
        if not outs:
            print(f"Error: No rendered astro files found for session {sid} in {args.out_dir}", file=sys.stderr)
            return 1
        social_outs = export_social_package(outs, args.social_dir, sid)
        rep_p = args.out_dir / f"PocketCam_Astro_{sid}_report.json"
        if rep_p.exists():
            try:
                rep_obj = json.loads(rep_p.read_text(encoding="utf-8"))
                rep_obj.setdefault("outputs", {}).update(social_outs)
                rep_p.write_text(json.dumps(rep_obj, indent=2), encoding="utf-8")
            except Exception:
                pass
        print(json.dumps({"ok": True, "socialOutputs": social_outs}, indent=2), flush=True)
        return 0

    if not args.session_dir or not args.session_dir.exists():
        print("Error: --session-dir does not exist", file=sys.stderr)
        return 1

    res = process_session(
        session_dir=args.session_dir,
        out_dir=args.out_dir,
        mode_override=args.mode,
        keep_raw=True if args.keep_raw else None,
        star_trails=False if args.no_star_trails else None,
        psf_sharpen=False if args.no_psf else None,
        social_dir=args.social_dir,
        skip_social=args.no_social,
    )
    print(json.dumps({"ok": True, "outputs": res.get("outputs", {})}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
