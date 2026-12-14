# PocketCam Upgrade Roadmap — Universal Device Support & Astrophotography Mode

> **Context for Future Sessions:** PocketCam (`/home/sumitkumardubey/A/PockerCam`, repo `https://github.com/Alakatraz1/PocketCam`) currently ships v2.1.0 with:
> - Persistent Linux C V4L2 bridge (`linux/pocketcam_bridge.c` → `/dev/video10`)
> - Linux GTK3 GUI + auto-USB `systemd --user` daemon (`linux/pocketcam_app.py`)
> - Native Android app (`android/src/com/pocketcam/app/`: `MainActivity.java`, `CameraStreamerService.java`, `StudioSpoolManager.java`, `UsbPromptReceiver.java`)
> - Self-contained binaries in `bin/` (`PocketCam.apk`, `pocketcam_bridge`, `adb`)
> - Verified on two real devices: **Vivo V2303** (Snapdragon 695, Android 15 / Funtouch OS 15, OIS, 24fps 4K YUV, no Camera2 RAW) and **Xiaomi 21091116AI** (Dimensity 810, Android 13 / HyperOS V816, `LEVEL_3`, 10-bit `RAW_SENSOR` `4080×3072`, `MANUAL_SENSOR`, ISO `50–6400`, extended exposure up to `30s`, `30fps` 4K YUV).

---

## Pillar 1: Universal Out-of-the-Box Multi-Phone Support (Zero Micromanagement)

Goal: Any Android 10–15 phone plugged into Linux should install, configure permissions, negotiate optimal camera/encoder settings, and stream reliably without brand-specific hand-holding.

### 1.1 Smart Cross-OEM Installer & ADB Handshake (`linux/pocketcam_app.py`, `install.sh`)
- **Graceful ADB Install Fallback:**
  - Always install with `adb install --no-incremental -r` (never `-g`, which throws `SecurityException` on Xiaomi MIUI/HyperOS).
  - Detect `INSTALL_FAILED_USER_RESTRICTED` (MIUI/HyperOS "Install via USB" off, OPPO/Realme/Vivo restricted installs): automatically `adb push bin/PocketCam.apk /sdcard/Download/PocketCam.apk`, show an actionable one-time GUI/status banner (*"Tap Download/PocketCam.apk on your phone or enable 'Install via USB'"*), and **stop retrying in a tight loop** (backoff per device serial until installed or replugged).
  - Detect `INSTALL_FAILED_UPDATE_INCOMPATIBLE`: prompt user cleanly instead of silently looping.
- **Non-Fatal Permission Probing:**
  - Treat `pm grant` (`CAMERA`, `RECORD_AUDIO`, `POST_NOTIFICATIONS`) as best-effort; if blocked by OEM security (MIUI/HyperOS), rely seamlessly on `MainActivity` runtime permission prompts + show a clear in-app permission checklist banner until granted.
- **Stable SDK Targeting (`build.sh`):**
  - Pin `build.sh` to prefer stable release SDKs (`platforms/android-35` / `android-34` and `build-tools/36.0.0` or `34.0.0`) over preview/beta SDKs (`android-37.0`) to prevent OEM PackageParser rejections on older Android 10–13 ROMs.
- **Generic USB Recovery & Multi-Device Selection:**
  - Replace hardcoded Vivo USB ID (`2d95:6003`) in `pocketcam_app.py` with dynamic detection of *any* attached Android ADB interface (matching USB class `ff/42/01` via `lsusb -v` or `/sys/bus/usb/devices/*/bInterfaceClass`), applying `usbreset` only when a stale ADB interface is detected.
  - Support multiple simultaneously connected Android phones (dropdown selector in GTK3 GUI + remembering preferred serial).
- **OEM Battery/Notification Resilience (`UsbPromptReceiver.java`, `MainActivity.java`):**
  - On Xiaomi/Vivo/OPPO where background broadcasts can be throttled after boot, provide a one-tap *"Disable Battery Optimization"* hint inside the Android app settings drawer.

### 1.2 Dynamic Hardware Capability Auto-Probing (`CameraStreamerService.java`)
Never hardcode assumptions about a phone's codec ceiling, sensor resolution, chroma layout, or OIS. On camera open, probe and expose a full `capabilities` JSON object over control port `27184`:
- **Dynamic Video Encoder Probing (`MediaCodecList`):**
  - Query `MediaCodecList(REGULAR_CODECS)` for `video/avc` (and optional `video/hevc`) hardware encoder `VideoCapabilities`: supported width/height ceilings, bitrate range, and frame rates.
  - Auto-select highest safe live webcam resolution & FPS (`1080p60` if supported by both Camera2 and MediaCodec, else `1080p30`, else `720p30`).
- **Dynamic YUV `NV12`/`NV21` Chroma Verification (`StudioSpoolManager.java`):**
  - MediaTek (`MT6833P`), Qualcomm (`SM6375`), and Exynos handle `YUV_420_888` plane strides (`rowStride`, `pixelStride`, UV ordering) differently.
  - Add an exact fast-path check for both `pixelStride == 2` (`NV21` vs `NV12` — detecting whether `uBuf` and `vBuf` share memory with +1 or -1 offset, or copying properly without hue/color swap on MediaTek/Exynos!) and `pixelStride == 1` (`I420` planar).
- **Dynamic Studio 4K FPS & Resolution Negotiation:**
  - Query `StreamConfigurationMap.getOutputSizes(YUV_420_888)` and `getOutputMinFrameDuration(...)` per lens:
    - Unlock **4K 30fps** automatically on phones whose sensor supports `33.3 ms` at `3840×2160` (e.g., Xiaomi `21091116AI`).
    - Lock **4K 24fps** cleanly on sensors capped at `41.7 ms` (e.g., Vivo `V2303`).
    - Offer automatic fallback to **2K (`2560×1440` @ 30fps)** or max sensor 16:9 size on budget phones without 4K output.
- **Sensor Orientation Auto-Compensation:**
  - Broadcast `sensorOrientation` + `facing` and let `pocketcam_app.py` pick sensible default orientation per lens (so front vs. back cameras never appear upside-down when flipping).
- **Linux Hardware Encoder Auto-Selection (`pocketcam_app.py`):**
  - Probe and prioritize: `h264_nvenc` (NVIDIA) → `h264_vaapi` (AMD/Intel Linux GPU) → `libx264 -preset fast -crf 18` (CPU fallback) so *every* Linux PC gets hardware-accelerated mastering when available.

---

## Pillar 2: Astrophotography Mode (`Astro Photo` + `City-Clean Astro Timelapse`)

Goal: Mount any supported phone on a stand pointed at the night sky, capture clean low-noise raw/linear frames streamed over USB (auto-cleaning phone storage), and let the Linux PC stack stars + strip city light pollution automatically.

### 2.1 Capability Auto-Tiering on Phone (`CameraStreamerService.java`)
On entering **Astro Mode** (3rd synced tab alongside **Webcam** and **4K Studio**), query `CameraCharacteristics`:
- **Tier 1 — True 10/12-bit Bayer `RAW_SENSOR` (e.g., Xiaomi `21091116AI`):**
  - Triggered when `REQUEST_AVAILABLE_CAPABILITIES_RAW` + `MANUAL_SENSOR` are present and `ImageFormat.RAW_SENSOR` (`32`) is available.
  - Captures full-resolution raw Bayer frames (`4080×3072` 10-bit, `DngCreator` or raw 16-bit buffer + CFA metadata `blackLevelPattern`, `whiteLevel`, `colorFilterArrangement`, `colorCorrectionTransform`, `asShotNeutral` from `TotalCaptureResult`).
- **Tier 2 — Manual `YUV_420_888` Fallback (Phones without Camera2 RAW, e.g., Vivo `V2303`):**
  - Uses `ImageFormat.YUV_420_888` at max sensor resolution with `NOISE_REDUCTION_MODE_OFF` (or `MINIMAL`) and `EDGE_MODE_OFF` so phone ISP denoise does not erase faint stars before stacking.

### 2.2 Manual Night-Sky Camera Controls (Phone + Laptop Synced)
- **Optical Infinity Focus Lock:** Set `CONTROL_AF_MODE = OFF` and `LENS_FOCUS_DISTANCE = 0.0f` (with a fine manual focus nudge slider `0.00 – 0.25` diopters + magnified live star-focus peaking preview on laptop to nail pinpoint stars).
- **Fixed Exposure & ISO (Zero Flicker):**
  - Set `CONTROL_AE_MODE = OFF`, `CONTROL_AWB_MODE = OFF` (fixed daylight/neutral color gains so sky color stays consistent across timelapse frames), `LENS_OPTICAL_STABILIZATION_MODE = OFF` (prevents tripod OIS micro-drift!).
  - **Shutter Exposure Slider:** Automatically scaled to the phone's real hardware range (supporting both standard `SENSOR_INFO_EXPOSURE_TIME_RANGE` and vendor long-exposure range like Xiaomi's `xiaomi.sensor.info.exposureTimeRange` up to `30s` where accepted by HAL, safely clamped with fallback if rejected).
  - **ISO Slider:** Scaled to `SENSOR_INFO_SENSITIVITY_RANGE` (recommended default `ISO 800–1600`).
  - **Optional Dark-Frame Calibration:** Prompt user to cover lens for 5–10 frames at the same ISO/shutter to capture a **Master Dark Frame** (subtracts fixed thermal glow and hot pixels from every light frame!).

### 2.3 Two Astro Sub-Modes & USB Spool Protocol
Extend `StudioSpoolManager` (port `27186`) with packet types `'D'` (16-bit DNG/RAW frame + JSON capture metadata) and `'K'` (dark frame) while keeping the same RAM-first streaming + instant phone auto-clean architecture:

1. **Astro Photo Mode (Single Deep-Sky Image):**
   - User picks frame count (e.g., `20`, `40`, `80`, or `120` frames) + shutter/ISO and presses **Capture Astro Photo**.
   - Phone captures frames continuously and streams each frame to laptop (`videos/astro/.incoming_<id>/`), auto-cleaning phone memory immediately.
   - **Laptop Astro Photo Pipeline (`linux/astro_processor.py`):**
     1. **Linear Decode & Calibration:** Decode 10/12-bit DNG/RAW in linear 32-bit float (`rawpy` or direct Bayer demosaic with `blackLevel`/`whiteLevel` + `colorCorrectionTransform`), subtract optional Master Dark Frame.
     2. **Star Detection & Sub-Pixel Registration:** Detect pinpoint stars across frames and compute affine/homography alignment (`cv2.estimateAffinePartial2D` / `cv2.findTransformECC`) to cancel Earth's rotation between exposures!
     3. **Kappa-Sigma Clipped Median Stacking:** Rejects outlier pixels (`> 2.5σ`) per stack coordinate — removes thermal noise, hot pixels, airplanes, satellites, and boosts SNR by $\sqrt{N}$.
     4. **City Light-Pollution Removal (2D Skyglow Gradient Subtraction):** Estimate smooth low-frequency background skyglow using a star-masked 2D morphological/polynomial surface fit (`scipy`/`cv2` large-scale grid median + spline interpolation) and subtract the orange/yellow sodium & LED dome evenly while preserving stars and Milky Way nebulae.
     5. **Color Calibration & Non-Linear Stretch:** Neutralize sky background to deep dark slate-black, apply gentle `arcsinh` (`asinh`) star-preserving stretch + mild chroma denoise (`cv2.fastNlMeansDenoisingColored` on chroma channels only).
     6. **Output:** Save 16-bit lossless PNG + high-quality JPG to `videos/astro/PocketCam_Astro_<timestamp>.png` / `.jpg`.

2. **City-Clean Astro Timelapse Mode (Night-Sky Video):**
   - User configures **Burst per Frame** (e.g., `4–8` frames stacked per timelapse frame), **Interval** (e.g., every `5–15s`), and **Duration** (or manual Stop).
   - Phone streams each mini-burst over USB and auto-cleans immediately (allows hours-long timelapses with `0 MB` phone storage buildup!).
   - **Laptop Astro Timelapse Pipeline (`linux/astro_processor.py`):**
     1. Stacks each mini-burst (sigma-clipped mean/median) to suppress single-frame sensor noise and transient plane trails while keeping moving clouds/stars sharp.
     2. Runs consistent **2D city light-pollution background subtraction** on every output frame so orange city haze is stripped automatically without pumping/flicker.
     3. Applies **temporal brightness deflickering** across the sequence to smooth passing clouds or slight ambient shifts.
     4. Encodes a crisp **4K (`3840×2160`) or 1080p MP4** (`24/30 fps`) via `h264_nvenc` / `h264_vaapi` / `libx264` into `videos/astro/PocketCam_AstroTimelapse_<timestamp>.mp4`.

---

## Pillar 3: Packaging & Dependency Updates
- Add lightweight optional Astro Python dependencies (`numpy`, `opencv-python-headless`, `scipy`, `Pillow`, and optional `rawpy` for DNG decoding) with a dedicated local `.venv` auto-bootstrapped in `install.sh` (or `--with-astro` flag) so the base webcam app stays ultra-lightweight while Astro Mode works out of the box on any Linux distro.
- Keep all UI controls two-way synced across Phone (`MainActivity.java`) and Linux Desktop (`pocketcam_app.py`), and keep `bin/PocketCam.apk` updated in the repo for zero-SDK installs.

---

## Suggested Implementation Order (Next Session)
1. **Phase 1 — Universal Hardening:** Fix `build.sh` SDK pinning, dynamic `NV12`/`NV21`/`I420` handling in `StudioSpoolManager.java`, `MediaCodecList` dynamic probing + `capabilities` JSON in `CameraStreamerService.java`, and generic ADB/USB install fallback + multi-device support in `pocketcam_app.py`.
2. **Phase 2 — Astro Capture Backend:** Add `Astro` mode (`RAW_SENSOR` DNG + manual `YUV` fallback, infinity focus lock, manual ISO/shutter, dark-frame capture) to `CameraStreamerService.java` and `StudioSpoolManager.java`.
3. **Phase 3 — Laptop Astro Engine:** Build `linux/astro_processor.py` (star alignment, kappa-sigma stacking, 2D city light-pollution gradient removal, `asinh` stretch, and deflickered timelapse encoder) + wire into `pocketcam_app.py` and the 3rd `Astro` UI tab on both Phone and Linux.
4. **Phase 4 — Hardware Verification & Release:** Test end-to-end on both Xiaomi `21091116AI` (`RAW_SENSOR`) and Vivo `V2303` (`YUV` fallback), rebuild `bin/PocketCam.apk`, update `README.md`, and push to GitHub.
