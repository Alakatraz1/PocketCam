#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${ROOT_DIR}/bin"
VIDEO_NR="${POCKETCAM_VIDEO_NR:-10}"
VIDEO_DEV="/dev/video${VIDEO_NR}"

mkdir -p "${ROOT_DIR}/videos"
chmod +x "${ROOT_DIR}/linux/pocketcam_app.py" \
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

echo "=== [2/5] Enabling persistent 'PocketCam Webcam' (${VIDEO_DEV}) ==="
sudo sh -c "
  if [ ! -e '${VIDEO_DEV}' ]; then
    modprobe v4l2loopback devices=1 video_nr=${VIDEO_NR} card_label='PocketCam Webcam' exclusive_caps=1
  fi
  printf 'v4l2loopback\n' > /etc/modules-load.d/pocketcam.conf
  printf 'options v4l2loopback devices=1 video_nr=${VIDEO_NR} card_label=\"PocketCam Webcam\" exclusive_caps=1\n' > /etc/modprobe.d/pocketcam.conf
"
echo "Virtual webcam ${VIDEO_DEV} ('PocketCam Webcam') is active and configured to load on boot."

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

echo "=== [4/5] Installing prebuilt PocketCam.apk to Android phone (if plugged in) ==="
if "${ADB}" get-state >/dev/null 2>&1; then
  "${ADB}" install --no-incremental -r -g "${BIN_DIR}/PocketCam.apk"
  "${ADB}" shell pm grant com.pocketcam.app android.permission.CAMERA || true
  "${ADB}" shell pm grant com.pocketcam.app android.permission.RECORD_AUDIO || true
  "${ADB}" shell am start -n com.pocketcam.app/.MainActivity >/dev/null 2>&1 || true
  echo "PocketCam installed and launched on your Android phone!"
else
  echo "No authorized phone detected yet — PocketCam will auto-install bin/PocketCam.apk as soon as you plug in USB and tap 'Allow USB debugging'!"
fi

echo "=== [5/5] Starting Plug-and-Play Background USB Service ==="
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
