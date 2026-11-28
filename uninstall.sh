#!/usr/bin/env bash
set -euo pipefail

echo "Stopping PocketCam background service..."
systemctl --user disable --now pocketcam.service 2>/dev/null || true
rm -f "${HOME}/.config/systemd/user/pocketcam.service"
systemctl --user daemon-reload || true

echo "Removing desktop launcher and CLI symlink..."
rm -f "${HOME}/.local/share/applications/pocketcam.desktop" "${HOME}/.local/bin/pocketcam"

echo "Removing persistent v4l2loopback config (requires sudo)..."
sudo rm -f /etc/modules-load.d/pocketcam.conf /etc/modprobe.d/pocketcam.conf || true

echo "PocketCam Linux integration removed. (Any recorded 4K videos in videos/ were kept safe.)"
