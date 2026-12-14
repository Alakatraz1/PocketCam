# PocketCam v3.0 — Open-Source Linux + Android Webcam, 4K Studio & Scientific Astrophotography Suite

**PocketCam** turns any Android 10–15 smartphone into:
1. **A Plug-and-Play Persistent Linux Webcam (`/dev/video10` — `"PocketCam Webcam"`)** over **USB or Wi-Fi** using ultra-low-latency hardware H.264 encoding (works in Google Meet, Zoom, Discord, OBS Studio, Chrome, Firefox, and Teams — and **never drops the camera device** even if you flip lenses, rotate, or unplug/replug mid-call).
2. **A Synced 4K Studio Camera (`3840 × 2160` @ 24/30 fps + Hardware OIS)** that bypasses budget/mid-range SoC video-encoder caps (such as Qualcomm Snapdragon 695's 1080p H.264 limit or MediaTek 2K encoder caps!) by capturing full-resolution **4K YUV frames + 48 kHz uncompressed PCM audio**, streaming them over USB in real time while **auto-cleaning your phone storage**, and mastering a GPU-accelerated `h264_nvenc` / `h264_vaapi` / `libx264` **4K MP4** on your Linux PC.
3. **A Dumb-Sensor Scientific Astrophotography Rig (`Overnight Dual`, `Deep-Sky Astro Photo`, & `City-Clean 4K Timelapse`)** — mounts your phone on a tripod aimed at the night sky, bypasses the smartphone ISP completely to stream true **10/12-bit RAW Bayer** frames (Tier 1, e.g., Xiaomi `21091116AI` `4080×3072` `GBRG` up to 30 s) or NR-OFF/Edge-OFF manual frames (Tier 2 fallback) with **`0 MB` phone storage buildup**, and runs an observatory-grade scientific processing pipeline on your laptop.

> **100% Self-Contained Repository:** All required binaries — the signed Android app (`bin/PocketCam.apk`), the compiled Linux V4L2 C bridge (`bin/pocketcam_bridge`), and standalone Android Debug Bridge (`bin/adb`) — are **included directly in `bin/`**. You do **not** need Android Studio, Gradle, or the Android SDK to install and run PocketCam!

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Phone["Android Phone (PocketCam.apk)"]
        CAM["Camera2 Sensor + Hardware OIS"]
        ENC["Hardware MediaCodec H.264 (1080p / 720p 30fps)"]
        ISP["4K Photo-ISP Spooler (3840x2160 + 48kHz PCM)"]
        CTRL_S["2-Way JSON Control Server (:27184)"]
        CAM --> ENC
        CAM --> ISP
    end

    subgraph Linux["Linux Host (pocketcam_app.py + pocketcam_bridge)"]
        DAEMON["GTK3 Desktop App & Auto-USB Service"]
        FF_LIVE["Low-Latency FFmpeg H.264 Decoder"]
        BRIDGE["Persistent C V4L2 Bridge (:27185)"]
        V4L2["/dev/video10 ('PocketCam Webcam')"]
        MASTER["4K Studio Master Renderer (CRF 14 MP4)"]
        VIDS["videos/PocketCam_4K_*.mp4"]
    end

    ENC -- "TCP :27183 (USB ADB / Wi-Fi)" --> FF_LIVE --> BRIDGE --> V4L2
    ISP -- "TCP :27186 (Stream & Auto-Delete on Phone)" --> MASTER --> VIDS
    CTRL_S <-- "TCP :27184 (2-Way Mode, Zoom, Lens, Torch Sync)" --> DAEMON
```

---

## Key Features

- **Zero-Drop Persistent Virtual Webcam (`pocketcam_bridge.c`):** Keeps `/dev/video10` open continuously at `1920×1080` `YUV420`. Switching between Front and Rear cameras, rotating `0° / 90° / 180° / 270°`, or even unplugging the USB cable mid-meeting **never crashes or disconnects** your browser or video call.
- **Non-Intrusive USB Push Notification Prompt (`systemd --user` + `UsbPromptReceiver`):** Plugging your phone into USB **never force-opens the app** over your MTP/FTP/charging session — instead, your phone receives a clean **"PC Connected — Use as Webcam?"** push notification (`Start Webcam` / `Not Now`). Tap **Start Webcam** when you want to stream, or swipe it away for normal USB use.
- **Two-Way Synced Controls (Phone Touchscreen ↔ Linux GTK3 App):**
  - Switch **Webcam (1080p Live)** ↔ **4K Studio Capture** on your phone, and the Linux desktop app switches modes automatically (and vice-versa).
  - Control **Rear / Front Lens**, **Smooth 1.0x–10.0x Zoom**, **Rotation (`0°`, `90°`, `180°`, `270°`)**, **Horizontal Mirror**, **Flashlight (Torch)**, and **OLED Black Screen Dimmer** (drops phone screen to pure black `0.01` brightness to save battery and prevent heat on long calls).
- **4K Studio Record & Master Mode:**
  - Captures `3840×2160` frames via Android's High-Quality Photo ISP (`EDGE_MODE_HIGH_QUALITY` + `NOISE_REDUCTION_MODE_HIGH_QUALITY` + `LENS_OPTICAL_STABILIZATION_MODE_ON`) alongside `48 kHz` 16-bit PCM audio.
  - Streams frames over USB as you record and **deletes each frame off the phone immediately after transfer** so phone storage stays clean.
  - Masters a `CRF 14` High-Profile Level 5.1 **4K MP4** (landscape `3840×2160` or vertical `2160×3840`) into `videos/`.
- **Wireless Wi-Fi Mode:** Unplug the USB cable anytime and connect over local Wi-Fi using the IP address displayed at the top of the phone app.
- **Universal Out-of-the-Box Multi-Phone Support:** Generic Android USB `udev` rules (`/etc/udev/rules.d/51-pocketcam-android.rules`), cross-OEM MediaTek/Exynos/Qualcomm `NV12`/`NV21`/`I420` chroma handling, dynamic `MediaCodecList` encoder probing, multi-device USB selector, and graceful `INSTALL_FAILED_USER_RESTRICTED` fallback (auto-pushes APK to `/sdcard/Download/PocketCam.apk` on restricted OEMs).
- **Scientific Dumb-Sensor Astrophotography Suite ([`linux/astro_processor.py`](linux/astro_processor.py)):**
  - **Phone as Dumb Optical Sensor:** Locks AE/AF (`0.0f` optical infinity), AWB, OIS, noise reduction, edge sharpening, and hot-pixel filtering OFF; extracts per-frame HAL `LensShadingMap` factory flat-fields, dynamic black levels, and color matrices; unlocks vendor extended exposure (up to `30 s` on Xiaomi) with **NPF Rule** pinpoint-star recommendations; auto-dims phone OLED to pure black after 5 s; monitors battery thermals (`> 43 °C` cooldown); keeps `0 MB` on phone.
  - **Laptop Observatory Pipeline:** Pre-demosaic Bayer cosmetic hot-pixel removal + reusable Master Dark library → DoG lucky-imaging quality grading (rejects clouds, wind blur, trailing, dawn) → rotation/scale-invariant star-triangle asterism registration (`cKDTree` + RANSAC projective homography) → 256-row strip out-of-core **Winsorized Kappa-Sigma** weighted stacking (removes airplanes & satellites) → linear 2D Thin-Plate Spline **City Light-Pollution Removal** → photometric WB, SCNR, optional masked empirical-PSF Richardson-Lucy deconvolution, **Lupton `asinh` stretch**, CIELAB chroma denoise, and Savitzky-Golay anti-flicker **4K Night Timelapse + Star-Trails**.

---

## Repository Contents

```text
PocketCam/
├── bin/                        # Self-contained prebuilt binaries (ready out of the box!)
│   ├── PocketCam.apk           # Signed Android 10–15 client app (v2/v3 APK signature)
│   ├── pocketcam_bridge        # Compiled Linux x86_64 persistent V4L2 loopback bridge
│   └── adb                     # Bundled standalone Linux x86_64 Android Debug Bridge
├── android/                    # Full Android client Java source code (Zero Gradle bloat)
│   ├── AndroidManifest.xml
│   ├── res/
│   └── src/com/pocketcam/app/
│       ├── MainActivity.java
│       ├── CameraStreamerService.java
│       ├── StudioSpoolManager.java
│       ├── AstroCaptureManager.java
│       └── UsbPromptReceiver.java
├── linux/                      # Full Linux server, GTK3 desktop GUI, Astro engine & C V4L2 bridge
│   ├── pocketcam_app.py
│   ├── astro_processor.py
│   └── pocketcam_bridge.c
├── tests/
│   └── test_astro_pipeline.py  # Automated Bayer CFA, overnight stacking, gradient & timelapse verification
├── videos/                     # Output folder for 4K Studio MP4s & videos/astro/ deep-sky masters
├── install.sh                  # One-command installer (Ubuntu/Pop!_OS/Debian, Fedora, Arch)
├── uninstall.sh                # Clean uninstaller
└── build.sh                    # Optional script to recompile APK & C bridge from source
```

---

## Step-by-Step Setup Guide (Any Linux System)

### Step 1: Enable USB Debugging on Your Android Phone (One-Time)
1. On your Android phone, open **Settings → About phone → Software information** (or directly **About phone** on Pixel/Xiaomi).
2. Tap **Build number** (or *MIUI/HyperOS version*) **7 times** until it says *"You are now a developer!"*.
3. Go to **Settings → System → Developer options** and turn ON **USB debugging**.
   - *(Optional tip for Xiaomi / POCO / Redmi users: also enable **USB debugging (Security settings)** and **Install via USB** if shown.)*
   - *(Optional tip for Vivo / OPPO / Realme users: enable **Disable adb authorization timeout** in Developer Options so USB authorization stays permanent.)*
4. Connect your phone to your Linux PC with a USB cable. When the **"Allow USB debugging?"** popup appears on your phone screen:
   - Check **Always allow from this computer**
   - Tap **Allow**

---

### Step 2: Clone & Run the One-Command Installer on Linux

PocketCam supports **Ubuntu, Pop!_OS, Debian, Linux Mint, Zorin OS (`apt`)**, **Fedora (`dnf`)**, and **Arch Linux / Manjaro / EndeavourOS (`pacman`)**.

```bash
git clone https://github.com/Alakatraz1/PocketCam.git
cd PocketCam
./install.sh
```

#### What `./install.sh` Does Automatically:
1. Verifies (or installs via `apt` / `dnf` / `pacman`) the OS video kernel module (`v4l2loopback`), `ffmpeg`, `usbutils`, and `GTK3` (`python3-gi`). *(If you are on ARM64 Linux instead of x86_64, it also recompiles `pocketcam_bridge.c` natively.)*
2. Loads `v4l2loopback` to create `/dev/video10` (**`"PocketCam Webcam"`**), configures persistent boot loading, and installs universal Android OEM USB `udev` rules (`/etc/udev/rules.d/51-pocketcam-android.rules`) so non-root ADB works seamlessly across Xiaomi, MediaTek, Vivo, Google, Samsung, OPPO, and OnePlus devices.
3. Bootstraps an isolated local `.venv` with scientific Astrophotography dependencies (`numpy`, `scipy`, `opencv-python-headless`, `Pillow`, `tifffile` — pass `--no-astro` to skip).
4. Installs the prebuilt `bin/PocketCam.apk` onto your connected Android phone via `bin/adb` (or pushes to `/sdcard/Download/PocketCam.apk` if OEM USB install is restricted).
5. Adds **PocketCam** to your Linux **Applications Menu** and enables/starts **`pocketcam.service`** (`systemd --user`).

---

## How to Use PocketCam

### Mode 1: Daily Plug-and-Play Webcam (`1080p` / `720p` @ 30 fps)
1. **Plug your phone into USB.** Your phone displays a **"PC Connected — Use as Webcam?"** push notification — tap **`Start Webcam`** (or open **PocketCam** from your app drawer anytime; swipe away **`Not Now`** if you just want normal USB charging/file transfer). Within ~1 second of opening, the badge turns green: **`LIVE WEBCAM • 1920x1080 30fps`**.
2. Open **OBS Studio, Google Meet, Zoom, Discord, Teams, or Chrome** and choose **`PocketCam Webcam`** as your camera.
3. **Adjust controls from either side:**
   - Tap **Rear / Front**, **Rot `0°/90°/180°/270°`**, **Mirror**, **Torch**, **Zoom (`1x–10x`)**, or **OLED Dim** directly on your phone screen — OR open the **PocketCam** app from your Linux Applications menu (or run `~/.local/bin/pocketcam`) to control everything from your desktop and click **Preview Viewfinder**.

### Mode 2: 4K Studio Capture & Laptop Mastering (`3840 × 2160`)
1. Tap the **`4K Studio Capture`** tab at the top of the **PocketCam** app on your phone *(or click **4K Studio Capture** in the Linux desktop window — both apps sync modes automatically)*.
2. Frame your shot using the live viewfinder (set **Rear/Front lens**, **Zoom**, **`0°` Landscape** for `3840×2160` or **`90°` Portrait** for `2160×3840` vertical 4K, and **Torch**).
3. Tap **`● RECORD 4K STUDIO VIDEO`**.
   - Your phone switches to full-sensor `3840×2160` Photo-ISP burst capture with Hardware OIS and 48 kHz PCM audio.
   - Frames stream continuously over USB to your computer while **auto-deleting sent frames off your phone** in real time.
4. Tap **`■ STOP & MASTER 4K ON LAPTOP`**.
   - Any remaining frames finish transferring in ~1 second (leaving `0` temporary files on your phone).
   - Your computer takes a few seconds to run a slow, high-precision `CRF 14` High-Profile **4K MP4** master pass and saves the finished file into:
     ```text
     PocketCam/videos/PocketCam_4K_YYYYMMDD_HHMMSS.mp4
     ```

### Mode 3: Scientific Astrophotography (`Overnight Dual`, `Astro Photo`, & `City-Clean 4K Timelapse`)
1. Mount your phone on a tripod pointed at the night sky and select the **`Astro`** tab on your phone or Linux desktop app.
2. Verify your lens focus using **Focus `0.00` (Infinity ∞)** + **`4x Star Focus Assist`** on the live preview.
3. Choose **Overnight Dual (Best Sky Photo + 4K Timelapse)**, **Deep-Sky Astro Photo**, or **City-Clean 4K Timelapse**, optionally tap **Capture 10 Darks** (with lens covered once per ISO/shutter), and press **`★ Start Astro Session (Sleep Mode)`**.
   - Your phone OLED turns pitch black after 5 seconds and streams raw frames over USB (`0 MB` stored on phone).
   - Once finished, `linux/astro_processor.py` outputs **16-bit PNG**, **ready-to-share JPG**, **32-bit float linear TIFF** (re-stretch anytime via `--restretch`), **4K MP4 timelapse**, **Star-Trails JPG**, and a **JSON scientific report** into `videos/astro/`.

### Wireless Wi-Fi Mode (Optional)
1. Connect your phone and Linux PC to the same Wi-Fi router.
2. Open **PocketCam** on your phone and note the IP shown in the top bar (e.g., `Wi-Fi 192.168.1.4:27183`).
3. Open the **PocketCam** desktop app on Linux, select **Wi-Fi IP**, enter `192.168.1.4`, and click **Connect**.

---

## Troubleshooting

| Symptom | Solution |
| :--- | :--- |
| **`modprobe: FATAL: Module v4l2loopback not found`** | Ensure Linux kernel headers are installed for your running kernel (`sudo apt install linux-headers-$(uname -r) v4l2loopback-dkms` on Ubuntu/Debian/Pop!_OS, or `linux-headers` on Arch) and if **Secure Boot** is enabled in BIOS, either enroll the DKMS MOK key or disable Secure Boot so unsigned DKMS modules can load. |
| **Phone says `WAITING FOR PC` when plugged in** | Unlock your phone screen and check for the **"Allow USB debugging?"** prompt — tick **Always allow from this computer** and tap **Allow**. Also verify your USB-C cable carries data (some cheap cables are power-only). |
| **`/dev/video10` is already used by another device on my PC** | Install with a custom device number: `POCKETCAM_VIDEO_NR=20 ./install.sh` (creates `/dev/video20`). |
| **Check background service logs** | Run `journalctl --user -u pocketcam.service -f` |

---

## Uninstalling

To stop the background service, remove desktop shortcuts, and remove the boot module config (while keeping any recorded videos inside `videos/`):

```bash
./uninstall.sh
```

---

## Building From Source (Optional — For Contributors)

Prebuilt binaries are already shipped in `bin/`, so building is only needed if you edit the Java (`android/src/`) or C (`linux/pocketcam_bridge.c`) source code.

Requirements to rebuild from source:
- `gcc` and Linux kernel headers (`linux/videodev2.h`)
- JDK 17 or 21 (`openjdk-17-jdk` / `openjdk-21-jdk`)
- Android SDK (`build-tools` + `platforms/android-34` or `android-35`) at `~/Android/Sdk` or `$ANDROID_HOME`

```bash
./build.sh
```
This recompiles and signs `bin/PocketCam.apk` (`aapt2` → `javac` → `d8` → `zipalign` → `apksigner`) and `bin/pocketcam_bridge` in ~5 seconds with zero Gradle wrapper downloads.

---

## License

Released under the [MIT License](LICENSE). *(Bundled `bin/adb` is from the Android Open Source Project Platform-Tools under the Apache License 2.0.)*
