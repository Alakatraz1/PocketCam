#!/usr/bin/env python3
"""
PocketCam — Custom Linux + Android USB/Wi-Fi Webcam & 4K Studio Capture Suite.
Runs either as a GTK3 Desktop Control App or a headless auto-USB background daemon (--daemon).
"""

import argparse
import json
import os
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT_DIR / "bin"
DIST_DIR = ROOT_DIR / "dist"
VIDEOS_DIR = Path(os.environ.get("POCKETCAM_VIDEOS_DIR", str(ROOT_DIR / "videos")))
ASTRO_DIR = VIDEOS_DIR / "astro"
SOCIAL_DIR = ROOT_DIR / "social_upload"
VENV_PYTHON = ROOT_DIR / ".venv" / "bin" / "python3"
ASTRO_PROCESSOR = ROOT_DIR / "linux" / "astro_processor.py"


def format_bytes(n: int) -> str:
    """Format byte counts into a concise human-readable string."""
    val = float(max(0, n))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{int(round(val))} {unit}"
            return f"{val:.1f} {unit}" if val >= 10 else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{n} B"


def _dir_size_and_files(path: Path) -> tuple[int, int]:
    total_bytes = 0
    file_count = 0
    try:
        if path.is_file() or path.is_symlink():
            return path.stat().st_size, 1
        for root, _dirs, files in os.walk(path):
            for fname in files:
                fp = os.path.join(root, fname)
                try:
                    total_bytes += os.path.getsize(fp)
                    file_count += 1
                except OSError:
                    pass
    except OSError:
        pass
    return total_bytes, file_count


def scan_residual_files(
    astro_dir: Path = ASTRO_DIR, videos_dir: Path = VIDEOS_DIR
) -> tuple[list[Path], int, int]:
    """Find leftover .incoming_/.work_/.tl_tmp_ residual folders while preserving .dark_library and final outputs."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    for base_dir, prefixes in (
        (astro_dir, (".incoming_", ".work_", ".tl_tmp_")),
        (videos_dir, (".incoming_",)),
    ):
        if not base_dir.exists() or not base_dir.is_dir():
            continue
        try:
            for entry in sorted(base_dir.iterdir()):
                if entry.name == ".dark_library":
                    continue
                if any(entry.name.startswith(pref) for pref in prefixes):
                    resolved = entry.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        candidates.append(entry)
        except OSError:
            pass

    total_bytes = 0
    file_count = 0
    for p in candidates:
        b, f = _dir_size_and_files(p)
        total_bytes += b
        file_count += f
    return candidates, total_bytes, file_count


def clean_residual_files(
    astro_dir: Path = ASTRO_DIR, videos_dir: Path = VIDEOS_DIR
) -> tuple[int, int, int]:
    """Delete leftover residual raw/temp folders and return (deleted_folders, freed_bytes, deleted_files)."""
    paths, total_bytes, file_count = scan_residual_files(astro_dir=astro_dir, videos_dir=videos_dir)
    deleted = 0
    freed = 0
    for p in paths:
        b, _ = _dir_size_and_files(p)
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=False)
            else:
                p.unlink(missing_ok=True)
            deleted += 1
            freed += b
        except OSError:
            shutil.rmtree(p, ignore_errors=True)
            if not p.exists():
                deleted += 1
                freed += b
    return deleted, freed, file_count

APK_PATH = (BIN_DIR / "PocketCam.apk") if (BIN_DIR / "PocketCam.apk").exists() else (DIST_DIR / "PocketCam.apk")
BRIDGE_BIN = (BIN_DIR / "pocketcam_bridge") if (BIN_DIR / "pocketcam_bridge").exists() else (DIST_DIR / "pocketcam_bridge")


def _resolve_adb() -> str:
    env_adb = os.environ.get("ADB", "").strip()
    if env_adb and os.path.exists(env_adb):
        return env_adb
    bundled = BIN_DIR / "adb"
    if bundled.exists() and os.access(bundled, os.X_OK):
        return str(bundled)
    sys_adb = shutil.which("adb")
    if sys_adb:
        return sys_adb
    return str(bundled)


ADB_BIN = _resolve_adb()

VIDEO_NR = int(os.environ.get("POCKETCAM_VIDEO_NR", "10"))
VIDEO_DEV = f"/dev/video{VIDEO_NR}"
CARD_LABEL = "PocketCam Webcam"
VIDEO_PORT = 27183
CONTROL_PORT = 27184
BRIDGE_PORT = 27185
SPOOL_PORT = 27186
ANDROID_PKG = "com.pocketcam.app"
ANDROID_ACT = "com.pocketcam.app/.MainActivity"


_HW_ENCODER_CACHE = None


def select_hw_encoder() -> str:
    global _HW_ENCODER_CACHE
    if _HW_ENCODER_CACHE is not None:
        return _HW_ENCODER_CACHE
    probes = [
        ("h264_nvenc", ["-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1", "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-"]),
        ("h264_vaapi", ["-vaapi_device", "/dev/dri/renderD128", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1", "-frames:v", "1", "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-f", "null", "-"]),
    ]
    for name, args in probes:
        try:
            res = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error"] + args,
                                 capture_output=True, timeout=4.0)
            if res.returncode == 0:
                _HW_ENCODER_CACHE = name
                return name
        except Exception:
            pass
    _HW_ENCODER_CACHE = "libx264"
    return _HW_ENCODER_CACHE


def find_android_adb_usb_ids() -> list[str]:
    """Generic scan for any attached USB device exposing an Android ADB interface (class ff/42/01)."""
    usb_ids = []
    sys_usb = Path("/sys/bus/usb/devices")
    if not sys_usb.exists():
        return usb_ids
    try:
        for intf in sys_usb.glob("*:*"):
            try:
                cls = (intf / "bInterfaceClass").read_text().strip().lower()
                sub = (intf / "bInterfaceSubClass").read_text().strip().lower()
                pro = (intf / "bInterfaceProtocol").read_text().strip().lower()
                if cls == "ff" and sub == "42" and pro == "01":
                    parent = intf.parent / intf.name.split(":")[0]
                    vid = (parent / "idVendor").read_text().strip().lower()
                    pid = (parent / "idProduct").read_text().strip().lower()
                    vid_pid = f"{vid}:{pid}"
                    if vid_pid not in usb_ids:
                        usb_ids.append(vid_pid)
            except OSError:
                continue
    except OSError:
        pass
    return usb_ids


def is_port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_phone_control_alive(host: str, port: int, timeout: float = 0.4) -> bool:
    """Verifies phone CameraStreamerService is actually active behind adb forward (receives JSON bytes, not EOF)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(b"STATUS\n")
            return len(s.recv(16)) > 0
    except OSError:
        return False


def recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks = []
    rem = n
    while rem > 0:
        b = sock.recv(rem)
        if not b:
            raise EOFError("Socket closed")
        chunks.append(b)
        rem -= len(b)
    return b"".join(chunks)


def setup_v4l2_driver(persist: bool = True, interactive_gui: bool = True) -> tuple[bool, str]:
    """Load v4l2loopback for /dev/video10 (and optionally persist across reboots)."""
    if os.path.exists(VIDEO_DEV) and not persist:
        return True, f"{VIDEO_DEV} is ready."

    cmds = []
    if not os.path.exists(VIDEO_DEV):
        cmds.append(
            f"modprobe v4l2loopback devices=1 video_nr={VIDEO_NR} "
            f"card_label={shlex.quote(CARD_LABEL)} exclusive_caps=1"
        )
    if persist:
        cmds.append("printf 'v4l2loopback\\n' > /etc/modules-load.d/pocketcam.conf")
        cmds.append(
            f"printf 'options v4l2loopback devices=1 video_nr={VIDEO_NR} "
            f"card_label=\"{CARD_LABEL}\" exclusive_caps=1\\n' > /etc/modprobe.d/pocketcam.conf"
        )

    if not cmds:
        return True, f"{VIDEO_DEV} is ready."

    script = " && ".join(cmds)
    runner = ["pkexec", "sh", "-c", script] if interactive_gui else ["sudo", "sh", "-c", script]
    res = subprocess.run(runner, capture_output=True, text=True)
    if res.returncode == 0 and os.path.exists(VIDEO_DEV):
        return True, f"Enabled '{CARD_LABEL}' on {VIDEO_DEV}."
    err = (res.stderr or res.stdout or "Cancelled or failed").strip()
    return False, err


class StreamController:
    """Manages V4L2 bridge, USB/Wi-Fi connection, live webcam decoder, AND 4K Studio spooling + mastering."""

    def __init__(self, on_status_cb=None, on_phone_state_cb=None, on_studio_event_cb=None, on_astro_event_cb=None):
        self.on_status_cb = on_status_cb
        self.on_phone_state_cb = on_phone_state_cb
        self.on_studio_event_cb = on_studio_event_cb
        self.on_astro_event_cb = on_astro_event_cb

        VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
        ASTRO_DIR.mkdir(parents=True, exist_ok=True)

        self.running = False
        self.mode = "usb"  # "usb" or "wifi"
        self.wifi_host = ""
        self.auto_launch_app = True
        self.preferred_serial = ""
        self.available_serials = []

        self.bridge_proc = None
        self.ffmpeg_proc = None
        self.ctrl_sock = None
        self.spool_sock = None
        self.ctrl_lock = threading.Lock()

        self.phone_state = {
            "mode": "webcam",
            "facing": "back",
            "width": 1920,
            "height": 1080,
            "studioWidth": 3840,
            "studioHeight": 2160,
            "studioFps": 24,
            "fps": 30,
            "zoom": 1.0,
            "maxZoom": 8.0,
            "torch": False,
            "hasFlash": True,
            "hasOis": False,
            "userRotation": 0,
            "mirror": False,
            "clients": 0,
            "streaming": True,
            "studioRecording": False,
            "studioDraining": False,
            "captured4k": 0,
            "sent4k": 0,
            "pending4k": 0,
            "recSec": 0,
            "wifiIp": "",
            "deviceModel": "",
            "astroTier": 2,
            "rawWidth": 3840,
            "rawHeight": 2160,
            "cfa": "GBRG",
            "isoMin": 100,
            "isoMax": 3200,
            "expMinMs": 1,
            "expMaxMs": 300,
            "npfRecSec": 6.0,
            "astroActive": False,
            "astroCapturingDarks": False,
            "astroSubMode": "overnight",
            "astroIso": 1600,
            "astroExpMs": 6000,
            "astroFocusDist": 0.0,
            "astroTargetFrames": 150,
            "astroBurstSize": 2,
            "astroIntervalSec": 0,
            "astroDurationMin": 240,
            "astroAutoStopMode": "dawn",
            "astroStopAtTime": "05:15",
            "astroAutoStopDawn": True,
            "astroRemainingSec": -1,
            "astroKeepRaw": False,
            "astroStarTrails": True,
            "astroPsfSharpen": True,
            "astroAutoMode": True,
            "astroWizardStep": "idle",
            "astroWizardCountdown": 0,
            "astroCaptured": 0,
            "astroSent": 0,
            "astroElapsedSec": 0,
            "astroTempC": 30.0,
            "astroThermalCool": False,
            "focusAssist": False,
            "astroStatusMsg": "Astro ready",
        }

        self.studio_status = {
            "phase": "idle",  # idle | spooling | mastering | done | error
            "message": f"Ready — 4K videos save to {VIDEOS_DIR}",
            "received_frames": 0,
            "last_video": "",
        }
        self.astro_status = {
            "phase": "idle",
            "pct": 0,
            "message": f"Ready — Astro outputs save to {ASTRO_DIR}",
            "received_frames": 0,
            "last_output": "",
            "last_photo": "",
            "last_video": "",
            "last_trails": "",
        }

        self._active_vf_sig = None
        self._worker_thread = None
        self._last_usbreset_ts = 0.0
        self._last_status_pair = None
        self._setup_done_serial = ""
        self._prompted_usb_serial = ""
        self._install_blocked_serials = {}  # serial -> message
        self._forwarded_serial = ""

    def _check_orphaned_astro_sessions(self):
        try:
            if not ASTRO_DIR.exists():
                return
            for p in sorted(ASTRO_DIR.glob(".incoming_*")):
                if p.is_dir():
                    raw_cnt = len(list(p.glob("*.rawz"))) + len(list(p.glob("*.jpg")))
                    if raw_cnt > 0:
                        print(f"[astro] Found un-processed captured session {p.name} ({raw_cnt} frames) in {ASTRO_DIR}", flush=True)
        except Exception as e:
            print(f"[astro] Orphan scan warning: {e}", flush=True)

    def start(self):
        if self.running:
            return
        self.running = True
        self._check_orphaned_astro_sessions()
        self._worker_thread = threading.Thread(target=self._SupervisorLoop, daemon=True)
        self._worker_thread.start()

    def stop(self):
        self.running = False
        self._close_ctrl()
        self._close_spool()
        self._stop_ffmpeg()
        if self.bridge_proc and self.bridge_proc.poll() is None:
            self.bridge_proc.terminate()
            try:
                self.bridge_proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self.bridge_proc.kill()
        self.bridge_proc = None

    def set_connection_mode(self, mode: str, wifi_host: str = ""):
        self.mode = mode
        self.wifi_host = wifi_host.strip()
        self._close_ctrl()
        self._close_spool()
        self._stop_ffmpeg()

    def send_command(self, cmd: str):
        with self.ctrl_lock:
            s = self.ctrl_sock
            if not s:
                return
            try:
                s.sendall((cmd.strip() + "\n").encode("utf-8"))
            except OSError:
                pass

    def _emit_status(self, state_code: str, message: str):
        pair = (state_code, message)
        if pair == self._last_status_pair:
            return
        self._last_status_pair = pair
        if self.on_status_cb:
            self.on_status_cb(state_code, message)

    def _emit_studio_event(self, phase: str, message: str, received_frames: int = None, last_video: str = None):
        self.studio_status["phase"] = phase
        self.studio_status["message"] = message
        if received_frames is not None:
            self.studio_status["received_frames"] = received_frames
        if last_video is not None:
            self.studio_status["last_video"] = last_video
        if self.on_studio_event_cb:
            self.on_studio_event_cb(dict(self.studio_status))

    def _emit_astro_event(
        self,
        phase: str,
        message: str,
        pct: int = None,
        received_frames: int = None,
        last_output: str = None,
        last_photo: str = None,
        last_video: str = None,
        last_trails: str = None,
    ):
        self.astro_status["phase"] = phase
        self.astro_status["message"] = message
        if pct is not None:
            self.astro_status["pct"] = pct
        if received_frames is not None:
            self.astro_status["received_frames"] = received_frames
        if last_output is not None:
            self.astro_status["last_output"] = last_output
        if last_photo is not None:
            self.astro_status["last_photo"] = last_photo
        if last_video is not None:
            self.astro_status["last_video"] = last_video
        if last_trails is not None:
            self.astro_status["last_trails"] = last_trails
        if self.on_astro_event_cb:
            self.on_astro_event_cb(dict(self.astro_status))

    def set_preferred_serial(self, serial: str):
        if serial != self.preferred_serial:
            self.preferred_serial = serial
            self._close_ctrl()
            self._close_spool()
            self._stop_ffmpeg()
            self._forwarded_serial = ""

    def _ensure_bridge(self) -> bool:
        if not os.path.exists(VIDEO_DEV):
            self._emit_status("no_v4l2", f"Virtual webcam {VIDEO_DEV} not loaded yet")
            return False
        if self.bridge_proc is not None and self.bridge_proc.poll() is None:
            return True
        if is_port_open("127.0.0.1", BRIDGE_PORT):
            return True
        self.bridge_proc = subprocess.Popen(
            [str(BRIDGE_BIN), VIDEO_DEV, str(BRIDGE_PORT)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.25)
        return is_port_open("127.0.0.1", BRIDGE_PORT)

    def _adb(self, *args, timeout: float = 8.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            [ADB_BIN, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def send_phone_prompt(self):
        """Send a polite push notification on the phone asking whether to open PocketCam."""
        def _task():
            try:
                res = self._adb("devices")
                lines = [ln.strip() for ln in res.stdout.splitlines()[1:] if ln.strip()]
                if not lines:
                    return
                serials = [ln.split()[0] for ln in lines if len(ln.split()) >= 2 and ln.split()[1] == "device"]
                if not serials:
                    return
                serial = self.preferred_serial if self.preferred_serial in serials else serials[0]
                self._adb(
                    "-s", serial, "shell", "am", "broadcast",
                    "--include-stopped-packages",
                    "-n", f"{ANDROID_PKG}/.UsbPromptReceiver",
                    "-a", f"{ANDROID_PKG}.USB_CONNECTED",
                )
            except Exception:
                pass
        threading.Thread(target=_task, daemon=True).start()

    def _prepare_usb_device(self) -> tuple[bool, str]:
        try:
            res = self._adb("devices")
        except Exception as e:
            return False, f"ADB error: {e}"

        lines = [ln.strip() for ln in res.stdout.splitlines()[1:] if ln.strip()]
        if not lines:
            # Phone unplugged: reset one-shot prompt & install-blocked caches
            self.available_serials = []
            self._setup_done_serial = ""
            self._prompted_usb_serial = ""
            self._forwarded_serial = ""
            self._install_blocked_serials.clear()
            now = time.time()
            usbreset_bin = shutil.which("usbreset")
            if usbreset_bin and (now - self._last_usbreset_ts > 20.0):
                for vid_pid in find_android_adb_usb_ids():
                    self._last_usbreset_ts = now
                    subprocess.run([usbreset_bin, vid_pid], capture_output=True)
                    time.sleep(1.5)
                    break
            return False, "Waiting for phone on USB..."

        parsed = [ln.split()[:2] for ln in lines if len(ln.split()) >= 2]
        ready_serials = [s for s, st in parsed if st == "device"]
        self.available_serials = ready_serials

        if not ready_serials:
            self._setup_done_serial = ""
            serial, status = parsed[0]
            if status == "unauthorized":
                return False, "Tap 'Always allow USB debugging' on your phone screen"
            if "no permissions" in lines[0] or status == "no":
                return False, (
                    f"USB permission denied ({serial}) — switch phone USB mode to File Transfer (MTP) "
                    "or run ./install.sh to enable udev rules"
                )
            return False, f"Phone USB state ({serial}): {status}"

        serial = self.preferred_serial if self.preferred_serial in ready_serials else ready_serials[0]

        # Run package/permission setup ONCE per physical USB plug-in (no tight failure loops on Xiaomi/OPPO!)
        if serial in self._install_blocked_serials:
            pkg_check = self._adb("-s", serial, "shell", "pm", "path", ANDROID_PKG)
            if "package:" not in pkg_check.stdout:
                return False, self._install_blocked_serials[serial]
            self._install_blocked_serials.pop(serial, None)

        if serial != self._setup_done_serial:
            pkg_res = self._adb("-s", serial, "shell", "pm", "path", ANDROID_PKG)
            if "package:" not in pkg_res.stdout:
                if not APK_PATH.exists():
                    return False, f"Missing {APK_PATH} — run build.sh"
                self._emit_status("installing", "Installing PocketCam onto your phone...")
                inst = self._adb("-s", serial, "install", "--no-incremental", "-r", str(APK_PATH), timeout=30.0)
                if inst.returncode != 0:
                    err_txt = (inst.stderr or inst.stdout or "").strip()
                    if "INSTALL_FAILED_USER_RESTRICTED" in err_txt:
                        self._adb("-s", serial, "push", str(APK_PATH), "/sdcard/Download/PocketCam.apk", timeout=20.0)
                        msg = "Install via USB blocked — pushed APK to Download/PocketCam.apk (tap on phone to install)"
                        self._install_blocked_serials[serial] = msg
                        return False, msg
                    if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in err_txt:
                        msg = "Signature mismatch on phone — uninstall old PocketCam first, then replug USB"
                        self._install_blocked_serials[serial] = msg
                        return False, msg
                    return False, f"APK install failed: {err_txt}"

            # Best-effort grants (non-fatal on Xiaomi HyperOS / MIUI)
            for perm in ("CAMERA", "RECORD_AUDIO", "POST_NOTIFICATIONS"):
                self._adb("-s", serial, "shell", "pm", "grant", ANDROID_PKG, f"android.permission.{perm}")
            self._setup_done_serial = serial

        # Ensure local ADB port forwards point to selected device serial
        fwd_list = self._adb("forward", "--list").stdout
        if self._forwarded_serial != serial or f"tcp:{CONTROL_PORT}" not in fwd_list:
            self._adb("forward", "--remove-all")
            self._adb("-s", serial, "forward", f"tcp:{VIDEO_PORT}", f"tcp:{VIDEO_PORT}")
            self._adb("-s", serial, "forward", f"tcp:{CONTROL_PORT}", f"tcp:{CONTROL_PORT}")
            self._adb("-s", serial, "forward", f"tcp:{SPOOL_PORT}", f"tcp:{SPOOL_PORT}")
            self._forwarded_serial = serial

        # If PocketCam isn't open on the phone, send ONE push notification per USB plug-in — NEVER force-open!
        if not is_phone_control_alive("127.0.0.1", CONTROL_PORT, timeout=0.35):
            if serial != self._prompted_usb_serial:
                self._prompted_usb_serial = serial
                self._adb(
                    "-s", serial, "shell", "am", "broadcast",
                    "--include-stopped-packages",
                    "-n", f"{ANDROID_PKG}/.UsbPromptReceiver",
                    "-a", f"{ANDROID_PKG}.USB_CONNECTED",
                )
            return False, "USB Connected — tap 'Start Webcam' notification on phone (or use normal USB/FTP)"

        return True, serial

    def _build_vf_chain(self) -> tuple[tuple, str]:
        rot = int(self.phone_state.get("userRotation", 0)) % 360
        mirror = bool(self.phone_state.get("mirror", False))
        w = int(self.phone_state.get("width", 1920))
        h = int(self.phone_state.get("height", 1080))
        sig = (rot, mirror, w, h)

        filters = []
        if rot == 90:
            filters.append("transpose=1")
        elif rot == 180:
            filters.append("hflip,vflip")
        elif rot == 270:
            filters.append("transpose=2")

        if mirror:
            filters.append("hflip")

        if rot in (90, 270) or w != 1920 or h != 1080:
            filters.append("scale=1920:1080:force_original_aspect_ratio=decrease")
            filters.append("pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=black")
        filters.append("format=yuv420p")
        return sig, ",".join(filters)

    def _start_ffmpeg(self, target_host: str):
        sig, vf = self._build_vf_chain()
        if self.ffmpeg_proc and self.ffmpeg_proc.poll() is None and self._active_vf_sig == sig:
            return

        self._stop_ffmpeg()
        self._active_vf_sig = sig
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "warning",
            "-fflags", "+nobuffer+discardcorrupt",
            "-flags", "low_delay",
            "-probesize", "65536",
            "-f", "h264",
            "-i", f"tcp://{target_host}:{VIDEO_PORT}",
            "-fps_mode", "passthrough",
            "-vf", vf,
            "-pix_fmt", "yuv420p",
            "-f", "rawvideo",
            f"tcp://127.0.0.1:{BRIDGE_PORT}",
        ]
        self.ffmpeg_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _stop_ffmpeg(self):
        if self.ffmpeg_proc and self.ffmpeg_proc.poll() is None:
            self.ffmpeg_proc.terminate()
            try:
                self.ffmpeg_proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self.ffmpeg_proc.kill()
        self.ffmpeg_proc = None
        self._active_vf_sig = None

    # ---- Control Channel & 4K Spool Receiver ----

    def _connect_control_reader(self, target_host: str):
        if self.ctrl_sock is not None:
            return
        try:
            s = socket.create_connection((target_host, CONTROL_PORT), timeout=1.0)
            s.settimeout(None)
            with self.ctrl_lock:
                self.ctrl_sock = s
            s.sendall(b"STATUS\n")
            threading.Thread(
                target=self._control_read_loop, args=(s, target_host), daemon=True
            ).start()
        except OSError:
            pass

    def _connect_spool_reader(self, target_host: str):
        if self.spool_sock is not None:
            return
        try:
            s = socket.create_connection((target_host, SPOOL_PORT), timeout=1.5)
            s.settimeout(None)
            self.spool_sock = s
            threading.Thread(
                target=self._spool_read_loop, args=(s,), daemon=True
            ).start()
        except OSError:
            pass

    def _spool_read_loop(self, sock: socket.socket):
        session_meta = None
        session_kind = "4k"
        incoming_dir = None
        audio_fp = None
        frames_list = []
        astro_count = 0

        try:
            while self.running and sock == self.spool_sock:
                hdr = recv_exact(sock, 13)
                pkt_type, param_i64, length = struct.unpack(">BqI", hdr)
                payload = recv_exact(sock, length) if length > 0 else b""

                if pkt_type == ord("P"):
                    continue

                elif pkt_type == ord("S"):
                    if audio_fp:
                        audio_fp.close()
                        audio_fp = None
                    session_kind = "4k"
                    meta = json.loads(payload.decode("utf-8"))
                    session_id = meta.get("sessionId", time.strftime("%Y%m%d_%H%M%S"))
                    session_meta = meta
                    incoming_dir = VIDEOS_DIR / f".incoming_{session_id}"
                    shutil.rmtree(incoming_dir, ignore_errors=True)
                    incoming_dir.mkdir(parents=True, exist_ok=True)
                    audio_fp = open(incoming_dir / "audio.pcm", "wb")
                    frames_list = []
                    self._emit_studio_event(
                        "spooling",
                        f"Recording 4K ({meta.get('width')}x{meta.get('height')}) — receiving & auto-cleaning phone...",
                        received_frames=0,
                    )

                elif pkt_type == ord("H"):
                    if audio_fp:
                        audio_fp.close()
                        audio_fp = None
                    session_kind = "astro"
                    meta = json.loads(payload.decode("utf-8"))
                    session_id = meta.get("sessionId", time.strftime("%Y%m%d_%H%M%S"))
                    session_meta = meta
                    incoming_dir = ASTRO_DIR / f".incoming_{session_id}"
                    shutil.rmtree(incoming_dir, ignore_errors=True)
                    incoming_dir.mkdir(parents=True, exist_ok=True)
                    (incoming_dir / "session.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
                    frames_list = []
                    astro_count = 0
                    self._emit_astro_event(
                        "capturing",
                        f"Astro {meta.get('astroMode', 'overnight').upper()} • Tier {meta.get('tier', 1)} ({meta.get('width')}x{meta.get('height')}) started...",
                        pct=0,
                        received_frames=0,
                    )

                elif pkt_type in (ord("R"), ord("K"), ord("Y")):
                    if incoming_dir is None:
                        continue
                    if len(payload) < 4:
                        continue
                    meta_len = struct.unpack(">I", payload[:4])[0]
                    if 4 + meta_len > len(payload):
                        continue
                    fmeta = json.loads(payload[4 : 4 + meta_len].decode("utf-8"))
                    body = payload[4 + meta_len :]
                    astro_count += 1
                    is_dark = (pkt_type == ord("K")) or bool(fmeta.get("isDark", False))
                    prefix = "dark" if is_dark else "light"
                    ext = ".rawz" if pkt_type in (ord("R"), ord("K")) else ".jpg"
                    stem = f"{prefix}_{astro_count:06d}"
                    (incoming_dir / f"{stem}{ext}").write_bytes(body)
                    (incoming_dir / f"{stem}.json").write_text(json.dumps(fmeta), encoding="utf-8")
                    temp_c = fmeta.get("batteryTempC", 30.0)
                    tgt = int((session_meta or {}).get("targetFrames", 0))
                    prog_pct = min(99, int(100 * astro_count / tgt)) if tgt > 0 else 0
                    self._emit_astro_event(
                        "capturing",
                        f"Streamed {prefix} frame {astro_count}" + (f"/{tgt}" if tgt > 0 else "") + f" ({temp_c:.1f}°C • Phone 0 MB)",
                        pct=prog_pct,
                        received_frames=astro_count,
                    )

                elif pkt_type == ord("A"):
                    if audio_fp and payload:
                        audio_fp.write(payload)

                elif pkt_type == ord("F"):
                    if incoming_dir is None:
                        session_kind = "4k"
                        session_id = time.strftime("%Y%m%d_%H%M%S")
                        session_meta = {
                            "sessionId": session_id,
                            "width": int(self.phone_state.get("studioWidth", 3840)),
                            "height": int(self.phone_state.get("studioHeight", 2160)),
                            "rotation": int(self.phone_state.get("userRotation", 0)),
                            "mirror": bool(self.phone_state.get("mirror", False)),
                            "sampleRate": 48000,
                        }
                        incoming_dir = VIDEOS_DIR / f".incoming_{session_id}"
                        incoming_dir.mkdir(parents=True, exist_ok=True)
                        audio_fp = open(incoming_dir / "audio.pcm", "wb")
                        frames_list = []

                    idx = len(frames_list) + 1
                    fpath = incoming_dir / f"frame_{idx:06d}.jpg"
                    fpath.write_bytes(payload)
                    frames_list.append((fpath.name, param_i64))
                    if idx % 4 == 0:
                        self._emit_studio_event(
                            "spooling",
                            f"Received {idx} raw 4K frames over USB (phone auto-cleaned)...",
                            received_frames=idx,
                        )

                elif pkt_type == ord("E"):
                    if audio_fp:
                        audio_fp.flush()
                        audio_fp.close()
                        audio_fp = None
                    if session_kind == "astro" and incoming_dir and astro_count > 0:
                        meta_copy = dict(session_meta or {})
                        dir_copy = incoming_dir
                        threading.Thread(
                            target=self._run_astro_processor,
                            args=(meta_copy, dir_copy, astro_count),
                            daemon=True,
                        ).start()
                    elif incoming_dir and frames_list:
                        meta_copy = dict(session_meta or {})
                        dir_copy = incoming_dir
                        flist_copy = list(frames_list)
                        threading.Thread(
                            target=self._master_4k_video,
                            args=(meta_copy, dir_copy, flist_copy),
                            daemon=True,
                        ).start()
                    else:
                        if session_kind == "astro":
                            self._emit_astro_event("error", "Astro session had 0 frames.")
                        else:
                            self._emit_studio_event("idle", "Recording had 0 frames.", received_frames=0)
                    session_meta = None
                    incoming_dir = None
                    frames_list = []
                    astro_count = 0

        except (EOFError, OSError):
            if audio_fp:
                try:
                    audio_fp.flush()
                    audio_fp.close()
                except Exception:
                    pass
                audio_fp = None
            if session_kind == "astro" and incoming_dir and astro_count >= 1:
                print(
                    f"[astro] Spool disconnected unexpectedly after {astro_count} frames — auto-recovering & processing captured data!",
                    flush=True,
                )
                meta_copy = dict(session_meta or {})
                dir_copy = incoming_dir
                cnt_copy = astro_count
                threading.Thread(
                    target=self._run_astro_processor,
                    args=(meta_copy, dir_copy, cnt_copy),
                    daemon=True,
                ).start()
                incoming_dir = None
                astro_count = 0
            elif session_kind == "4k" and incoming_dir and len(frames_list) >= 5:
                print(
                    f"[4k_studio] Spool disconnected unexpectedly after {len(frames_list)} frames — auto-recovering 4K video!",
                    flush=True,
                )
                meta_copy = dict(session_meta or {})
                dir_copy = incoming_dir
                flist_copy = list(frames_list)
                threading.Thread(
                    target=self._master_4k_video,
                    args=(meta_copy, dir_copy, flist_copy),
                    daemon=True,
                ).start()
                incoming_dir = None
                frames_list = []
        finally:
            if audio_fp:
                try:
                    audio_fp.close()
                except Exception:
                    pass
            if self.spool_sock == sock:
                self.spool_sock = None

    def _run_astro_processor(self, meta: dict, spool_dir: Path, frame_count: int):
        """Launch scientific Astro stacking / timelapse engine inside isolated .venv."""
        py_bin = str(VENV_PYTHON) if VENV_PYTHON.exists() else sys.executable
        if not ASTRO_PROCESSOR.exists():
            self._emit_astro_event("error", f"Missing {ASTRO_PROCESSOR}")
            return

        self._emit_astro_event(
            "processing",
            f"Processing {frame_count} astro frames on laptop...",
            pct=2,
            received_frames=frame_count,
        )
        cmd = [
            py_bin,
            str(ASTRO_PROCESSOR),
            "--session-dir",
            str(spool_dir),
            "--out-dir",
            str(ASTRO_DIR),
            "--social-dir",
            str(SOCIAL_DIR),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            last_out_path = ""
            last_photo_path = ""
            last_video_path = ""
            last_trails_path = ""
            has_social = False
            if proc.stdout:
                for line in proc.stdout:
                    s = line.strip()
                    if s.startswith("PROGRESS "):
                        parts = s.split(" ", 2)
                        pct = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 50
                        msg = parts[2] if len(parts) > 2 else "Processing..."
                        self._emit_astro_event("processing", msg, pct=pct, received_frames=frame_count)
                    elif s.startswith("{"):
                        try:
                            res_obj = json.loads(s)
                            outs = res_obj.get("outputs", {})
                            last_photo_path = outs.get("jpg", "") or ""
                            last_video_path = outs.get("timelapseMp4", "") or ""
                            last_trails_path = outs.get("starTrailsJpg", "") or ""
                            has_social = any(k in outs for k in ("socialPhoto", "socialVideo", "socialTrails"))
                            last_out_path = last_photo_path or last_video_path or last_trails_path or outs.get("masterDark") or ""
                        except Exception:
                            pass
            _, stderr_txt = proc.communicate()
            if proc.returncode != 0:
                err = (stderr_txt or "").strip() or "Astro processing failed"
                self._emit_astro_event("error", f"Astro error: {err}", pct=0)
                return

            parts_ready = []
            if last_photo_path:
                parts_ready.append("Photo")
            if last_video_path:
                parts_ready.append("4K Timelapse")
            if last_trails_path:
                parts_ready.append("Star-Trails")
            if has_social:
                parts_ready.append("Social Ready")
            if parts_ready:
                done_msg = f"Astro complete! {' + '.join(parts_ready)} ready"
            else:
                done_msg = f"Astro complete! Saved to {Path(last_out_path).name if last_out_path else ASTRO_DIR}"
            self._emit_astro_event(
                "done",
                done_msg,
                pct=100,
                received_frames=frame_count,
                last_output=last_out_path,
                last_photo=last_photo_path or None,
                last_video=last_video_path or None,
                last_trails=last_trails_path or None,
            )
            if shutil.which("notify-send"):
                try:
                    subprocess.Popen(
                        ["notify-send", "PocketCam Astrophotography Ready", done_msg],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    pass
        except Exception as e:
            self._emit_astro_event("error", f"Astro runner failed: {e}", pct=0)

    def _master_4k_video(self, meta: dict, spool_dir: Path, frames_list: list[tuple[str, int]]):
        """High-quality FFmpeg 4K Studio Mastering on Laptop CPU/GPU."""
        num_frames = len(frames_list)
        session_id = meta.get("sessionId", time.strftime("%Y%m%d_%H%M%S"))
        out_mp4 = VIDEOS_DIR / f"PocketCam_4K_{session_id}.mp4"
        tmp_mp4 = spool_dir / "master_render.mp4"
        hw_enc = select_hw_encoder()
        enc_label = {"h264_nvenc": "NVIDIA NVENC GPU", "h264_vaapi": "VAAPI GPU"}.get(hw_enc, "CPU Fast H.264")

        self._emit_studio_event(
            "mastering",
            f"Mastering {num_frames} 4K frames via {enc_label} into {out_mp4.name}...",
            received_frames=num_frames,
        )
        print(f"[4k_studio] Mastering {num_frames} frames ({enc_label}) -> {out_mp4}", flush=True)

        try:
            durations = []
            for i in range(num_frames - 1):
                dt = (frames_list[i + 1][1] - frames_list[i][1]) / 1_000_000_000.0
                if dt < 0.015 or dt > 0.5:
                    dt = 1.0 / 24.0
                durations.append(dt)
            median_dt = sorted(durations)[len(durations) // 2] if durations else (1.0 / 24.0)
            durations.append(median_dt)

            total_dur = sum(durations)
            avg_fps = num_frames / max(0.1, total_dur)
            target_fps = 30 if avg_fps >= 26.5 else 24

            concat_path = spool_dir / "frames.ffconcat"
            with open(concat_path, "w", encoding="utf-8") as cf:
                cf.write("ffconcat version 1.0\n")
                for (fname, _ts), dur in zip(frames_list, durations):
                    cf.write(f"file '{fname}'\n")
                    cf.write(f"duration {dur:.6f}\n")
                cf.write(f"file '{frames_list[-1][0]}'\n")

            rot = int(meta.get("rotation", 0)) % 360
            mirror = bool(meta.get("mirror", False))
            vf_parts = []
            if rot == 90:
                vf_parts.append("transpose=1")
            elif rot == 180:
                vf_parts.append("hflip,vflip")
            elif rot == 270:
                vf_parts.append("transpose=2")
            if mirror:
                vf_parts.append("hflip")

            vf_parts.append(f"fps={target_fps}")
            vf_parts.append("format=yuv420p")
            vf_str = ",".join(vf_parts)

            audio_pcm = spool_dir / "audio.pcm"
            has_audio = audio_pcm.exists() and audio_pcm.stat().st_size > 1024
            sample_rate = int(meta.get("sampleRate", 48000))

            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_path)]
            if has_audio:
                cmd += ["-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "-i", str(audio_pcm)]

            cmd += ["-vf", vf_str]
            if hw_enc == "h264_nvenc":
                cmd += [
                    "-c:v", "h264_nvenc",
                    "-preset", "p6",
                    "-tune", "hq",
                    "-rc", "vbr",
                    "-cq", "18",
                    "-b:v", "0",
                    "-profile:v", "high",
                    "-pix_fmt", "yuv420p",
                ]
            elif hw_enc == "h264_vaapi":
                cmd += [
                    "-vaapi_device", "/dev/dri/renderD128",
                    "-vf", f"{vf_str},format=nv12,hwupload",
                    "-c:v", "h264_vaapi",
                    "-qp", "18",
                ]
            else:
                cmd += [
                    "-c:v", "libx264",
                    "-preset", "fast",
                    "-crf", "18",
                    "-profile:v", "high",
                    "-level", "5.1",
                    "-pix_fmt", "yuv420p",
                ]

            if has_audio:
                cmd += ["-c:a", "aac", "-b:a", "256k", "-shortest"]
            cmd += ["-movflags", "+faststart", str(tmp_mp4)]

            # Run render + atomic move + cleanup inside a detached shell so service restarts never abort an active render
            quoted_ff = " ".join(shlex.quote(x) for x in cmd)
            post_sh = (
                f"{quoted_ff} && "
                f"mv -f {shlex.quote(str(tmp_mp4))} {shlex.quote(str(out_mp4))} && "
                f"rm -rf {shlex.quote(str(spool_dir))} && "
                f"(notify-send 'PocketCam 4K Video Ready' {shlex.quote('Saved ' + out_mp4.name)} >/dev/null 2>&1 || true)"
            )
            proc = subprocess.Popen(
                ["sh", "-c", post_sh],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            _, stderr_txt = proc.communicate()
            if proc.returncode != 0 or not out_mp4.exists():
                err = (stderr_txt or "").strip() or "FFmpeg render failed"
                self._emit_studio_event("error", f"Master render failed: {err}")
                print(f"[4k_studio] ERROR: {err}", flush=True)
                return

            size_mb = out_mp4.stat().st_size / (1024 * 1024)
            msg = f"Saved 4K Master: {out_mp4.name} ({size_mb:.1f} MB) in {VIDEOS_DIR}"
            self._emit_studio_event("done", msg, received_frames=num_frames, last_video=str(out_mp4))
            print(f"[4k_studio] {msg}", flush=True)
        except Exception as e:
            self._emit_studio_event("error", f"Mastering error: {e}")

    def _control_read_loop(self, sock: socket.socket, target_host: str):
        buf = b""
        try:
            while self.running and sock == self.ctrl_sock:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode("utf-8", errors="ignore").strip()
                    if not text:
                        continue
                    try:
                        data = json.loads(text)
                        old_sig, _ = self._build_vf_chain()
                        self.phone_state.update(data)
                        new_sig, _ = self._build_vf_chain()
                        if self.on_phone_state_cb:
                            self.on_phone_state_cb(dict(self.phone_state))
                        if self.phone_state.get("studioRecording") or self.phone_state.get("astroActive"):
                            self._stop_ffmpeg()
                        elif old_sig != new_sig and self.ffmpeg_proc is not None:
                            self._start_ffmpeg(target_host)
                    except json.JSONDecodeError:
                        pass
        except OSError:
            pass
        finally:
            with self.ctrl_lock:
                if self.ctrl_sock == sock:
                    self.ctrl_sock = None

    def _close_ctrl(self):
        with self.ctrl_lock:
            s = self.ctrl_sock
            self.ctrl_sock = None
        if s:
            try:
                s.close()
            except OSError:
                pass

    def _close_spool(self):
        s = self.spool_sock
        self.spool_sock = None
        if s:
            try:
                s.close()
            except OSError:
                pass

    def _SupervisorLoop(self):
        usb_serial = ""
        last_wake_ts = 0.0
        while self.running:
            try:
                if not self._ensure_bridge():
                    time.sleep(1.5)
                    continue

                if self.mode == "usb":
                    if self.ctrl_sock is None:
                        ok, info = self._prepare_usb_device()
                        if not ok:
                            self._close_ctrl()
                            self._close_spool()
                            self._stop_ffmpeg()
                            self._emit_status("waiting", info)
                            time.sleep(1.2)
                            continue
                        usb_serial = info
                    target_host = "127.0.0.1"
                    conn_label = f"USB ({usb_serial})"
                else:
                    if not self.wifi_host:
                        self._emit_status("waiting", "Enter your phone's Wi-Fi IP address")
                        time.sleep(1.0)
                        continue
                    target_host = self.wifi_host
                    if self.ctrl_sock is None and not is_port_open(target_host, CONTROL_PORT, timeout=0.8):
                        self._close_ctrl()
                        self._close_spool()
                        self._stop_ffmpeg()
                        self._emit_status("waiting", f"Waiting for {target_host}:{VIDEO_PORT}...")
                        time.sleep(1.5)
                        continue
                    conn_label = f"Wi-Fi ({target_host})"

                self._connect_control_reader(target_host)
                self._connect_spool_reader(target_host)

                cur_mode = self.phone_state.get("mode", "webcam")
                is_4k_mode = cur_mode == "4k_studio"
                is_astro_mode = cur_mode == "astro"
                is_4k_rec = bool(self.phone_state.get("studioRecording", False))
                is_astro_act = bool(self.phone_state.get("astroActive", False))

                if is_astro_act:
                    self._stop_ffmpeg()
                    cap = self.phone_state.get("astroCaptured", 0)
                    snt = self.phone_state.get("astroSent", 0)
                    tgt = self.phone_state.get("astroTargetFrames", 0)
                    rem_s = int(self.phone_state.get("astroRemainingSec", -1))
                    temp_c = self.phone_state.get("astroTempC", 30.0)
                    tgt_s = f"/{tgt}" if tgt > 0 else ""
                    rem_txt = ""
                    if self.phone_state.get("astroAutoStopMode") == "dawn":
                        rem_txt = " • Till Dawn (Auto Sunrise)"
                    elif rem_s >= 0:
                        rh, rem_r = divmod(rem_s, 3600)
                        rm, rs = divmod(rem_r, 60)
                        rem_txt = f" • Left {rh:02d}:{rm:02d}:{rs:02d}"
                    self._emit_status(
                        "astro_rec",
                        f"ASTRO CAPTURE • {conn_label} • Frame {cap}{tgt_s} (Sent {snt}){rem_txt} • {temp_c:.1f}°C • Phone 0 MB"
                    )
                    time.sleep(0.5)
                    continue

                if is_4k_rec:
                    self._stop_ffmpeg()
                    cap = self.phone_state.get("captured4k", 0)
                    snt = self.phone_state.get("sent4k", 0)
                    sw = self.phone_state.get("studioWidth", 3840)
                    sh = self.phone_state.get("studioHeight", 2160)
                    self._emit_status(
                        "rec4k",
                        f"REC 4K STUDIO ({sw}x{sh}) • {conn_label} • Captured {cap} / Cleaned {snt}"
                    )
                    time.sleep(0.5)
                    continue

                if not self.phone_state.get("streaming", True):
                    self._stop_ffmpeg()
                    self.send_command("RESTART")
                    self._emit_status("waiting", "Camera paused on phone (unlock or tap PocketCam on phone)...")
                    time.sleep(1.2)
                    continue

                if self.ffmpeg_proc is None or self.ffmpeg_proc.poll() is not None:
                    self._start_ffmpeg(target_host)
                    self.send_command("KEYFRAME")

                cam_txt = "Rear" if self.phone_state.get("facing") == "back" else "Front"
                if is_astro_mode:
                    tier = self.phone_state.get("astroTier", 2)
                    rw = self.phone_state.get("rawWidth", 3840)
                    rh = self.phone_state.get("rawHeight", 2160)
                    npf = self.phone_state.get("npfRecSec", 6.0)
                    self._emit_status(
                        "astro",
                        f"ASTRO MODE (Tier {tier} {rw}x{rh} • NPF {npf:.1f}s) • {conn_label} • {cam_txt} Star Focus Active"
                    )
                elif is_4k_mode:
                    sw = self.phone_state.get("studioWidth", 3840)
                    sh = self.phone_state.get("studioHeight", 2160)
                    self._emit_status(
                        "mode4k",
                        f"4K STUDIO MODE ({sw}x{sh} Ready) • {conn_label} • {cam_txt} Viewfinder Active"
                    )
                else:
                    res_txt = f"{self.phone_state['width']}x{self.phone_state['height']}"
                    self._emit_status("live", f"LIVE WEBCAM • {conn_label} • {cam_txt} {res_txt} → {VIDEO_DEV}")
                time.sleep(1.0)
            except Exception as e:
                print(f"[supervisor] Recovered from error: {e}", flush=True)
                traceback.print_exc()
                time.sleep(1.5)


def get_systemd_unit_path() -> Path:
    return Path.home() / ".config/systemd/user/pocketcam.service"


def is_autostart_enabled() -> bool:
    res = subprocess.run(
        ["systemctl", "--user", "is-enabled", "pocketcam.service"],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0 and "enabled" in res.stdout


def set_autostart_enabled(enable: bool) -> tuple[bool, str]:
    unit_path = get_systemd_unit_path()
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    if enable:
        unit_content = f"""[Unit]
Description=PocketCam Auto-USB Smartphone Webcam & 4K Studio Service
After=default.target

[Service]
Type=simple
KillMode=process
ExecStart=/usr/bin/python3 {Path(__file__).resolve()} --daemon
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
"""
        unit_path.write_text(unit_content, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        res = subprocess.run(
            ["systemctl", "--user", "enable", "pocketcam.service"],
            capture_output=True,
            text=True,
        )
        return (res.returncode == 0), (res.stderr.strip() or "Enabled background USB auto-connect.")
    else:
        subprocess.run(["systemctl", "--user", "disable", "--now", "pocketcam.service"], check=False)
        return True, "Disabled background auto-connect."


def run_daemon():
    ctrl = StreamController(
        on_status_cb=lambda code, msg: print(f"[{code}] {msg}", flush=True),
        on_studio_event_cb=lambda st: print(f"[studio:{st['phase']}] {st['message']}", flush=True),
        on_astro_event_cb=lambda st: print(f"[astro:{st['phase']}] ({st.get('pct', 0)}%) {st['message']}", flush=True),
    )

    def _sig(_s, _f):
        ctrl.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    ctrl.start()
    while True:
        time.sleep(2.0)


def run_gui():
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk, Gdk

    daemon_was_active = (
        subprocess.run(
            ["systemctl", "--user", "is-active", "pocketcam.service"],
            capture_output=True, text=True
        ).stdout.strip() == "active"
    )
    if daemon_was_active:
        subprocess.run(["systemctl", "--user", "stop", "pocketcam.service"], check=False)

    css = b"""
    window { background-color: #0f172a; color: #f8fafc; }
    .card { background-color: #1e293b; border-radius: 12px; padding: 14px; }
    .card-4k { background-color: #1e1b4b; border: 1px solid #7c3aed; border-radius: 12px; padding: 14px; }
    .card-astro { background-color: #091326; border: 1px solid #0284c7; border-radius: 12px; padding: 14px; }
    .title-lbl { font-size: 18px; font-weight: bold; color: #f8fafc; }
    .sub-lbl { font-size: 12px; color: #94a3b8; }
    .badge-live { background-color: #059669; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-4k   { background-color: #7c3aed; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-astro { background-color: #0284c7; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-rec  { background-color: #dc2626; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-wait { background-color: #d97706; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-err  { background-color: #dc2626; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .rec-btn    { background: #dc2626; color: #ffffff; font-weight: bold; border-radius: 8px; padding: 8px; }
    .astro-btn  { background: #0284c7; color: #ffffff; font-weight: bold; border-radius: 8px; padding: 8px; }
    .card-residual { background-color: #292012; border: 1px solid #f59e0b; border-radius: 12px; padding: 12px; }
    .btn-clean  { background: #d97706; color: #ffffff; font-weight: bold; border-radius: 8px; padding: 8px 12px; }
    .btn-clean:hover { background: #b45309; }
    """
    provider = Gtk.CssProvider()
    provider.load_from_data(css)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )

    win = Gtk.Window(title="PocketCam — Webcam, 4K Studio & Scientific Astro")
    win.set_default_size(560, 720)
    win.set_border_width(14)
    win.set_position(Gtk.WindowPosition.CENTER)

    settings = Gtk.Settings.get_default()
    if settings:
        settings.set_property("gtk-application-prefer-dark-theme", True)

    updating_ui = {"flag": False}
    ctrl = StreamController()

    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    win.add(scroll)

    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    scroll.add(vbox)

    # Header
    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    lbl_title = Gtk.Label(label="PocketCam", xalign=0)
    lbl_title.get_style_context().add_class("title-lbl")
    lbl_sub = Gtk.Label(label=f"Webcam ({VIDEO_DEV}) + 4K Studio ({VIDEOS_DIR})", xalign=0)
    lbl_sub.get_style_context().add_class("sub-lbl")
    title_box.pack_start(lbl_title, False, False, 0)
    title_box.pack_start(lbl_sub, False, False, 0)
    hdr.pack_start(title_box, True, True, 0)

    btn_preview = Gtk.Button(label="Preview Viewfinder")
    btn_notify = Gtk.Button(label="Notify Phone")
    btn_notify.set_tooltip_text("Send 'Start Webcam?' push notification to USB-connected phone")
    btn_notify.connect("clicked", lambda _b: ctrl.send_phone_prompt())
    hdr.pack_end(btn_preview, False, False, 0)
    hdr.pack_end(btn_notify, False, False, 0)
    vbox.pack_start(hdr, False, False, 0)

    # Synced Mode Switcher (Webcam vs 4K Studio vs Scientific Astro)
    mode_switch_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    mode_switch_card.get_style_context().add_class("card")
    btn_tab_webcam = Gtk.ToggleButton(label="Live Webcam (1080p)")
    btn_tab_webcam.set_active(True)
    btn_tab_4k = Gtk.ToggleButton(label="4K Studio")
    btn_tab_astro = Gtk.ToggleButton(label="Astro (Scientific)")
    mode_switch_card.pack_start(btn_tab_webcam, True, True, 0)
    mode_switch_card.pack_start(btn_tab_4k, True, True, 0)
    mode_switch_card.pack_start(btn_tab_astro, True, True, 0)
    vbox.pack_start(mode_switch_card, False, False, 0)

    # Multi-phone USB Device Selector (auto-shows when >1 ADB device connected)
    device_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    device_row.get_style_context().add_class("card")
    device_row.pack_start(Gtk.Label(label="USB Phone:"), False, False, 0)
    combo_devices = Gtk.ComboBoxText()
    device_row.pack_start(combo_devices, True, True, 0)
    vbox.pack_start(device_row, False, False, 0)

    # Status Banner Card
    status_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    status_card.get_style_context().add_class("card")
    lbl_status = Gtk.Label(label="Starting...", xalign=0)
    lbl_status.set_line_wrap(True)
    lbl_status.get_style_context().add_class("badge-wait")
    status_card.pack_start(lbl_status, False, False, 0)

    btn_enable_v4l2 = Gtk.Button(label="Enable Virtual Webcam Driver (One-Time Setup)")
    status_card.pack_start(btn_enable_v4l2, False, False, 0)
    vbox.pack_start(status_card, False, False, 0)

    # Residual Raw/Temp Storage Banner (auto-shows when previous session residuals exist)
    residual_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    residual_card.get_style_context().add_class("card-residual")
    lbl_residual = Gtk.Label(label="Checking previous session residual files...", xalign=0)
    lbl_residual.set_line_wrap(True)
    btn_clean_residual = Gtk.Button(label="🧹 Clean Residual")
    btn_clean_residual.get_style_context().add_class("btn-clean")
    residual_card.pack_start(lbl_residual, True, True, 0)
    residual_card.pack_end(btn_clean_residual, False, False, 0)
    vbox.pack_start(residual_card, False, False, 0)
    cleaning_state = {"busy": False}

    # 4K Studio Capture Panel (auto-reveals when Phone or Laptop selects 4K Mode!)
    studio_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    studio_box.get_style_context().add_class("card-4k")

    lbl_4k_hdr = Gtk.Label(xalign=0)
    lbl_4k_hdr.set_markup(
        "<b>4K Studio Recorder (3840×2160 + Hardware OIS)</b>\n"
        "<span size='small' foreground='#cbd5e1'>"
        "Streams raw 4K Photo-ISP frames over USB, auto-cleans phone, and masters CRF-14 4K MP4 on laptop."
        "</span>"
    )
    lbl_4k_hdr.set_line_wrap(True)
    studio_box.pack_start(lbl_4k_hdr, False, False, 0)

    lbl_studio_prog = Gtk.Label(label=f"Output folder: {VIDEOS_DIR}", xalign=0)
    lbl_studio_prog.set_line_wrap(True)
    studio_box.pack_start(lbl_studio_prog, False, False, 0)

    rec_btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_rec_4k = Gtk.Button(label="●  Record 4K Studio Video")
    btn_rec_4k.get_style_context().add_class("rec-btn")
    btn_open_folder = Gtk.Button(label="Open Videos Folder")
    btn_play_last = Gtk.Button(label="Play Latest 4K")
    btn_play_last.set_sensitive(False)

    rec_btn_row.pack_start(btn_rec_4k, True, True, 0)
    rec_btn_row.pack_start(btn_open_folder, False, False, 0)
    rec_btn_row.pack_start(btn_play_last, False, False, 0)
    studio_box.pack_start(rec_btn_row, False, False, 0)
    vbox.pack_start(studio_box, False, False, 0)

    # Scientific Astrophotography Panel (auto-reveals when Phone or Laptop selects Astro Mode)
    astro_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    astro_box.get_style_context().add_class("card-astro")

    lbl_astro_hdr = Gtk.Label(xalign=0)
    lbl_astro_hdr.set_markup(
        "<b>Scientific Astrophotography Suite (Dumb-Sensor RAW -> Laptop Pipeline)</b>\n"
        "<span size='small' foreground='#7dd3fc'>"
        "Streams calibrated linear RAW frames over USB (0 MB on phone), aligns stars, rejects planes/clouds, and removes city light pollution."
        "</span>"
    )
    lbl_astro_hdr.set_line_wrap(True)
    astro_box.pack_start(lbl_astro_hdr, False, False, 0)

    lbl_astro_caps = Gtk.Label(label="Sensor: Probing Camera2 capabilities...", xalign=0)
    lbl_astro_caps.set_line_wrap(True)
    astro_box.pack_start(lbl_astro_caps, False, False, 0)

    a_mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_astro_auto = Gtk.ToggleButton(label="✨ Auto (Guided Wizard)")
    btn_astro_manual = Gtk.ToggleButton(label="⚙ Manual Controls")
    btn_astro_auto.set_active(True)
    btn_astro_auto.get_style_context().add_class("tab-btn")
    btn_astro_manual.get_style_context().add_class("tab-btn")
    a_mode_row.pack_start(btn_astro_auto, True, True, 0)
    a_mode_row.pack_start(btn_astro_manual, True, True, 0)
    astro_box.pack_start(a_mode_row, False, False, 0)

    a_row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    a_row1.pack_start(Gtk.Label(label="Mode:"), False, False, 0)
    combo_astro_mode = Gtk.ComboBoxText()
    combo_astro_mode.append("overnight", "Overnight Triple (Deep-Sky Photo + 4K Timelapse + Star-Trails)")
    combo_astro_mode.append("photo", "Deep-Sky Astro Photo + Star-Trails")
    combo_astro_mode.append("timelapse", "City-Clean 4K Night Timelapse + Star-Trails")
    combo_astro_mode.set_active_id("overnight")
    a_row1.pack_start(combo_astro_mode, True, True, 0)
    astro_box.pack_start(a_row1, False, False, 0)

    a_stop_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    a_stop_row.pack_start(Gtk.Label(label="Auto-Stop:"), False, False, 0)
    combo_autostop = Gtk.ComboBoxText()
    combo_autostop.append("dawn", "Till Dawn (Auto Sunrise)")
    combo_autostop.append("clock", "Stop at Clock Time")
    combo_autostop.append("timer", "Stop after Duration")
    combo_autostop.append("frames", "Stop after Frames")
    combo_autostop.append("manual", "Manual Stop")
    combo_autostop.set_active_id("dawn")
    a_stop_row.pack_start(combo_autostop, True, True, 0)
    a_stop_row.pack_start(Gtk.Label(label="Clock:"), False, False, 0)
    entry_stop_time = Gtk.Entry()
    entry_stop_time.set_text("05:15")
    entry_stop_time.set_width_chars(6)
    entry_stop_time.set_sensitive(False)
    entry_stop_time.set_tooltip_text("24h stop time (e.g. 05:15 = 5:15 AM next morning)")
    a_stop_row.pack_start(entry_stop_time, False, False, 0)
    astro_box.pack_start(a_stop_row, False, False, 0)

    lbl_auto_summary = Gtk.Label(xalign=0)
    lbl_auto_summary.set_line_wrap(True)
    lbl_auto_summary.set_markup(
        "<span foreground='#38BDF8'><b>Auto Mode Active:</b></span> Optimal Exposure, ISO &amp; Infinity Focus are auto-tuned for your sensor. "
        "Click Start below for the step-by-step Dark Calibration &amp; Sky Wizard."
    )
    astro_box.pack_start(lbl_auto_summary, False, False, 0)

    a_grid = Gtk.Grid(column_spacing=10, row_spacing=6)
    a_grid.attach(Gtk.Label(label="Exposure (s):", xalign=0), 0, 0, 1, 1)
    spin_astro_exp = Gtk.SpinButton.new_with_range(0.1, 30.0, 0.5)
    spin_astro_exp.set_digits(1)
    spin_astro_exp.set_value(8.0)
    a_grid.attach(spin_astro_exp, 1, 0, 1, 1)

    a_grid.attach(Gtk.Label(label="ISO:", xalign=0), 2, 0, 1, 1)
    spin_astro_iso = Gtk.SpinButton.new_with_range(50, 6400, 100)
    spin_astro_iso.set_value(1200)
    a_grid.attach(spin_astro_iso, 3, 0, 1, 1)

    a_grid.attach(Gtk.Label(label="Focus (0=Inf):", xalign=0), 0, 1, 1, 1)
    spin_astro_focus = Gtk.SpinButton.new_with_range(0.0, 0.5, 0.01)
    spin_astro_focus.set_digits(2)
    spin_astro_focus.set_value(0.0)
    a_grid.attach(spin_astro_focus, 1, 1, 1, 1)

    btn_focus_assist = Gtk.ToggleButton(label="4x Star Focus Assist")
    a_grid.attach(btn_focus_assist, 2, 1, 2, 1)

    a_grid.attach(Gtk.Label(label="Target Frames (0=Unlim):", xalign=0), 0, 2, 1, 1)
    spin_astro_frames = Gtk.SpinButton.new_with_range(0, 2000, 10)
    spin_astro_frames.set_value(150)
    a_grid.attach(spin_astro_frames, 1, 2, 1, 1)

    a_grid.attach(Gtk.Label(label="Duration (min):", xalign=0), 2, 2, 1, 1)
    spin_astro_dur = Gtk.SpinButton.new_with_range(0, 720, 15)
    spin_astro_dur.set_value(240)
    a_grid.attach(spin_astro_dur, 3, 2, 1, 1)

    a_grid.attach(Gtk.Label(label="TL Burst:", xalign=0), 0, 3, 1, 1)
    spin_astro_burst = Gtk.SpinButton.new_with_range(1, 8, 1)
    spin_astro_burst.set_value(2)
    a_grid.attach(spin_astro_burst, 1, 3, 1, 1)

    a_grid.attach(Gtk.Label(label="Interval (s):", xalign=0), 2, 3, 1, 1)
    spin_astro_interval = Gtk.SpinButton.new_with_range(0, 120, 1)
    spin_astro_interval.set_value(0)
    a_grid.attach(spin_astro_interval, 3, 3, 1, 1)
    astro_box.pack_start(a_grid, False, False, 0)

    a_opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    chk_astro_dawn = Gtk.CheckButton(label="Dawn Stop")
    chk_astro_dawn.set_active(True)
    chk_astro_autoclean = Gtk.CheckButton(label="Auto-clean raw")
    chk_astro_autoclean.set_active(True)
    chk_astro_trails = Gtk.CheckButton(label="Star-Trails")
    chk_astro_trails.set_active(True)
    chk_astro_psf = Gtk.CheckButton(label="PSF Sharpen")
    chk_astro_psf.set_active(True)
    a_opts.pack_start(chk_astro_dawn, False, False, 0)
    a_opts.pack_start(chk_astro_autoclean, True, True, 0)
    a_opts.pack_start(chk_astro_trails, False, False, 0)
    a_opts.pack_start(chk_astro_psf, False, False, 0)
    astro_box.pack_start(a_opts, False, False, 0)

    wizard_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    wizard_card.get_style_context().add_class("card")
    lbl_wizard_title = Gtk.Label(xalign=0)
    lbl_wizard_title.set_markup("<b>Guided Step</b>")
    wizard_card.pack_start(lbl_wizard_title, False, False, 0)
    lbl_wizard_body = Gtk.Label(xalign=0)
    lbl_wizard_body.set_line_wrap(True)
    wizard_card.pack_start(lbl_wizard_body, False, False, 0)
    w_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_wizard_primary = Gtk.Button(label="✓ Lens Covered — Capture Darks")
    btn_wizard_primary.get_style_context().add_class("astro-btn")
    btn_wizard_secondary = Gtk.Button(label="Skip Darks")
    btn_wizard_cancel = Gtk.Button(label="Cancel")
    w_btns.pack_start(btn_wizard_primary, True, True, 0)
    w_btns.pack_start(btn_wizard_secondary, False, False, 0)
    w_btns.pack_start(btn_wizard_cancel, False, False, 0)
    wizard_card.pack_start(w_btns, False, False, 0)
    astro_box.pack_start(wizard_card, False, False, 0)

    prog_astro = Gtk.ProgressBar()
    prog_astro.set_show_text(True)
    prog_astro.set_text(f"Ready — Outputs save to {ASTRO_DIR}")
    astro_box.pack_start(prog_astro, False, False, 0)

    a_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_astro_darks = Gtk.Button(label="Capture 10 Darks")
    btn_astro_start = Gtk.Button(label="★ Start Auto Astro (Guided)")
    btn_astro_start.get_style_context().add_class("astro-btn")
    a_btns.pack_start(btn_astro_darks, False, False, 0)
    a_btns.pack_start(btn_astro_start, True, True, 0)
    astro_box.pack_start(a_btns, False, False, 0)

    a_out_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_astro_photo = Gtk.Button(label="★ Photo")
    btn_astro_video = Gtk.Button(label="▶ 4K Video")
    btn_astro_trails = Gtk.Button(label="☄ Star-Trails")
    btn_astro_folder = Gtk.Button(label="Raw")
    btn_astro_social = Gtk.Button(label="Social")

    def _latest_match(pattern: str) -> str:
        if not ASTRO_DIR.exists():
            return ""
        matches = sorted(ASTRO_DIR.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
        return str(matches[0]) if matches else ""

    ctrl.astro_status["last_photo"] = _latest_match("PocketCam_Astro_*_final.jpg")
    ctrl.astro_status["last_video"] = _latest_match("PocketCam_AstroTimelapse_*.mp4")
    ctrl.astro_status["last_trails"] = _latest_match("PocketCam_StarTrails_*.jpg")
    btn_astro_photo.set_sensitive(bool(ctrl.astro_status["last_photo"]))
    btn_astro_video.set_sensitive(bool(ctrl.astro_status["last_video"]))
    btn_astro_trails.set_sensitive(bool(ctrl.astro_status["last_trails"]))

    a_out_btns.pack_start(btn_astro_photo, True, True, 0)
    a_out_btns.pack_start(btn_astro_video, True, True, 0)
    a_out_btns.pack_start(btn_astro_trails, True, True, 0)
    a_out_btns.pack_start(btn_astro_folder, False, False, 0)
    a_out_btns.pack_start(btn_astro_social, False, False, 0)
    astro_box.pack_start(a_out_btns, False, False, 0)

    vbox.pack_start(astro_box, False, False, 0)

    # Connection Mode Card
    conn_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    conn_card.get_style_context().add_class("card")
    lbl_conn_hdr = Gtk.Label(xalign=0)
    lbl_conn_hdr.set_markup("<b>Connection Method</b>")
    conn_card.pack_start(lbl_conn_hdr, False, False, 0)

    mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    rb_usb = Gtk.RadioButton.new_with_label_from_widget(None, "USB Cable (Auto)")
    rb_wifi = Gtk.RadioButton.new_with_label_from_widget(rb_usb, "Wi-Fi IP:")
    entry_ip = Gtk.Entry()
    entry_ip.set_placeholder_text("192.168.1.x")
    entry_ip.set_width_chars(13)
    entry_ip.set_sensitive(False)
    btn_wifi_go = Gtk.Button(label="Connect")
    btn_wifi_go.set_sensitive(False)

    mode_row.pack_start(rb_usb, False, False, 0)
    mode_row.pack_start(rb_wifi, False, False, 0)
    mode_row.pack_start(entry_ip, True, True, 0)
    mode_row.pack_start(btn_wifi_go, False, False, 0)
    conn_card.pack_start(mode_row, False, False, 0)
    vbox.pack_start(conn_card, False, False, 0)

    # Camera Controls Card
    cam_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    cam_card.get_style_context().add_class("card")
    lbl_cam_hdr = Gtk.Label(xalign=0)
    lbl_cam_hdr.set_markup("<b>Camera Controls</b> <span size='small' foreground='#94a3b8'>(Two-Way Synced with Phone)</span>")
    cam_card.pack_start(lbl_cam_hdr, False, False, 0)

    row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_rear = Gtk.Button(label="Rear Lens")
    btn_front = Gtk.Button(label="Front Lens")
    btn_1080 = Gtk.Button(label="1080p")
    btn_720 = Gtk.Button(label="720p")
    for b in (btn_rear, btn_front, btn_1080, btn_720):
        row1.pack_start(b, True, True, 0)
    cam_card.pack_start(row1, False, False, 0)

    row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_rot0 = Gtk.Button(label="0° Landscape")
    btn_rot90 = Gtk.Button(label="90° Portrait")
    btn_rot180 = Gtk.Button(label="180°")
    btn_rot270 = Gtk.Button(label="270°")
    for b in (btn_rot0, btn_rot90, btn_rot180, btn_rot270):
        row2.pack_start(b, True, True, 0)
    cam_card.pack_start(row2, False, False, 0)

    row3 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    chk_mirror = Gtk.CheckButton(label="Mirror Horizontally")
    chk_torch = Gtk.CheckButton(label="Flashlight (Torch)")
    row3.pack_start(chk_mirror, True, True, 0)
    row3.pack_start(chk_torch, True, True, 0)
    cam_card.pack_start(row3, False, False, 0)

    zoom_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    zoom_box.pack_start(Gtk.Label(label="Zoom:"), False, False, 0)
    adj_zoom = Gtk.Adjustment(value=1.0, lower=1.0, upper=8.0, step_increment=0.1, page_increment=1.0)
    scale_zoom = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj_zoom)
    scale_zoom.set_digits(1)
    scale_zoom.set_value_pos(Gtk.PositionType.RIGHT)
    zoom_box.pack_start(scale_zoom, True, True, 0)
    cam_card.pack_start(zoom_box, False, False, 0)

    vbox.pack_start(cam_card, False, False, 0)

    # Background Auto-Plug Option
    auto_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    auto_card.get_style_context().add_class("card")
    chk_autostart = Gtk.CheckButton(
        label="Plug-and-Play Service: Keep webcam & 4K studio receiver active in background"
    )
    chk_autostart.set_active(is_autostart_enabled())
    auto_card.pack_start(chk_autostart, True, True, 0)
    vbox.pack_start(auto_card, False, False, 0)

    # ---- Signal Handlers ----
    def update_v4l2_btn():
        btn_enable_v4l2.set_visible(not os.path.exists(VIDEO_DEV))

    btn_enable_v4l2.connect("clicked", lambda _b: (setup_v4l2_driver(True, True), update_v4l2_btn()))

    def on_preview(_btn):
        if os.path.exists(VIDEO_DEV):
            subprocess.Popen(
                ["ffplay", "-window_title", "PocketCam Viewfinder (/dev/video10)",
                 "-fflags", "nobuffer", "-flags", "low_delay", VIDEO_DEV],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

    btn_preview.connect("clicked", on_preview)

    def on_tab_webcam(btn):
        if updating_ui["flag"]:
            return
        if btn.get_active():
            updating_ui["flag"] = True
            btn_tab_4k.set_active(False)
            btn_tab_astro.set_active(False)
            updating_ui["flag"] = False
            studio_box.set_visible(False)
            astro_box.set_visible(False)
            ctrl.send_command("MODE webcam")
        elif not (btn_tab_4k.get_active() or btn_tab_astro.get_active()):
            btn.set_active(True)

    def on_tab_4k(btn):
        if updating_ui["flag"]:
            return
        if btn.get_active():
            updating_ui["flag"] = True
            btn_tab_webcam.set_active(False)
            btn_tab_astro.set_active(False)
            updating_ui["flag"] = False
            studio_box.set_visible(True)
            astro_box.set_visible(False)
            ctrl.send_command("MODE 4k_studio")
        elif not (btn_tab_webcam.get_active() or btn_tab_astro.get_active()):
            btn.set_active(True)

    def on_tab_astro(btn):
        if updating_ui["flag"]:
            return
        if btn.get_active():
            updating_ui["flag"] = True
            btn_tab_webcam.set_active(False)
            btn_tab_4k.set_active(False)
            updating_ui["flag"] = False
            studio_box.set_visible(False)
            astro_box.set_visible(True)
            ctrl.send_command("MODE astro")
        elif not (btn_tab_webcam.get_active() or btn_tab_4k.get_active()):
            btn.set_active(True)

    btn_tab_webcam.connect("toggled", on_tab_webcam)
    btn_tab_4k.connect("toggled", on_tab_4k)
    btn_tab_astro.connect("toggled", on_tab_astro)

    def on_device_changed(cb):
        if updating_ui["flag"]:
            return
        sel = cb.get_active_text()
        if sel:
            ctrl.set_preferred_serial(sel)

    combo_devices.connect("changed", on_device_changed)

    def send_astro_cfg(*_args):
        if updating_ui["flag"]:
            return
        cfg_payload = {
            "autoMode": bool(btn_astro_auto.get_active()),
            "subMode": combo_astro_mode.get_active_id() or "overnight",
            "exposureMs": int(round(spin_astro_exp.get_value() * 1000.0)),
            "iso": int(spin_astro_iso.get_value()),
            "focusDist": round(float(spin_astro_focus.get_value()), 3),
            "targetFrames": int(spin_astro_frames.get_value()),
            "durationMin": int(spin_astro_dur.get_value()),
            "burstSize": int(spin_astro_burst.get_value()),
            "intervalSec": int(spin_astro_interval.get_value()),
            "autoStopMode": combo_autostop.get_active_id() or "dawn",
            "stopAtTime": entry_stop_time.get_text().strip() or "05:15",
            "autoStopDawn": chk_astro_dawn.get_active(),
            "keepRaw": not chk_astro_autoclean.get_active(),
            "starTrails": chk_astro_trails.get_active(),
            "psfSharpen": chk_astro_psf.get_active(),
        }
        ctrl.send_command("ASTRO_CFG " + json.dumps(cfg_payload))

    def on_astro_mode_toggle(btn, is_auto_btn):
        if updating_ui["flag"]:
            return
        if btn.get_active():
            updating_ui["flag"] = True
            btn_astro_auto.set_active(is_auto_btn)
            btn_astro_manual.set_active(not is_auto_btn)
            updating_ui["flag"] = False
            lbl_auto_summary.set_visible(is_auto_btn)
            a_grid.set_visible(not is_auto_btn)
            a_opts.set_visible(not is_auto_btn)
            btn_astro_darks.set_visible(not is_auto_btn)
            ctrl.send_command("ASTRO_CFG " + json.dumps({"autoMode": is_auto_btn}))
        elif not (btn_astro_auto.get_active() or btn_astro_manual.get_active()):
            btn.set_active(True)

    btn_astro_auto.connect("toggled", on_astro_mode_toggle, True)
    btn_astro_manual.connect("toggled", on_astro_mode_toggle, False)

    def on_wizard_primary(_b):
        ws = ctrl.phone_state.get("astroWizardStep", "idle")
        if ws == "cleanup_choice":
            ctrl.send_command("ASTRO_WIZARD_CLEANUP auto")
        elif ws == "cover_lens":
            ctrl.send_command("ASTRO_WIZARD_COVERED")
        elif ws == "uncover_lens":
            ctrl.send_command("ASTRO_WIZARD_UNCOVERED")

    def on_wizard_secondary(_b):
        ws = ctrl.phone_state.get("astroWizardStep", "idle")
        if ws == "cleanup_choice":
            ctrl.send_command("ASTRO_WIZARD_CLEANUP keep")
        elif ws == "cover_lens":
            ctrl.send_command("ASTRO_WIZARD_SKIP_DARKS")
        elif ws == "uncover_lens":
            ctrl.send_command("ASTRO_WIZARD_EXTEND")

    btn_wizard_primary.connect("clicked", on_wizard_primary)
    btn_wizard_secondary.connect("clicked", on_wizard_secondary)
    btn_wizard_cancel.connect("clicked", lambda _b: ctrl.send_command("ASTRO_WIZARD_CANCEL"))

    for wgt, sig in (
        (combo_astro_mode, "changed"),
        (spin_astro_exp, "value-changed"),
        (spin_astro_iso, "value-changed"),
        (spin_astro_focus, "value-changed"),
        (spin_astro_frames, "value-changed"),
        (spin_astro_dur, "value-changed"),
        (spin_astro_burst, "value-changed"),
        (spin_astro_interval, "value-changed"),
        (combo_autostop, "changed"),
        (entry_stop_time, "activate"),
        (chk_astro_dawn, "toggled"),
        (chk_astro_autoclean, "toggled"),
        (chk_astro_trails, "toggled"),
        (chk_astro_psf, "toggled"),
    ):
        wgt.connect(sig, send_astro_cfg)

    btn_focus_assist.connect(
        "toggled",
        lambda b: None if updating_ui["flag"] else ctrl.send_command(f"FOCUS_ASSIST {'on' if b.get_active() else 'off'}")
    )
    btn_astro_darks.connect("clicked", lambda _b: (send_astro_cfg(), ctrl.send_command("ASTRO_DARKS 10")))

    def is_capture_or_render_busy() -> bool:
        if (
            ctrl.phone_state.get("astroActive")
            or ctrl.phone_state.get("studioRecording")
            or ctrl.phone_state.get("studioDraining")
        ):
            return True
        if ctrl.astro_status.get("phase") in ("capturing", "processing"):
            return True
        if ctrl.studio_status.get("phase") in ("recording", "processing"):
            return True
        return False

    def refresh_residual_ui():
        def _worker():
            paths, total_bytes, file_count = scan_residual_files()

            def _apply():
                if cleaning_state["busy"]:
                    return False
                if paths or total_bytes > 0:
                    size_str = format_bytes(total_bytes)
                    folder_lbl = "folder" if len(paths) == 1 else "folders"
                    lbl_residual.set_markup(
                        f"<span foreground='#FCD34D'><b>🧹 Residual raw files from previous sessions:</b></span> "
                        f"{size_str} ({len(paths)} {folder_lbl}, {file_count:,} files)"
                    )
                    btn_clean_residual.set_label(f"🧹 Clean Residual ({size_str})")
                    btn_clean_residual.set_sensitive(True)
                    residual_card.set_visible(True)
                else:
                    residual_card.set_visible(False)
                return False

            GLib.idle_add(_apply)

        threading.Thread(target=_worker, daemon=True).start()

    def on_clean_residual_clicked(_btn):
        if cleaning_state["busy"]:
            return
        if is_capture_or_render_busy():
            lbl_residual.set_markup(
                "<span foreground='#FCA5A5'><b>Cannot clean residual files while a capture or render is active.</b></span>"
            )
            return
        cleaning_state["busy"] = True
        btn_clean_residual.set_sensitive(False)
        btn_clean_residual.set_label("Cleaning...")

        def _worker():
            deleted_folders, freed_bytes, _deleted_files = clean_residual_files()

            def _done():
                cleaning_state["busy"] = False
                if ctrl.astro_status.get("phase") not in ("capturing", "processing"):
                    prog_astro.set_text(
                        f"Cleaned {format_bytes(freed_bytes)} ({deleted_folders} residual folder(s) removed)"
                    )
                refresh_residual_ui()
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    btn_clean_residual.connect("clicked", on_clean_residual_clicked)

    def on_astro_start_clicked(_b):
        wiz_s = ctrl.phone_state.get("astroWizardStep", "idle")
        if ctrl.phone_state.get("astroActive") or wiz_s != "idle":
            ctrl.send_command("ASTRO_STOP")
        elif ctrl.phone_state.get("astroAutoMode", True):
            ctrl.send_command("ASTRO_GUIDED_START")
        else:
            dlg = Gtk.MessageDialog(
                transient_for=win,
                flags=0,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.NONE,
                text="Raw Files Cleanup Preference",
            )
            dlg.format_secondary_text(
                "Choose what should happen after final rendering finishes (before capturing darks/sky):\n\n"
                "• Auto-Clean After Render: Automatically deletes raw sub-frames once outputs & Social exports complete.\n"
                "• Keep Raw (Manual Later): Keeps raw frames so you can re-process or clean in one tap anytime."
            )
            dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dlg.add_button("💾 Keep Raw (Manual Later)", 2)
            dlg.add_button("🧹 Auto-Clean After Render", 1)
            resp = dlg.run()
            dlg.destroy()
            if resp in (1, 2):
                updating_ui["flag"] = True
                try:
                    chk_astro_autoclean.set_active(resp == 1)
                finally:
                    updating_ui["flag"] = False
                send_astro_cfg()
                ctrl.send_command("ASTRO_START")

    btn_astro_start.connect("clicked", on_astro_start_clicked)
    btn_astro_folder.connect(
        "clicked",
        lambda _b: subprocess.Popen(["xdg-open", str(ASTRO_DIR)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
    )

    def _open_social_dir(_b):
        SOCIAL_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["xdg-open", str(SOCIAL_DIR)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    btn_astro_social.connect("clicked", _open_social_dir)

    def _open_astro_path(key: str):
        outp = ctrl.astro_status.get(key, "")
        if outp and os.path.exists(outp):
            subprocess.Popen(["xdg-open", outp], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    btn_astro_photo.connect("clicked", lambda _b: _open_astro_path("last_photo"))
    btn_astro_video.connect("clicked", lambda _b: _open_astro_path("last_video"))
    btn_astro_trails.connect("clicked", lambda _b: _open_astro_path("last_trails"))

    btn_rec_4k.connect("clicked", lambda _b: ctrl.send_command("RECORD toggle"))
    btn_open_folder.connect(
        "clicked",
        lambda _b: subprocess.Popen(["xdg-open", str(VIDEOS_DIR)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
    )

    def on_play_last(_btn):
        vid = ctrl.studio_status.get("last_video", "")
        if vid and os.path.exists(vid):
            subprocess.Popen(["xdg-open", vid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    btn_play_last.connect("clicked", on_play_last)

    def on_mode_toggled(_rb):
        is_usb = rb_usb.get_active()
        entry_ip.set_sensitive(not is_usb)
        btn_wifi_go.set_sensitive(not is_usb)
        ctrl.set_connection_mode("usb" if is_usb else "wifi", entry_ip.get_text())

    rb_usb.connect("toggled", on_mode_toggled)
    btn_wifi_go.connect("clicked", lambda _b: ctrl.set_connection_mode("wifi", entry_ip.get_text()))

    btn_rear.connect("clicked", lambda _b: ctrl.send_command("FACING back"))
    btn_front.connect("clicked", lambda _b: ctrl.send_command("FACING front"))
    btn_1080.connect("clicked", lambda _b: ctrl.send_command("SIZE 1920x1080"))
    btn_720.connect("clicked", lambda _b: ctrl.send_command("SIZE 1280x720"))

    btn_rot0.connect("clicked", lambda _b: ctrl.send_command("ROTATE 0"))
    btn_rot90.connect("clicked", lambda _b: ctrl.send_command("ROTATE 90"))
    btn_rot180.connect("clicked", lambda _b: ctrl.send_command("ROTATE 180"))
    btn_rot270.connect("clicked", lambda _b: ctrl.send_command("ROTATE 270"))

    chk_mirror.connect(
        "toggled",
        lambda c: None if updating_ui["flag"] else ctrl.send_command(f"MIRROR {'on' if c.get_active() else 'off'}")
    )
    chk_torch.connect(
        "toggled",
        lambda c: None if updating_ui["flag"] else ctrl.send_command(f"TORCH {'on' if c.get_active() else 'off'}")
    )
    scale_zoom.connect(
        "value-changed",
        lambda s: None if updating_ui["flag"] else ctrl.send_command(f"ZOOM {s.get_value():.1f}")
    )
    chk_autostart.connect("toggled", lambda chk: set_autostart_enabled(chk.get_active()))

    def ui_status_cb(code: str, msg: str):
        def _apply():
            lbl_status.set_text(msg)
            ctx = lbl_status.get_style_context()
            for cls in ("badge-live", "badge-4k", "badge-astro", "badge-rec", "badge-wait", "badge-err"):
                ctx.remove_class(cls)
            if code == "live":
                ctx.add_class("badge-live")
            elif code == "mode4k":
                ctx.add_class("badge-4k")
            elif code == "astro":
                ctx.add_class("badge-astro")
            elif code in ("rec4k", "astro_rec"):
                ctx.add_class("badge-rec")
            elif code == "no_v4l2":
                ctx.add_class("badge-err")
            else:
                ctx.add_class("badge-wait")
            update_v4l2_btn()
            # Sync multi-device selector
            serials = list(ctrl.available_serials)
            device_row.set_visible(len(serials) > 1)
            if len(serials) > 1:
                updating_ui["flag"] = True
                try:
                    existing = [combo_devices.get_model()[i][0] for i in range(len(combo_devices.get_model()))]
                    if existing != serials:
                        combo_devices.remove_all()
                        for s in serials:
                            combo_devices.append_text(s)
                        active_s = ctrl.preferred_serial if ctrl.preferred_serial in serials else serials[0]
                        combo_devices.set_active(serials.index(active_s))
                finally:
                    updating_ui["flag"] = False
            return False
        GLib.idle_add(_apply)

    def ui_phone_state_cb(st: dict):
        def _apply():
            updating_ui["flag"] = True
            try:
                cur_m = st.get("mode", "webcam")
                is_4k = cur_m == "4k_studio"
                is_astro = cur_m == "astro"
                btn_tab_4k.set_active(is_4k)
                btn_tab_astro.set_active(is_astro)
                btn_tab_webcam.set_active(not is_4k and not is_astro)
                studio_box.set_visible(is_4k)
                astro_box.set_visible(is_astro)

                is_rec = bool(st.get("studioRecording", False))
                is_drain = bool(st.get("studioDraining", False))
                if is_rec:
                    mm, ss = divmod(int(st.get("recSec", 0)), 60)
                    btn_rec_4k.set_label(f"■  Stop & Master 4K ({mm:02d}:{ss:02d})")
                    btn_rec_4k.set_sensitive(True)
                elif is_drain:
                    btn_rec_4k.set_label("Draining USB Spool...")
                    btn_rec_4k.set_sensitive(False)
                else:
                    btn_rec_4k.set_label("●  Record 4K Studio Video")
                    btn_rec_4k.set_sensitive(True)

                # Sync Astro capabilities & controls
                tier = int(st.get("astroTier", 2))
                rw = int(st.get("rawWidth", 3840))
                rh = int(st.get("rawHeight", 2160))
                cfa = st.get("cfa", "GBRG")
                npf = float(st.get("npfRecSec", 6.0))
                dev = st.get("deviceModel", "Phone")
                tier_desc = f"Tier 1: 10-bit RAW ({rw}x{rh} {cfa})" if tier == 1 else f"Tier 2: Manual YUV Fallback ({rw}x{rh})"
                lbl_astro_caps.set_text(f"{dev} • {tier_desc} • NPF Rec: {npf:.1f}s • Temp: {float(st.get('astroTempC', 30.0)):.1f}°C")

                exp_min_s = max(0.1, int(st.get("expMinMs", 1)) / 1000.0)
                exp_max_s = max(0.5, int(st.get("expMaxMs", 300)) / 1000.0)
                spin_astro_exp.set_range(exp_min_s, exp_max_s)
                spin_astro_exp.set_value(int(st.get("astroExpMs", 6000)) / 1000.0)
                spin_astro_iso.set_range(int(st.get("isoMin", 100)), int(st.get("isoMax", 3200)))
                spin_astro_iso.set_value(int(st.get("astroIso", 1600)))
                combo_astro_mode.set_active_id(st.get("astroSubMode", "overnight"))
                spin_astro_focus.set_value(float(st.get("astroFocusDist", 0.0)))
                spin_astro_frames.set_value(int(st.get("astroTargetFrames", 150)))
                spin_astro_dur.set_value(int(st.get("astroDurationMin", 240)))
                spin_astro_burst.set_value(int(st.get("astroBurstSize", 2)))
                spin_astro_interval.set_value(int(st.get("astroIntervalSec", 0)))
                as_mode = st.get("astroAutoStopMode", "dawn")
                combo_autostop.set_active_id(as_mode)
                entry_stop_time.set_sensitive(as_mode == "clock")
                stop_t = st.get("astroStopAtTime", "05:15")
                if not entry_stop_time.has_focus() and stop_t:
                    entry_stop_time.set_text(stop_t)
                chk_astro_dawn.set_active(bool(st.get("astroAutoStopDawn", True)))
                chk_astro_autoclean.set_active(not bool(st.get("astroKeepRaw", False)))
                chk_astro_trails.set_active(bool(st.get("astroStarTrails", True)))
                chk_astro_psf.set_active(bool(st.get("astroPsfSharpen", True)))
                btn_focus_assist.set_active(bool(st.get("focusAssist", False)))

                astro_act = bool(st.get("astroActive", False))
                auto_m = bool(st.get("astroAutoMode", True))
                wiz_step = st.get("astroWizardStep", "idle") or "idle"
                wiz_cd = int(st.get("astroWizardCountdown", 0))

                btn_astro_auto.set_active(auto_m)
                btn_astro_manual.set_active(not auto_m)
                btn_astro_auto.set_sensitive((not astro_act) and wiz_step == "idle")
                btn_astro_manual.set_sensitive((not astro_act) and wiz_step == "idle")
                lbl_auto_summary.set_visible(auto_m)
                a_grid.set_visible(not auto_m)
                a_opts.set_visible(not auto_m)
                btn_astro_darks.set_visible(not auto_m)

                stop_desc = "Till Dawn (Auto Sunrise)" if as_mode == "dawn" else (f"Clock {stop_t}" if as_mode == "clock" else as_mode)
                lbl_auto_summary.set_markup(
                    f"<span foreground='#38BDF8'><b>Auto Config Active:</b></span> "
                    f"{int(st.get('astroExpMs', 8000)) / 1000.0:.1f}s • ISO {int(st.get('astroIso', 1200))} • "
                    f"Focus ∞ • {stop_desc} • 0 MB Phone Storage"
                )

                if wiz_step == "cleanup_choice":
                    wizard_card.set_visible(True)
                    lbl_wizard_title.set_markup("<span foreground='#F59E0B'><b>Step 1 of 4: Auto-Clean Raw Files After Render?</b></span>")
                    lbl_wizard_body.set_text(
                        "Choose before taking dark frames:\n"
                        "• Auto-Clean: Deletes raw sub-frames automatically once Photo, 4K Video, Star-Trails & Social exports finish.\n"
                        "• Keep Raw: Keeps raw frames on disk so you can re-process or clean manually in one tap later."
                    )
                    btn_wizard_primary.set_label("🧹 Auto-Clean After Render")
                    btn_wizard_secondary.set_label("💾 Keep Raw (Manual Later)")
                elif wiz_step == "cover_lens":
                    wizard_card.set_visible(True)
                    lbl_wizard_title.set_markup("<span foreground='#38BDF8'><b>Step 2 of 4: Cover the Rear Camera Lens</b></span>")
                    storage_mode = "Keep Raw (Manual Cleanup)" if bool(st.get("astroKeepRaw", False)) else "Auto-Clean After Render"
                    lbl_wizard_body.set_text(
                        f"Storage: {storage_mode}\n"
                        "Place a cover, black cloth, or lay the phone flat face-down so ZERO light reaches the sensor, then click below."
                    )
                    btn_wizard_primary.set_label("✓ Lens Covered — Capture Darks")
                    btn_wizard_secondary.set_label("Skip Darks")
                elif wiz_step == "uncover_lens":
                    wizard_card.set_visible(True)
                    lbl_wizard_title.set_markup("<span foreground='#34D399'><b>Step 4 of 4: Uncover Lens &amp; Aim at the Sky!</b></span>")
                    lbl_wizard_body.set_text(
                        f"Dark frames complete! Uncover the camera lens, aim toward the night sky, and lock your tripod.\nAuto-starting Sky Capture in {wiz_cd} s..."
                    )
                    btn_wizard_primary.set_label(f"★ Uncovered — Start Now ({wiz_cd}s)")
                    btn_wizard_secondary.set_label("+15s More Time")
                else:
                    wizard_card.set_visible(False)

                btn_astro_darks.set_sensitive(not astro_act)
                btn_focus_assist.set_sensitive(not astro_act)
                if astro_act:
                    mm, ss = divmod(int(st.get("astroElapsedSec", 0)), 60)
                    rem_s = int(st.get("astroRemainingSec", -1))
                    if bool(st.get("astroCapturingDarks", False)):
                        btn_astro_start.set_label(f"■ Cancel Darks ({mm:02d}:{ss:02d})")
                    elif as_mode == "dawn":
                        btn_astro_start.set_label(f"■ Stop ({mm:02d}:{ss:02d} • Till Dawn)")
                    elif rem_s >= 0:
                        rh, rr = divmod(rem_s, 3600)
                        rm, rs = divmod(rr, 60)
                        btn_astro_start.set_label(f"■ Stop ({mm:02d}:{ss:02d} • Left {rh:02d}:{rm:02d}:{rs:02d})")
                    else:
                        btn_astro_start.set_label(f"■ Stop & Process ({mm:02d}:{ss:02d})")
                elif wiz_step != "idle":
                    btn_astro_start.set_label("■ Cancel Guided Wizard")
                elif auto_m:
                    btn_astro_start.set_label("★ Start Auto Astro (Guided)")
                else:
                    btn_astro_start.set_label("★ Start Astro Session (Manual)")

                chk_mirror.set_active(bool(st.get("mirror", False)))
                chk_torch.set_active(bool(st.get("torch", False)))
                chk_torch.set_sensitive(bool(st.get("hasFlash", True)))
                adj_zoom.set_upper(max(2.0, float(st.get("maxZoom", 8.0))))
                adj_zoom.set_value(float(st.get("zoom", 1.0)))
                wifi_ip = st.get("wifiIp", "")
                if wifi_ip and not entry_ip.get_text():
                    entry_ip.set_text(wifi_ip)
            finally:
                updating_ui["flag"] = False
            return False
        GLib.idle_add(_apply)

    def ui_studio_cb(st: dict):
        def _apply():
            lbl_studio_prog.set_text(st.get("message", ""))
            last_v = st.get("last_video", "")
            btn_play_last.set_sensitive(bool(last_v and os.path.exists(last_v)))
            if st.get("phase") in ("done", "error"):
                refresh_residual_ui()
            return False
        GLib.idle_add(_apply)

    def ui_astro_cb(st: dict):
        def _apply():
            pct = max(0, min(100, int(st.get("pct", 0))))
            prog_astro.set_fraction(pct / 100.0)
            prog_astro.set_text(st.get("message", ""))
            btn_astro_photo.set_sensitive(bool(st.get("last_photo") and os.path.exists(st["last_photo"])))
            btn_astro_video.set_sensitive(bool(st.get("last_video") and os.path.exists(st["last_video"])))
            btn_astro_trails.set_sensitive(bool(st.get("last_trails") and os.path.exists(st["last_trails"])))
            if st.get("phase") in ("done", "error"):
                refresh_residual_ui()
            return False
        GLib.idle_add(_apply)

    ctrl.on_status_cb = ui_status_cb
    ctrl.on_phone_state_cb = ui_phone_state_cb
    ctrl.on_studio_event_cb = ui_studio_cb
    ctrl.on_astro_event_cb = ui_astro_cb

    def on_close(*_args):
        ctrl.stop()
        if is_autostart_enabled():
            subprocess.run(["systemctl", "--user", "start", "pocketcam.service"], check=False)
        Gtk.main_quit()

    win.connect("destroy", on_close)

    win.show_all()
    studio_box.set_visible(False)
    astro_box.set_visible(False)
    a_grid.set_visible(False)
    a_opts.set_visible(False)
    wizard_card.set_visible(False)
    residual_card.set_visible(False)
    btn_astro_darks.set_visible(False)
    device_row.set_visible(False)
    update_v4l2_btn()
    refresh_residual_ui()
    ctrl.start()
    Gtk.main()


def main():
    parser = argparse.ArgumentParser(description="PocketCam Linux Client & Daemon")
    parser.add_argument("--daemon", action="store_true", help="Run headless auto-USB daemon")
    args = parser.parse_args()
    if args.daemon:
        run_daemon()
    else:
        run_gui()


if __name__ == "__main__":
    main()
