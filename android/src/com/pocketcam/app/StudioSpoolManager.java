package com.pocketcam.app;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.util.Log;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Arrays;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicInteger;

public class StudioSpoolManager {
    private static final String TAG = "PocketCamSpool";
    public static final int SPOOL_PORT = 27186;
    private static final int SAMPLE_RATE = 48000;

    public interface ProgressCallback {
        void onSpoolProgress();
    }

    private final Context context;
    private final File spoolDir;
    private final ProgressCallback progressCb;

    private ServerSocket serverSocket;
    private volatile boolean serverAlive = false;

    private volatile boolean recording = false;
    private volatile boolean draining = false;
    private volatile String activeSessionJson = null;
    private volatile boolean sessionHeaderSent = false;

    private final AtomicInteger capturedFrames = new AtomicInteger(0);
    private final AtomicInteger sentFrames = new AtomicInteger(0);
    private final AtomicInteger audioSeq = new AtomicInteger(0);
    private volatile long recordStartMs = 0;

    private AudioRecord audioRecord;
    private Thread audioThread;

    public StudioSpoolManager(Context context, ProgressCallback cb) {
        this.context = context;
        this.progressCb = cb;
        File base = context.getExternalCacheDir();
        if (base == null) {
            base = context.getCacheDir();
        }
        this.spoolDir = new File(base, "studio_spool");
        if (!this.spoolDir.exists()) {
            this.spoolDir.mkdirs();
        }
        purgeSpoolFiles();
        startServer();
    }

    public boolean isRecording() {
        return recording;
    }

    public boolean isDraining() {
        return draining;
    }

    public int getCapturedFrames() {
        return capturedFrames.get();
    }

    public int getSentFrames() {
        return sentFrames.get();
    }

    public int getPendingFrames() {
        return Math.max(0, capturedFrames.get() - sentFrames.get());
    }

    public long getElapsedSeconds() {
        if (!recording && !draining) return 0;
        return Math.max(0, (System.currentTimeMillis() - recordStartMs) / 1000L);
    }

    public synchronized void startRecordingSession(int width, int height, int rotation, boolean mirror) {
        if (recording || draining) return;
        purgeSpoolFiles();

        capturedFrames.set(0);
        sentFrames.set(0);
        audioSeq.set(0);
        recordStartMs = System.currentTimeMillis();

        String sessionId = new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date());
        boolean hasMic = context.checkSelfPermission(Manifest.permission.RECORD_AUDIO)
                == PackageManager.PERMISSION_GRANTED;

        activeSessionJson = String.format(Locale.US,
                "{\"sessionId\":\"%s\",\"width\":%d,\"height\":%d,\"rotation\":%d,\"mirror\":%b,\"sampleRate\":%d,\"hasAudio\":%b}",
                sessionId, width, height, rotation, mirror, SAMPLE_RATE, hasMic);
        sessionHeaderSent = false;
        draining = false;
        recording = true;

        if (hasMic) {
            startAudioCapture();
        }
        notifyProgress();
    }

    public synchronized void stopRecordingSession() {
        if (!recording) return;
        recording = false;
        stopAudioCapture();
        draining = true;
        notifyProgress();
    }

    public void saveFrameToSpool(byte[] jpegData, long timestampNs) {
        if (!recording) return;
        int idx = capturedFrames.incrementAndGet();
        String baseName = String.format(Locale.US, "v_%06d_%019d", idx, timestampNs);
        File tmp = new File(spoolDir, baseName + ".tmp");
        File dst = new File(spoolDir, baseName + ".jpg");
        try (FileOutputStream fos = new FileOutputStream(tmp)) {
            fos.write(jpegData);
        } catch (IOException e) {
            Log.e(TAG, "Failed writing 4K spool frame", e);
            tmp.delete();
            return;
        }
        if (!tmp.renameTo(dst)) {
            tmp.delete();
        }
        if (idx % 5 == 0) {
            notifyProgress();
        }
    }

    private void startAudioCapture() {
        try {
            int minBuf = AudioRecord.getMinBufferSize(
                    SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
            int bufSize = Math.max(minBuf * 2, 19200);
            audioRecord = new AudioRecord(
                    MediaRecorder.AudioSource.CAMCORDER,
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    bufSize
            );
            if (audioRecord.getState() != AudioRecord.STATE_INITIALIZED) {
                audioRecord.release();
                audioRecord = null;
                return;
            }
            audioRecord.startRecording();
            audioThread = new Thread(() -> {
                byte[] pcm = new byte[19200]; // 200ms chunks at 48kHz 16-bit mono
                while (recording && audioRecord != null) {
                    int n = audioRecord.read(pcm, 0, pcm.length);
                    if (n > 0) {
                        int aIdx = audioSeq.incrementAndGet();
                        String name = String.format(Locale.US, "a_%06d", aIdx);
                        File tmp = new File(spoolDir, name + ".tmp");
                        File dst = new File(spoolDir, name + ".pcm");
                        try (FileOutputStream fos = new FileOutputStream(tmp)) {
                            fos.write(pcm, 0, n);
                        } catch (IOException ignored) {
                            tmp.delete();
                            continue;
                        }
                        if (!tmp.renameTo(dst)) {
                            tmp.delete();
                        }
                    }
                }
            }, "PocketCamStudioAudio");
            audioThread.start();
        } catch (SecurityException e) {
            Log.w(TAG, "Audio permission not granted", e);
        }
    }

    private void stopAudioCapture() {
        if (audioThread != null) {
            try {
                audioThread.join(600);
            } catch (InterruptedException ignored) {
            }
            audioThread = null;
        }
        if (audioRecord != null) {
            try {
                audioRecord.stop();
            } catch (Exception ignored) {
            }
            try {
                audioRecord.release();
            } catch (Exception ignored) {
            }
            audioRecord = null;
        }
    }

    private void startServer() {
        serverAlive = true;
        Thread t = new Thread(() -> {
            try {
                serverSocket = new ServerSocket();
                serverSocket.setReuseAddress(true);
                serverSocket.bind(new InetSocketAddress("0.0.0.0", SPOOL_PORT));
                while (serverAlive) {
                    Socket client = serverSocket.accept();
                    client.setTcpNoDelay(true);
                    client.setSendBufferSize(1024 * 1024);
                    streamSpoolToClient(client);
                }
            } catch (IOException e) {
                if (serverAlive) {
                    Log.e(TAG, "Spool server error", e);
                }
            }
        }, "PocketCamSpoolServer");
        t.start();
    }

    private void streamSpoolToClient(Socket client) {
        try (DataOutputStream out = new DataOutputStream(client.getOutputStream());
             DataInputStream in = new DataInputStream(client.getInputStream())) {

            while (serverAlive && !client.isClosed()) {
                if (!recording && !draining && activeSessionJson == null) {
                    Thread.sleep(150);
                    // Send lightweight keepalive 'P' (ping) every 150ms? Better: every ~1s to detect dead socket
                    out.writeByte('P');
                    out.writeLong(0L);
                    out.writeInt(0);
                    out.flush();
                    Thread.sleep(600);
                    continue;
                }

                // 1. Send session start header once per recording session
                String hdrJson = activeSessionJson;
                if (hdrJson != null && !sessionHeaderSent) {
                    byte[] jb = hdrJson.getBytes(StandardCharsets.UTF_8);
                    out.writeByte('S');
                    out.writeLong(0L);
                    out.writeInt(jb.length);
                    out.write(jb);
                    out.flush();
                    sessionHeaderSent = true;
                }

                // 2. Drain any ready .pcm or .jpg spool files and auto-delete each sent file immediately!
                File[] files = spoolDir.listFiles((dir, name) -> name.endsWith(".jpg") || name.endsWith(".pcm"));
                if (files != null && files.length > 0) {
                    Arrays.sort(files, (a, b) -> a.getName().compareTo(b.getName()));
                    for (File f : files) {
                        String name = f.getName();
                        byte[] payload = readAllBytes(f);
                        if (payload == null) {
                            f.delete();
                            continue;
                        }
                        if (name.endsWith(".pcm")) {
                            out.writeByte('A');
                            out.writeLong(0L);
                            out.writeInt(payload.length);
                            out.write(payload);
                            f.delete(); // Auto-clean sent audio chunk!
                        } else if (name.endsWith(".jpg")) {
                            long tsNs = parseTimestampNs(name);
                            out.writeByte('F');
                            out.writeLong(tsNs);
                            out.writeInt(payload.length);
                            out.write(payload);
                            f.delete(); // Auto-clean sent 4K frame from phone immediately!
                            int sf = sentFrames.incrementAndGet();
                            if (sf % 4 == 0) {
                                notifyProgress();
                            }
                        }
                    }
                    out.flush();
                } else {
                    if (!recording && draining) {
                        // All frames & audio chunks have been sent and deleted from phone!
                        out.writeByte('E');
                        out.writeLong(sentFrames.get());
                        out.writeInt(0);
                        out.flush();

                        purgeSpoolFiles();
                        activeSessionJson = null;
                        sessionHeaderSent = false;
                        draining = false;
                        notifyProgress();
                    } else {
                        Thread.sleep(20);
                    }
                }
            }
        } catch (Exception e) {
            // If cable momentarily reconnects, allow header/remaining files to resume cleanly
            if (recording || draining) {
                Log.w(TAG, "Spool client disconnected mid-transfer: " + e.getMessage());
            }
        } finally {
            try {
                client.close();
            } catch (Exception ignored) {
            }
        }
    }

    private long parseTimestampNs(String filename) {
        // v_000001_0000123456789012345.jpg
        try {
            int lastUnderscore = filename.lastIndexOf('_');
            int dot = filename.lastIndexOf('.');
            if (lastUnderscore > 0 && dot > lastUnderscore) {
                return Long.parseLong(filename.substring(lastUnderscore + 1, dot));
            }
        } catch (Exception ignored) {
        }
        return System.nanoTime();
    }

    private byte[] readAllBytes(File f) {
        int len = (int) f.length();
        if (len <= 0) return null;
        byte[] buf = new byte[len];
        try (FileInputStream fis = new FileInputStream(f)) {
            int off = 0;
            while (off < len) {
                int r = fis.read(buf, off, len - off);
                if (r < 0) break;
                off += r;
            }
            return off == len ? buf : null;
        } catch (IOException e) {
            return null;
        }
    }

    public void purgeSpoolFiles() {
        File[] files = spoolDir.listFiles();
        if (files != null) {
            for (File f : files) {
                f.delete();
            }
        }
    }

    public void shutdown() {
        serverAlive = false;
        recording = false;
        draining = false;
        stopAudioCapture();
        try {
            if (serverSocket != null) serverSocket.close();
        } catch (Exception ignored) {
        }
        purgeSpoolFiles();
    }

    private void notifyProgress() {
        if (progressCb != null) {
            progressCb.onSpoolProgress();
        }
    }
}
