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
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT_DIR / "bin"
DIST_DIR = ROOT_DIR / "dist"
VIDEOS_DIR = Path(os.environ.get("POCKETCAM_VIDEOS_DIR", str(ROOT_DIR / "videos")))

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


_NVENC_CACHE = None


def has_nvenc_4k() -> bool:
    global _NVENC_CACHE
    if _NVENC_CACHE is not None:
        return _NVENC_CACHE
    try:
        res = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
                "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-",
            ],
            capture_output=True,
            timeout=4.0,
        )
        _NVENC_CACHE = (res.returncode == 0)
    except Exception:
        _NVENC_CACHE = False
    return _NVENC_CACHE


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

    def __init__(self, on_status_cb=None, on_phone_state_cb=None, on_studio_event_cb=None):
        self.on_status_cb = on_status_cb
        self.on_phone_state_cb = on_phone_state_cb
        self.on_studio_event_cb = on_studio_event_cb

        VIDEOS_DIR.mkdir(parents=True, exist_ok=True)

        self.running = False
        self.mode = "usb"  # "usb" or "wifi"
        self.wifi_host = ""
        self.auto_launch_app = True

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
        }

        self.studio_status = {
            "phase": "idle",  # idle | spooling | mastering | done | error
            "message": f"Ready — 4K videos save to {VIDEOS_DIR}",
            "received_frames": 0,
            "last_video": "",
        }

        self._active_vf_sig = None
        self._worker_thread = None
        self._last_usbreset_ts = 0.0
        self._last_status_pair = None
        self._setup_done_serial = ""
        self._prompted_usb_serial = ""

    def start(self):
        if self.running:
            return
        self.running = True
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
                serial, status = lines[0].split()[:2]
                if status == "device":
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
            # Phone unplugged: reset one-shot USB prompt state so next plug-in asks politely again
            self._setup_done_serial = ""
            self._prompted_usb_serial = ""
            now = time.time()
            usbreset_bin = shutil.which("usbreset")
            if usbreset_bin and (now - self._last_usbreset_ts > 20.0) and shutil.which("lsusb"):
                lsusb = subprocess.run(["lsusb", "-d", "2d95:6003"], capture_output=True, text=True)
                if lsusb.returncode == 0 and "2d95:6003" in lsusb.stdout:
                    self._last_usbreset_ts = now
                    subprocess.run([usbreset_bin, "2d95:6003"], capture_output=True)
                    time.sleep(1.5)
            return False, "Waiting for phone on USB..."

        serial, status = lines[0].split()[:2]
        if status != "device":
            self._setup_done_serial = ""
            if status == "unauthorized":
                return False, "Tap 'Always allow USB debugging' on your phone screen"
            return False, f"Phone USB state: {status}"

        # Run package/permission setup ONCE per physical USB plug-in (keeps USB idle for normal MTP/FTP use!)
        if serial != self._setup_done_serial:
            pkg_res = self._adb("-s", serial, "shell", "pm", "path", ANDROID_PKG)
            if "package:" not in pkg_res.stdout:
                if not APK_PATH.exists():
                    return False, f"Missing {APK_PATH} — run build.sh"
                self._emit_status("installing", "Installing PocketCam onto your phone...")
                inst = self._adb("-s", serial, "install", "--no-incremental", "-r", "-g", str(APK_PATH), timeout=30.0)
                if inst.returncode != 0:
                    return False, f"APK install failed: {inst.stderr.strip()}"

            self._adb("-s", serial, "shell", "pm", "grant", ANDROID_PKG, "android.permission.CAMERA")
            self._adb("-s", serial, "shell", "pm", "grant", ANDROID_PKG, "android.permission.RECORD_AUDIO")
            self._adb("-s", serial, "shell", "pm", "grant", ANDROID_PKG, "android.permission.POST_NOTIFICATIONS")
            self._setup_done_serial = serial

        # Ensure local ADB port forwards are registered (fast local daemon check, zero USB chatter)
        fwd_list = self._adb("forward", "--list").stdout
        if f"tcp:{CONTROL_PORT}" not in fwd_list:
            self._adb("-s", serial, "forward", f"tcp:{VIDEO_PORT}", f"tcp:{VIDEO_PORT}")
            self._adb("-s", serial, "forward", f"tcp:{CONTROL_PORT}", f"tcp:{CONTROL_PORT}")
            self._adb("-s", serial, "forward", f"tcp:{SPOOL_PORT}", f"tcp:{SPOOL_PORT}")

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
        incoming_dir = None
        audio_fp = None
        frames_list = []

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

                elif pkt_type == ord("A"):
                    if audio_fp and payload:
                        audio_fp.write(payload)

                elif pkt_type == ord("F"):
                    if incoming_dir is None:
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
                    if incoming_dir and frames_list:
                        meta_copy = dict(session_meta or {})
                        dir_copy = incoming_dir
                        flist_copy = list(frames_list)
                        threading.Thread(
                            target=self._master_4k_video,
                            args=(meta_copy, dir_copy, flist_copy),
                            daemon=True,
                        ).start()
                    else:
                        self._emit_studio_event("idle", "Recording had 0 frames.", received_frames=0)
                    session_meta = None
                    incoming_dir = None
                    frames_list = []

        except (EOFError, OSError):
            pass
        finally:
            if audio_fp:
                try:
                    audio_fp.close()
                except Exception:
                    pass
            if self.spool_sock == sock:
                self.spool_sock = None

    def _master_4k_video(self, meta: dict, spool_dir: Path, frames_list: list[tuple[str, int]]):
        """High-quality FFmpeg 4K Studio Mastering on Laptop CPU/GPU."""
        num_frames = len(frames_list)
        session_id = meta.get("sessionId", time.strftime("%Y%m%d_%H%M%S"))
        out_mp4 = VIDEOS_DIR / f"PocketCam_4K_{session_id}.mp4"
        tmp_mp4 = spool_dir / "master_render.mp4"
        use_nvenc = has_nvenc_4k()
        enc_label = "NVIDIA NVENC GPU" if use_nvenc else "CPU Fast H.264"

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
            if use_nvenc:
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
                        if self.phone_state.get("studioRecording"):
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

            is_4k_mode = self.phone_state.get("mode") == "4k_studio"
            is_4k_rec = bool(self.phone_state.get("studioRecording", False))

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
            if is_4k_mode:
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
    .title-lbl { font-size: 18px; font-weight: bold; color: #f8fafc; }
    .sub-lbl { font-size: 12px; color: #94a3b8; }
    .badge-live { background-color: #059669; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-4k   { background-color: #7c3aed; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-rec  { background-color: #dc2626; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-wait { background-color: #d97706; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .badge-err  { background-color: #dc2626; color: #ffffff; border-radius: 999px; padding: 6px 12px; font-weight: bold; }
    .rec-btn    { background: #dc2626; color: #ffffff; font-weight: bold; border-radius: 8px; padding: 8px; }
    """
    provider = Gtk.CssProvider()
    provider.load_from_data(css)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )

    win = Gtk.Window(title="PocketCam — Webcam & 4K Studio")
    win.set_default_size(520, 620)
    win.set_border_width(16)
    win.set_position(Gtk.WindowPosition.CENTER)

    settings = Gtk.Settings.get_default()
    if settings:
        settings.set_property("gtk-application-prefer-dark-theme", True)

    updating_ui = {"flag": False}
    ctrl = StreamController()

    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    win.add(vbox)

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

    # Synced Mode Switcher (Webcam vs 4K Studio)
    mode_switch_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    mode_switch_card.get_style_context().add_class("card")
    btn_tab_webcam = Gtk.ToggleButton(label="Live Webcam (1080p)")
    btn_tab_webcam.set_active(True)
    btn_tab_4k = Gtk.ToggleButton(label="4K Studio Capture (Synced with Phone)")
    mode_switch_card.pack_start(btn_tab_webcam, True, True, 0)
    mode_switch_card.pack_start(btn_tab_4k, True, True, 0)
    vbox.pack_start(mode_switch_card, False, False, 0)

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
            updating_ui["flag"] = False
            studio_box.set_visible(False)
            ctrl.send_command("MODE webcam")
        elif not btn_tab_4k.get_active():
            btn.set_active(True)

    def on_tab_4k(btn):
        if updating_ui["flag"]:
            return
        if btn.get_active():
            updating_ui["flag"] = True
            btn_tab_webcam.set_active(False)
            updating_ui["flag"] = False
            studio_box.set_visible(True)
            ctrl.send_command("MODE 4k_studio")
        elif not btn_tab_webcam.get_active():
            btn.set_active(True)

    btn_tab_webcam.connect("toggled", on_tab_webcam)
    btn_tab_4k.connect("toggled", on_tab_4k)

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
            for cls in ("badge-live", "badge-4k", "badge-rec", "badge-wait", "badge-err"):
                ctx.remove_class(cls)
            if code == "live":
                ctx.add_class("badge-live")
            elif code == "mode4k":
                ctx.add_class("badge-4k")
            elif code == "rec4k":
                ctx.add_class("badge-rec")
            elif code == "no_v4l2":
                ctx.add_class("badge-err")
            else:
                ctx.add_class("badge-wait")
            update_v4l2_btn()
            return False
        GLib.idle_add(_apply)

    def ui_phone_state_cb(st: dict):
        def _apply():
            updating_ui["flag"] = True
            try:
                is_4k = st.get("mode") == "4k_studio"
                btn_tab_4k.set_active(is_4k)
                btn_tab_webcam.set_active(not is_4k)
                studio_box.set_visible(is_4k)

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
            return False
        GLib.idle_add(_apply)

    ctrl.on_status_cb = ui_status_cb
    ctrl.on_phone_state_cb = ui_phone_state_cb
    ctrl.on_studio_event_cb = ui_studio_cb

    def on_close(*_args):
        ctrl.stop()
        if is_autostart_enabled():
            subprocess.run(["systemctl", "--user", "start", "pocketcam.service"], check=False)
        Gtk.main_quit()

    win.connect("destroy", on_close)

    win.show_all()
    studio_box.set_visible(False)
    update_v4l2_btn()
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
