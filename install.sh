#!/usr/bin/env bash
set -euo pipefail

INSTALL_ASTRO=1
VENV_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --no-astro) INSTALL_ASTRO=0 ;;
    --venv-only) VENV_ONLY=1 ;;
  esac
done

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${ROOT_DIR}/bin"
VIDEO_NR="${POCKETCAM_VIDEO_NR:-10}"
VIDEO_DEV="/dev/video${VIDEO_NR}"

mkdir -p "${ROOT_DIR}/videos" "${ROOT_DIR}/videos/astro"

setup_astro_venv() {
  if [[ "${INSTALL_ASTRO}" -ne 1 ]]; then
    return 0
  fi
  local venv_dir="${ROOT_DIR}/.venv"
  local venv_py="${venv_dir}/bin/python3"
  if [[ ! -x "${venv_py}" ]]; then
    echo "Creating isolated Python environment for Astrophotography (${venv_dir})..."
    python3 -m venv "${venv_dir}"
  fi
  if ! "${venv_py}" -c "import numpy, scipy, cv2, PIL, tifffile" >/dev/null 2>&1; then
    echo "Installing scientific Astrophotography packages (numpy, scipy, opencv-python-headless, Pillow, tifffile)..."
    "${venv_py}" -m pip install --upgrade pip -q
    "${venv_py}" -m pip install -q numpy scipy opencv-python-headless Pillow tifffile
  fi
  echo "Astro Python environment ready: $("${venv_py}" -c 'import numpy, scipy, cv2; print(f"numpy={numpy.__version__}, scipy={scipy.__version__}, cv2={cv2.__version__}")')"
}

if [[ "${VENV_ONLY}" -eq 1 ]]; then
  setup_astro_venv
  exit 0
fi

chmod +x "${ROOT_DIR}/linux/pocketcam_app.py" \
         "${ROOT_DIR}/linux/astro_processor.py" \
         "${BIN_DIR}/adb" \
         "${BIN_DIR}/pocketcam_bridge" 2>/dev/null || true

# If running on non-x86_64 (e.g. ARM64 Linux) and gcc is available, rebuild native C bridge automatically
ARCH="$(uname -m)"
if [[ "${ARCH}" != "x86_64" ]] && command -v gcc >/dev/null 2>&1; then
  echo "Detected ${ARCH} architecture — compiling native pocketcam_bridge..."
  gcc -O2 -Wall -Wextra -o "${BIN_DIR}/pocketcam_bridge" "${ROOT_DIR}/linux/pocketcam_bridge.c"
fi

# Resolve ADB binary (prefer bundled x86_64 bin/adb, fallback to system adb)
if [[ "${ARCH}" == "x86_64" && -x "${BIN_DIR}/adb" ]]; then
  ADB="${BIN_DIR}/adb"
elif command -v adb >/dev/null 2>&1; then
  ADB="$(command -v adb)"
else
  ADB="${BIN_DIR}/adb"
fi

echo "=== [1/5] Checking Linux system dependencies (ffmpeg, v4l2loopback, GTK3) ==="
MISSING_DEPS=0
command -v ffmpeg >/dev/null 2>&1 || MISSING_DEPS=1
modinfo v4l2loopback >/dev/null 2>&1 || MISSING_DEPS=1
python3 -c "import gi; gi.require_version('Gtk', '3.0')" >/dev/null 2>&1 || MISSING_DEPS=1

if [[ "${MISSING_DEPS}" -eq 1 ]]; then
  echo "Installing required OS kernel/video packages..."
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y ffmpeg v4l2loopback-dkms python3-gi gir1.2-gtk-3.0 libnotify-bin usbutils
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y ffmpeg v4l2loopback python3-gobject gtk3 libnotify usbutils
  elif command -v pacman >/dev/null 2>&1; then
    sudo pacman -Sy --needed --noconfirm ffmpeg v4l2loopback-dkms python-gobject gtk3 libnotify usbutils
  else
    echo "Warning: Could not auto-detect package manager. Ensure ffmpeg, v4l2loopback, and PyGObject (GTK3) are installed."
  fi
fi

echo "=== [2/6] Enabling persistent 'PocketCam Webcam' (${VIDEO_DEV}) & Android USB udev rules ==="
sudo sh -c "
  if [ ! -e '${VIDEO_DEV}' ]; then
    modprobe v4l2loopback devices=1 video_nr=${VIDEO_NR} card_label='PocketCam Webcam' exclusive_caps=1
  fi
  printf 'v4l2loopback\n' > /etc/modules-load.d/pocketcam.conf
  printf 'options v4l2loopback devices=1 video_nr=${VIDEO_NR} card_label=\"PocketCam Webcam\" exclusive_caps=1\n' > /etc/modprobe.d/pocketcam.conf
  cat <<'UDEV' > /etc/udev/rules.d/51-pocketcam-android.rules
# Universal Android ADB USB access for PocketCam (Xiaomi, MediaTek, Vivo, Google, Samsung, OPPO, OnePlus, Qualcomm, etc.)
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"0e8d\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"2717\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"2d95\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"18d1\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"04e8\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"22d9\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"2a70\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"05c6\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"12d1\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"22b8\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"0fce\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"0b05\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"19d2\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"1004\", MODE=\"0666\", TAG+=\"uaccess\"
SUBSYSTEM==\"usb\", ATTR{idVendor}==\"2916\", MODE=\"0666\", TAG+=\"uaccess\"
UDEV
  udevadm control --reload-rules && udevadm trigger --subsystem-match=usb
"
echo "Virtual webcam ${VIDEO_DEV} ('PocketCam Webcam') and Android USB rules are active."

echo "=== [3/5] Installing Desktop App & 'pocketcam' CLI Launcher ==="
mkdir -p "${HOME}/.local/bin" "${HOME}/.local/share/applications"
ln -sf "${ROOT_DIR}/linux/pocketcam_app.py" "${HOME}/.local/bin/pocketcam"

cat <<EOF > "${HOME}/.local/share/applications/pocketcam.desktop"
[Desktop Entry]
Type=Application
Name=PocketCam
Comment=Use your Android smartphone as a Linux Webcam & 4K Studio Camera
Exec=/usr/bin/python3 ${ROOT_DIR}/linux/pocketcam_app.py
Icon=camera-web
Terminal=false
Categories=AudioVideo;Video;Utility;
StartupNotify=true
EOF

echo "=== [4/6] Setting up Scientific Astrophotography Python environment ==="
setup_astro_venv

echo "=== [5/6] Installing prebuilt PocketCam.apk to Android phone (if plugged in) ==="
if "${ADB}" get-state >/dev/null 2>&1; then
  set +e
  INST_OUT="$("${ADB}" install --no-incremental -r "${BIN_DIR}/PocketCam.apk" 2>&1)"
  INST_RC=$?
  set -e
  if [[ "${INST_RC}" -eq 0 ]]; then
    "${ADB}" shell pm grant com.pocketcam.app android.permission.CAMERA >/dev/null 2>&1 || true
    "${ADB}" shell pm grant com.pocketcam.app android.permission.RECORD_AUDIO >/dev/null 2>&1 || true
    "${ADB}" shell pm grant com.pocketcam.app android.permission.POST_NOTIFICATIONS >/dev/null 2>&1 || true
    echo "PocketCam installed on your Android phone!"
  elif echo "${INST_OUT}" | grep -q "INSTALL_FAILED_USER_RESTRICTED"; then
    "${ADB}" push "${BIN_DIR}/PocketCam.apk" /sdcard/Download/PocketCam.apk
    echo "Phone blocked USB APK install (OEM restriction). Pushed to /sdcard/Download/PocketCam.apk — tap it on your phone to install!"
  else
    echo "Warning: APK install returned: ${INST_OUT}"
    "${ADB}" push "${BIN_DIR}/PocketCam.apk" /sdcard/Download/PocketCam.apk || true
  fi
else
  echo "No authorized phone detected yet — PocketCam will auto-install bin/PocketCam.apk as soon as you plug in USB and tap 'Allow USB debugging'!"
fi

echo "=== [6/6] Starting Plug-and-Play Background USB Service ==="
mkdir -p "${HOME}/.config/systemd/user"
cat <<EOF > "${HOME}/.config/systemd/user/pocketcam.service"
[Unit]
Description=PocketCam Auto-USB Smartphone Webcam & 4K Studio Service
After=default.target

[Service]
Type=simple
KillMode=process
Environment=POCKETCAM_VIDEO_NR=${VIDEO_NR}
ExecStart=/usr/bin/python3 ${ROOT_DIR}/linux/pocketcam_app.py --daemon
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now pocketcam.service

echo ""
echo "=================================================================="
echo " PocketCam is installed and running!"
echo "  • Webcam Device : ${VIDEO_DEV} ('PocketCam Webcam')"
echo "  • Desktop GUI   : Open 'PocketCam' in Applications (or run ~/.local/bin/pocketcam)"
echo "  • 4K Studio Dir : ${ROOT_DIR}/videos/"
echo "=================================================================="
