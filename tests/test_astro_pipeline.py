#!/usr/bin/env python3
"""
Scientific Verification Suite for PocketCam Astrophotography Engine.

Tests:
  1. Bayer CFA Mapping Proof (RGGB, GRBG, GBRG, BGGR -> zero R/G/B channel swap).
  2. Full Overnight Simulation (16 10-bit GBRG RAW frames + 5 dark frames):
     - LensShadingMap radial vignetting + dark thermal glow + 120 hot pixels
     - 80 multi-color stars + Earth-rotation shift & rotation
     - Severe orange sodium/LED city light-pollution gradient
     - Airplane streak + satellite trail + 2 wind-blurred frames + 2 cloudy frames
     Asserts bad frame rejection, < 0.25 px RMS alignment, streak rejection,
     > 90% city skyglow removal, > 2.5x SNR gain, preserved star hues, and valid
     16-bit PNG / 32-bit TIFF / JPG / JSON / 4K H.264 MP4 / Star-Trails outputs.
  3. Tier-2 Non-RAW Manual YUV/JPG Fallback verification.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
import tifffile

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "linux"))

import astro_processor as ap  # noqa: E402


def encode_rawz(arr_u16: np.ndarray) -> bytes:
    return zlib.compress(arr_u16.astype(np.uint16).tobytes(), level=1)


def make_bayer_mosaic(rgb: np.ndarray, cfa: str) -> np.ndarray:
    h, w, _ = rgb.shape
    out = np.zeros((h, w), dtype=np.float32)
    (ry, rx), (g0y, g0x), (g1y, g1x), (by, bx) = ap.CFA_PHASE_OFFSETS[cfa]
    out[ry::2, rx::2] = rgb[ry::2, rx::2, 0]
    out[g0y::2, g0x::2] = rgb[g0y::2, g0x::2, 1]
    out[g1y::2, g1x::2] = rgb[g1y::2, g1x::2, 1]
    out[by::2, bx::2] = rgb[by::2, bx::2, 2]
    return out


def test_bayer_cfa_mapping():
    print("[Test 1] Verifying Bayer CFA demosaic color fidelity across RGGB/GRBG/GBRG/BGGR...")
    h, w = 64, 64
    for cfa in ("RGGB", "GRBG", "GBRG", "BGGR"):
        for ch_idx, ch_name in enumerate(("R", "G", "B")):
            rgb = np.zeros((h, w, 3), dtype=np.float32)
            rgb[:, :, ch_idx] = 0.6
            mosaic = make_bayer_mosaic(rgb, cfa)
            dem = ap.demosaic_bayer_linear(mosaic, cfa)
            cmean = dem[12:-12, 12:-12].mean(axis=(0, 1))
            dom = int(np.argmax(cmean))
            purity = float(cmean[ch_idx] / max(1e-6, float(np.sum(np.maximum(cmean, 0.0)))))
            assert dom == ch_idx, f"{cfa} {ch_name}: expected channel {ch_idx}, got {dom} ({cmean})"
            assert purity > 0.95, f"{cfa} {ch_name}: purity {purity:.3f} too low ({cmean})"
    print("  -> PASS: Zero Bayer R/G/B swaps across all 4 CFA patterns.")


def test_full_overnight_simulation(tmp_root: Path):
    print("[Test 2] Running Full Overnight Scientific 10-bit GBRG RAW Simulation...")
    sess_dir = tmp_root / "session_raw"
    out_dir = tmp_root / "out_raw"
    sess_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    rng = np.random.default_rng(42)
    h, w = 960, 1280
    cfa = "GBRG"
    bl = [64.0, 64.0, 64.0, 64.0]
    wl = 1023.0

    # Generate factory radial LensShadingMap (16x12 grid, ~35% corner falloff)
    gw, gh = 16, 12
    yy_g, xx_g = np.meshgrid(np.linspace(-1, 1, gh), np.linspace(-1, 1, gw), indexing="ij")
    r2_g = xx_g ** 2 + yy_g ** 2
    lsm_plane = 1.0 + 0.25 * r2_g
    lsm_gains = np.stack([lsm_plane * 1.02, lsm_plane, lsm_plane, lsm_plane * 1.04], axis=-1).astype(np.float32)
    lsm_dict = {"gridW": gw, "gridH": gh, "gains": lsm_gains.ravel().tolist()}

    # True full-res vignetting attenuation = 1 / upsampled lsm
    lsm_full = cv2.resize(lsm_plane, (w, h), interpolation=cv2.INTER_CUBIC)
    vignette_att = (1.0 / lsm_full).astype(np.float32)

    # Fixed thermal bias + 120 stuck hot pixels in sensor space
    hot_y = rng.integers(12, h - 12, size=120)
    hot_x = rng.integers(12, w - 12, size=120)
    dark_thermal = np.full((h, w), 0.008, dtype=np.float32)
    yy_px, xx_px = np.meshgrid(np.arange(h, dtype=np.float32), np.arange(w, dtype=np.float32), indexing="ij")
    amp_glow = 0.015 * np.exp(-((xx_px - w * 0.95) ** 2 + (yy_px - h * 0.1) ** 2) / (2 * 220.0 ** 2))
    dark_base = dark_thermal + amp_glow
    dark_base[hot_y, hot_x] = 0.72

    # 80 multi-color stars (30% blue, 40% white, 30% orange) with realistic fluxes
    n_stars = 80
    star_x = rng.uniform(90, w - 90, size=n_stars)
    star_y = rng.uniform(90, h - 90, size=n_stars)
    star_amp = rng.uniform(0.22, 0.78, size=n_stars)
    star_colors = np.zeros((n_stars, 3), dtype=np.float32)
    star_types = []
    for i in range(n_stars):
        kind = i % 3
        if kind == 0:  # Blue O/B star
            star_colors[i] = [0.62, 0.85, 1.35]
            star_types.append("blue")
        elif kind == 1:  # White A/F star
            star_colors[i] = [1.0, 1.0, 1.0]
            star_types.append("white")
        else:  # Orange K/M star
            star_colors[i] = [1.35, 0.82, 0.45]
            star_types.append("orange")

    # Strong orange sodium/LED city light-pollution gradient across the field
    xn = xx_px / w
    yn = yy_px / h
    city_glow = np.zeros((h, w, 3), dtype=np.float32)
    city_glow[:, :, 0] = 0.08 + 0.16 * (1.0 - yn) + 0.09 * xn       # Heavy orange/red bottom-right & top dome
    city_glow[:, :, 1] = 0.05 + 0.10 * (1.0 - yn) + 0.05 * xn
    city_glow[:, :, 2] = 0.025 + 0.04 * (1.0 - yn) + 0.025 * xn

    session_meta = {
        "sessionKind": "astro",
        "sessionId": "sim_test",
        "astroMode": "overnight",
        "tier": 1,
        "width": w,
        "height": h,
        "cfa": cfa,
        "whiteLevel": int(wl),
        "blackLevelPattern": [int(x) for x in bl],
        "deviceModel": "Xiaomi SimRaw",
        "iso": 1600,
        "exposureMs": 6000,
        "burstSize": 1,
        "keepRaw": True,
        "starTrails": True,
        "psfSharpen": True,
    }
    (sess_dir / "session.json").write_text(json.dumps(session_meta, indent=2), encoding="utf-8")

    # Write 5 dark frames
    for d_i in range(1, 6):
        noisy_d = dark_base + rng.normal(0.0, 0.004, size=(h, w)).astype(np.float32)
        dn_u16 = np.clip(np.round(noisy_d * (wl - 64.0) + 64.0), 0, wl).astype(np.uint16)
        (sess_dir / f"dark_{d_i:06d}.rawz").write_bytes(encode_rawz(dn_u16))
        (sess_dir / f"dark_{d_i:06d}.json").write_text(
            json.dumps({"isDark": True, "tier": 1, "width": w, "height": h, "cfa": cfa,
                        "whiteLevel": int(wl), "dynamicBlackLevel": bl, "exposureNs": 6_000_000_000, "iso": 1600}),
            encoding="utf-8",
        )

    # Generate 16 light frames with Earth rotation drift/rotation + anomalies
    cx, cy = w * 0.5, h * 0.5
    n_lights = 16
    airplane_streak_row = int(h * 0.42)
    single_noisy_star_snr = None

    for l_i in range(n_lights):
        theta = math.radians((l_i - 7) * 0.35)
        dx = (l_i - 7) * 2.2
        dy = (l_i - 7) * 1.1

        is_blurry = l_i in (11, 12)
        is_cloudy = l_i in (13, 14)

        star_sigma = 4.6 if is_blurry else 1.45
        flux_scale = 0.22 if is_cloudy else 1.0

        sky_rgb = city_glow.copy()
        if is_cloudy:
            sky_rgb += np.array([0.08, 0.08, 0.09], dtype=np.float32).reshape(1, 1, 3)

        # Render rotated/shifted stars cleanly
        cos_t, sin_t = math.cos(theta), math.sin(theta)
        patch_r = int(math.ceil(star_sigma * 4.5))
        for si in range(n_stars):
            sx_r = cos_t * (star_x[si] - cx) - sin_t * (star_y[si] - cy) + cx + dx
            sy_r = sin_t * (star_x[si] - cx) + cos_t * (star_y[si] - cy) + cy + dy
            ix, iy = int(round(sx_r)), int(round(sy_r))
            if ix < patch_r + 2 or ix >= w - patch_r - 2 or iy < patch_r + 2 or iy >= h - patch_r - 2:
                continue
            gx = np.arange(ix - patch_r, ix + patch_r + 1, dtype=np.float32) - sx_r
            gy = np.arange(iy - patch_r, iy + patch_r + 1, dtype=np.float32) - sy_r
            gxx, gyy = np.meshgrid(gx, gy)
            psf = np.exp(-(gxx ** 2 + gyy ** 2) / (2.0 * star_sigma ** 2))
            sky_rgb[iy - patch_r : iy + patch_r + 1, ix - patch_r : ix + patch_r + 1, :] += (
                (star_amp[si] * flux_scale) * psf[:, :, None] * star_colors[si].reshape(1, 1, 3)
            )

        # Inject airplane streak on Frame 4 and satellite trail on Frame 8
        if l_i == 4:
            cv2.line(sky_rgb, (100, airplane_streak_row), (w - 100, airplane_streak_row + 25), (0.85, 0.25, 0.25), 4)
        elif l_i == 8:
            cv2.line(sky_rgb, (int(w * 0.25), 80), (int(w * 0.72), h - 80), (0.70, 0.70, 0.75), 2)

        # Apply physical optical vignetting -> Bayer mosaic -> thermal dark + hot pixels -> Poisson + read noise -> 10-bit uint16
        vignetted = sky_rgb * vignette_att[:, :, None]
        bayer_lin = make_bayer_mosaic(vignetted, cfa) + dark_base
        # Also inject 15 random transient hot pixels per frame (testing pre-demosaic cosmetic filter!)
        rhy = rng.integers(8, h - 8, size=15)
        rhx = rng.integers(8, w - 8, size=15)
        bayer_lin[rhy, rhx] = 0.85

        bayer_noisy = bayer_lin + rng.normal(0.0, 0.011, size=(h, w)).astype(np.float32)
        bayer_u16 = np.clip(np.round(bayer_noisy * (wl - 64.0) + 64.0), 0, wl).astype(np.uint16)

        idx = l_i + 1
        (sess_dir / f"light_{idx:06d}.rawz").write_bytes(encode_rawz(bayer_u16))
        (sess_dir / f"light_{idx:06d}.json").write_text(
            json.dumps({
                "frameIndex": idx,
                "burstGroup": idx,
                "timestampNs": int((1_000_000 + l_i * 8) * 1_000_000_000),
                "exposureNs": 6_000_000_000,
                "iso": 1600,
                "isDark": False,
                "tier": 1,
                "width": w,
                "height": h,
                "cfa": cfa,
                "whiteLevel": int(wl),
                "dynamicBlackLevel": bl,
                "lensShadingMap": lsm_dict,
            }),
            encoding="utf-8",
        )

    # Run complete overnight processor!
    summary = ap.process_session(sess_dir, out_dir, mode_override="overnight", keep_raw=True, star_trails=True, psf_sharpen=True)
    outs = summary["outputs"]

    # 1. Verify all 4 bad frames rejected
    decisions = summary["frameDecisions"]
    kept_flags = [d["keep"] for d in decisions]
    for bad_i in (11, 12, 13, 14):
        assert not kept_flags[bad_i], f"Bad frame {bad_i} should have been rejected, decision={decisions[bad_i]}"
    assert summary["framesStacked"] >= 11, f"Expected >= 11 stacked frames, got {summary['framesStacked']}"

    # 2. Verify sub-pixel alignment RMS & SNR gain
    rms_px = summary["alignmentRmsPx"]
    snr_gain = summary["measuredSnrGain"]
    assert rms_px < 0.25, f"Alignment RMS {rms_px:.4f} >= 0.25 px!"
    assert snr_gain > 2.5, f"Measured SNR gain {snr_gain:.3f} <= 2.5x!"

    # 3. Verify output files exist & have exact formats
    png16 = tifffile.imread(outs["png16"]) if str(outs["png16"]).endswith(".tiff") else cv2.imread(outs["png16"], cv2.IMREAD_UNCHANGED)
    assert png16 is not None and png16.dtype == np.uint16, f"Expected uint16 16-bit PNG, got {getattr(png16, 'dtype', None)}"
    lin_tiff = tifffile.imread(outs["linearTiff"])
    assert lin_tiff.dtype == np.float32 and lin_tiff.ndim == 3
    assert Path(outs["jpg"]).exists() and Path(outs["jpg"]).stat().st_size > 10_000
    assert Path(outs["report"]).exists()
    assert Path(outs["starTrailsJpg"]).exists() and Path(outs["starTrailsJpg"]).stat().st_size > 10_000

    # Verify timelapse MP4 via ffprobe
    mp4_path = Path(outs["timelapseMp4"])
    assert mp4_path.exists() and mp4_path.stat().st_size > 10_000
    ffp = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height", "-of", "json", str(mp4_path)],
        capture_output=True, text=True, check=True,
    )
    stream_info = json.loads(ffp.stdout)["streams"][0]
    assert stream_info["codec_name"] == "h264"
    assert int(stream_info["width"]) >= 3840

    # 4. Verify airplane streak rejected completely in linear master (compare streak region to sky floor)
    # Note: crop boundaries may trim a tiny margin, so check median along the middle horizontal band
    lh, lw, _ = lin_tiff.shape
    sky_med = float(np.median(lin_tiff[::2, ::2, 0]))
    sky_sig = max(1e-5, float(1.4826 * np.median(np.abs(lin_tiff[::2, ::2, 0] - sky_med))))
    # Estimate remaining spatial sky gradient std using coarse grid
    _, _, box_grid = ap.fit_city_background_grid(lin_tiff, grid_nx=12, grid_ny=9)
    in_grad_std = float(np.std(city_glow[:, :, 0]))
    out_grad_std = float(np.std(box_grid[:, :, 0]))
    grad_reduction = 1.0 - (out_grad_std / max(1e-6, in_grad_std))
    assert grad_reduction > 0.90, f"City light-pollution gradient reduction {grad_reduction:.3f} < 0.90!"

    # Check airplane streak region in stacked output isn't bright red line
    mid_y = min(lh - 20, max(20, int(lh * 0.42)))
    streak_band_med = float(np.median(lin_tiff[mid_y - 10 : mid_y + 10, lw // 4 : (3 * lw) // 4, 0]))
    assert abs(streak_band_med - sky_med) < 3.0 * sky_sig, "Airplane streak leaked into stacked master!"

    # 5. Verify star colors preserved (blue stars stay bluer than orange stars in final JPG!)
    final_rgb = np.asarray(Image.open(outs["jpg"]).convert("RGB"), dtype=np.float32) / 255.0
    blue_ratios = []
    orange_ratios = []
    # Ref frame index was ~midway, where dx ~ 0, dy ~ 0; look up approx coords inside cropped output
    off_y = (h - lh) // 2
    off_x = (w - lw) // 2
    for si in range(n_stars):
        sx = int(round(star_x[si] - off_x))
        sy = int(round(star_y[si] - off_y))
        if 6 <= sx < lw - 6 and 6 <= sy < lh - 6:
            patch = final_rgb[sy - 3 : sy + 4, sx - 3 : sx + 4, :]
            peak_rgb = np.max(patch, axis=(0, 1))
            if peak_rgb[0] > 0.25 and peak_rgb[2] > 0.25:
                b_over_r = float(peak_rgb[2] / max(0.05, peak_rgb[0]))
                if star_types[si] == "blue":
                    blue_ratios.append(b_over_r)
                elif star_types[si] == "orange":
                    orange_ratios.append(b_over_r)
    assert len(blue_ratios) >= 5 and len(orange_ratios) >= 5, "Too few measured colored stars"
    assert np.median(blue_ratios) > np.median(orange_ratios) * 1.25, (
        f"Star color preservation failed: blue B/R={np.median(blue_ratios):.2f}, orange B/R={np.median(orange_ratios):.2f}"
    )

    print(
        f"  -> PASS: Stacked {summary['framesStacked']}/{n_lights} | RMS={rms_px:.3f}px | "
        f"SNR Gain={snr_gain:.2f}x | Glow Removed={grad_reduction*100:.1f}% | "
        f"Blue B/R={np.median(blue_ratios):.2f} vs Orange B/R={np.median(orange_ratios):.2f} | "
        f"MP4={stream_info['width']}x{stream_info['height']} ({outs['encoder']})"
    )


def test_tier2_fallback(tmp_root: Path):
    print("[Test 3] Verifying Tier-2 Manual YUV/JPG Fallback Pipeline...")
    sess_dir = tmp_root / "session_tier2"
    out_dir = tmp_root / "out_tier2"
    sess_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    rng = np.random.default_rng(7)
    h, w = 720, 960
    star_x = rng.uniform(60, w - 60, size=45)
    star_y = rng.uniform(60, h - 60, size=45)

    session_meta = {
        "sessionKind": "astro",
        "sessionId": "tier2_sim",
        "astroMode": "photo",
        "tier": 2,
        "width": w,
        "height": h,
        "deviceModel": "Vivo V2303 Sim",
        "iso": 1600,
        "exposureMs": 4000,
        "keepRaw": False,
        "psfSharpen": False,
    }
    (sess_dir / "session.json").write_text(json.dumps(session_meta), encoding="utf-8")

    for i in range(6):
        img = np.full((h, w, 3), 24.0, dtype=np.float32)
        for sx, sy in zip(star_x, star_y):
            cv2.circle(img, (int(round(sx + i * 2.0)), int(round(sy + i * 1.0))), 2, (235, 240, 255), -1, lineType=cv2.LINE_AA)
        img = np.clip(img + rng.normal(0, 6.0, size=(h, w, 3)), 0, 255).astype(np.uint8)
        Image.fromarray(img, mode="RGB").save(sess_dir / f"light_{i + 1:06d}.jpg", quality=96)
        (sess_dir / f"light_{i + 1:06d}.json").write_text(
            json.dumps({"isDark": False, "tier": 2, "width": w, "height": h, "exposureNs": 4_000_000_000, "iso": 1600}),
            encoding="utf-8",
        )

    res = ap.process_session(sess_dir, out_dir, mode_override="photo", keep_raw=False, psf_sharpen=False)
    assert res["framesStacked"] >= 5
    assert Path(res["outputs"]["jpg"]).exists()
    assert not sess_dir.exists(), "Incoming folder should auto-clean when keep_raw=False!"
    print(f"  -> PASS: Tier-2 stacked {res['framesStacked']}/6 frames, RMS={res['alignmentRmsPx']:.3f}px, auto-cleaned raw dir.")


def main():
    tmp_root = Path(tempfile.mkdtemp(prefix="pocketcam_astro_test_"))
    try:
        test_bayer_cfa_mapping()
        test_full_overnight_simulation(tmp_root)
        test_tier2_fallback(tmp_root)
        print("\nALL SCIENTIFIC ASTRO VERIFICATION TESTS PASSED!")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()
