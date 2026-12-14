package com.pocketcam.app;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.graphics.ImageFormat;
import android.graphics.Rect;
import android.graphics.YuvImage;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.Image;
import android.media.MediaRecorder;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.TreeMap;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

public class StudioSpoolManager {
    private static final String TAG = "PocketCamSpool";
    public static final int SPOOL_PORT = 27186;
    private static final int SAMPLE_RATE = 48000;
    private static final int JPEG_QUALITY = 86;
    private static final long MAX_RAM_SPOOL_BYTES = 100L * 1024L * 1024L; // 100 MB RAM ring before fast cache spill

    public interface ProgressCallback {
        void onSpoolProgress();
    }

    private static class EncodedItem {
        final byte packetType;
        final int seq;
        final long timestampNs;
        final byte[] ramData;     // Non-null when held in RAM (fast path, zero disk I/O)
        final File overflowFile;  // Non-null only if RAM budget exceeded

        EncodedItem(byte packetType, int seq, long ts, byte[] ramData, File overflowFile) {
            this.packetType = packetType;
            this.seq = seq;
            this.timestampNs = ts;
            this.ramData = ramData;
            this.overflowFile = overflowFile;
        }
    }

    private final Context context;
    private final File spoolDir;
    private final ProgressCallback progressCb;

    private ServerSocket serverSocket;
    private volatile boolean serverAlive = false;

    private volatile boolean recording = false;
    private volatile boolean draining = false;
    private volatile byte sessionHeaderByte = 'S';
    private volatile String activeSessionJson = null;
    private volatile boolean sessionHeaderSent = false;

    private final AtomicInteger capturedFrames = new AtomicInteger(0);
    private final AtomicInteger encodedCount = new AtomicInteger(0);
    private final AtomicInteger sentFrames = new AtomicInteger(0);
    private final AtomicLong ramBytesInFlight = new AtomicLong(0);
    private volatile long recordStartMs = 0;

    // Reusable NV21 frame buffer pool so GC never pauses 4K capture
    private final ArrayBlockingQueue<byte[]> nv21Pool = new ArrayBlockingQueue<>(10);
    private int poolBufferSize = 0;

    // Parallel 6-thread libjpeg-turbo (YuvImage) encoder pool + ordered delivery map
    private final ExecutorService jpegWorkers = Executors.newFixedThreadPool(6);
    private final Object orderLock = new Object();
    private final TreeMap<Integer, EncodedItem> orderedVideoMap = new TreeMap<>();
    private int nextSendSeq = 1;

    private final LinkedBlockingQueue<byte[]> audioQueue = new LinkedBlockingQueue<>(400);
    private AudioRecord audioRecord;
    private Thread audioThread;

    public StudioSpoolManager(Context context, ProgressCallback cb) {
        this.context = context;
        this.progressCb = cb;
        // Use internal app cache (/data/data/.../cache — native ext4/f2fs, 10x faster than /sdcard FUSE!)
        this.spoolDir = new File(context.getCacheDir(), "studio_spool_fast");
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

    public synchronized void startRecordingSession(int width, int height, int fps, int rotation, boolean mirror) {
        if (recording || draining) return;
        purgeSpoolFiles();

        int neededNv21 = width * height * 3 / 2;
        if (poolBufferSize != neededNv21) {
            nv21Pool.clear();
            poolBufferSize = neededNv21;
        }
        audioQueue.clear();
        synchronized (orderLock) {
            orderedVideoMap.clear();
            nextSendSeq = 1;
        }
        ramBytesInFlight.set(0);
        capturedFrames.set(0);
        encodedCount.set(0);
        sentFrames.set(0);
        recordStartMs = System.currentTimeMillis();

        String sessionId = new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date());
        boolean hasMic = context.checkSelfPermission(Manifest.permission.RECORD_AUDIO)
                == PackageManager.PERMISSION_GRANTED;

        sessionHeaderByte = 'S';
        activeSessionJson = String.format(Locale.US,
                "{\"sessionId\":\"%s\",\"width\":%d,\"height\":%d,\"fps\":%d,\"rotation\":%d,\"mirror\":%b,\"sampleRate\":%d,\"hasAudio\":%b}",
                sessionId, width, height, fps, rotation, mirror, SAMPLE_RATE, hasMic);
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
        synchronized (orderLock) {
            orderLock.notifyAll();
        }
        notifyProgress();
    }

    // ---- Astro Spool Session API (same RAM-first + auto-clean engine over port 27186) ----

    public synchronized void startAstroSession(String astroHeaderJson) {
        if (recording || draining) return;
        purgeSpoolFiles();
        audioQueue.clear();
        synchronized (orderLock) {
            orderedVideoMap.clear();
            nextSendSeq = 1;
        }
        ramBytesInFlight.set(0);
        capturedFrames.set(0);
        encodedCount.set(0);
        sentFrames.set(0);
        recordStartMs = System.currentTimeMillis();

        sessionHeaderByte = 'H';
        activeSessionJson = astroHeaderJson;
        sessionHeaderSent = false;
        draining = false;
        recording = true;
        notifyProgress();
    }

    public int submitAstroPacket(byte packetType, long timestampNs, byte[] payload) {
        if (!recording || payload == null || payload.length == 0) {
            return -1;
        }
        int seq = capturedFrames.incrementAndGet();
        EncodedItem item;
        if (ramBytesInFlight.get() + payload.length <= MAX_RAM_SPOOL_BYTES) {
            ramBytesInFlight.addAndGet(payload.length);
            item = new EncodedItem(packetType, seq, timestampNs, payload, null);
        } else {
            File ovf = new File(spoolDir, String.format(Locale.US, "astro_%06d.bin", seq));
            try (FileOutputStream fos = new FileOutputStream(ovf)) {
                fos.write(payload);
                item = new EncodedItem(packetType, seq, timestampNs, null, ovf);
            } catch (IOException e) {
                Log.e(TAG, "Astro overflow write failed", e);
                item = new EncodedItem(packetType, seq, timestampNs, payload, null);
            }
        }
        encodedCount.incrementAndGet();
        synchronized (orderLock) {
            orderedVideoMap.put(seq, item);
            orderLock.notifyAll();
        }
        notifyProgress();
        return seq;
    }

    public File allocateAstroTempFile() {
        return new File(spoolDir, "astro_" + System.nanoTime() + ".pkt");
    }

    public int submitAstroFile(byte packetType, long timestampNs, File pktFile) {
        if (!recording || pktFile == null || !pktFile.exists() || pktFile.length() <= 0) {
            if (pktFile != null) pktFile.delete();
            return -1;
        }
        int seq = capturedFrames.incrementAndGet();
        EncodedItem item = new EncodedItem(packetType, seq, timestampNs, null, pktFile);
        encodedCount.incrementAndGet();
        synchronized (orderLock) {
            orderedVideoMap.put(seq, item);
            orderLock.notifyAll();
        }
        notifyProgress();
        return seq;
    }

    public synchronized void stopAstroSession() {
        if (!recording) return;
        recording = false;
        draining = true;
        synchronized (orderLock) {
            orderLock.notifyAll();
        }
        notifyProgress();
    }

    /**
     * Copies YUV_420_888 planes into a pooled NV21 byte[] in ~1.5ms so Image.close() returns immediately,
     * then dispatches parallel ARM64 NEON libjpeg-turbo compression across 6 worker threads.
     */
    public void submitYuvImage(Image img) {
        if (!recording) return;
        final int w = img.getWidth();
        final int h = img.getHeight();
        final long tsNs = img.getTimestamp();
        final int nv21Size = w * h * 3 / 2;

        byte[] nv21 = nv21Pool.poll();
        if (nv21 == null || nv21.length != nv21Size) {
            // If all 10 pool buffers are currently being compressed AND RAM is full, skip gracefully rather than stalling ISP
            if (capturedFrames.get() - encodedCount.get() >= 14) {
                return;
            }
            nv21 = new byte[nv21Size];
        }

        extractYuv420ToNv21(img, nv21, w, h);
        final int seq = capturedFrames.incrementAndGet();
        final byte[] workBuf = nv21;

        jpegWorkers.execute(() -> {
            try {
                ByteArrayOutputStream baos = new ByteArrayOutputStream(900 * 1024);
                YuvImage yuvImg = new YuvImage(workBuf, ImageFormat.NV21, w, h, null);
                yuvImg.compressToJpeg(new Rect(0, 0, w, h), JPEG_QUALITY, baos);
                byte[] jpegBytes = baos.toByteArray();

                // Return NV21 buffer to pool for zero-GC reuse
                if (workBuf.length == poolBufferSize) {
                    nv21Pool.offer(workBuf);
                }

                EncodedItem item;
                if (ramBytesInFlight.get() + jpegBytes.length <= MAX_RAM_SPOOL_BYTES) {
                    ramBytesInFlight.addAndGet(jpegBytes.length);
                    item = new EncodedItem((byte) 'F', seq, tsNs, jpegBytes, null);
                } else {
                    File ovf = new File(spoolDir, String.format(Locale.US, "ovf_%06d.jpg", seq));
                    try (FileOutputStream fos = new FileOutputStream(ovf)) {
                        fos.write(jpegBytes);
                    }
                    item = new EncodedItem((byte) 'F', seq, tsNs, null, ovf);
                }

                encodedCount.incrementAndGet();
                synchronized (orderLock) {
                    orderedVideoMap.put(seq, item);
                    orderLock.notifyAll();
                }
                if (seq % 6 == 0) {
                    notifyProgress();
                }
            } catch (Exception e) {
                Log.e(TAG, "Parallel 4K JPEG encode error", e);
                encodedCount.incrementAndGet();
                synchronized (orderLock) {
                    orderedVideoMap.put(seq, new EncodedItem((byte) 'F', seq, tsNs, new byte[0], null));
                    orderLock.notifyAll();
                }
            }
        });
    }

    /**
     * Converts Android YUV_420_888 into NV21 (VU interleaved) cleanly across Qualcomm, MediaTek, Exynos, and Tensor
     * without assuming VU memory aliasing or incurring per-pixel JNI ByteBuffer.get() overhead.
     */
    public static void extractYuv420ToNv21(Image img, byte[] nv21, int w, int h) {
        Image.Plane[] planes = img.getPlanes();
        ByteBuffer yBuf = planes[0].getBuffer();
        ByteBuffer uBuf = planes[1].getBuffer();
        ByteBuffer vBuf = planes[2].getBuffer();

        int yRowStride = planes[0].getRowStride();
        int uRowStride = planes[1].getRowStride();
        int vRowStride = planes[2].getRowStride();
        int uPixelStride = planes[1].getPixelStride();
        int vPixelStride = planes[2].getPixelStride();

        int ySize = w * h;

        // 1. Fast bulk copy Y plane
        yBuf.position(0);
        if (yRowStride == w) {
            yBuf.get(nv21, 0, ySize);
        } else {
            int pos = 0;
            for (int r = 0; r < h; r++) {
                yBuf.position(r * yRowStride);
                yBuf.get(nv21, pos, w);
                pos += w;
            }
        }

        // 2. Row-buffered copy of U & V planes into NV21 (V then U) — safe on all SoCs (NV12/NV21/I420)
        int chromaH = h / 2;
        int chromaW = w / 2;
        byte[] uRow = new byte[Math.max(uRowStride, chromaW * uPixelStride)];
        byte[] vRow = new byte[Math.max(vRowStride, chromaW * vPixelStride)];

        int outPos = ySize;
        for (int r = 0; r < chromaH; r++) {
            int uStart = r * uRowStride;
            int vStart = r * vRowStride;
            int uRead = Math.min(uRow.length, uBuf.limit() - uStart);
            int vRead = Math.min(vRow.length, vBuf.limit() - vStart);
            if (uRead > 0) {
                uBuf.position(uStart);
                uBuf.get(uRow, 0, uRead);
            }
            if (vRead > 0) {
                vBuf.position(vStart);
                vBuf.get(vRow, 0, vRead);
            }
            for (int c = 0; c < chromaW; c++) {
                nv21[outPos++] = vRow[c * vPixelStride];
                nv21[outPos++] = uRow[c * uPixelStride];
            }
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
                byte[] buf = new byte[9600]; // 100ms chunks
                while (recording && audioRecord != null) {
                    int n = audioRecord.read(buf, 0, buf.length);
                    if (n > 0) {
                        byte[] chunk = new byte[n];
                        System.arraycopy(buf, 0, chunk, 0, n);
                        if (!audioQueue.offer(chunk)) {
                            audioQueue.poll();
                            audioQueue.offer(chunk);
                        }
                        synchronized (orderLock) {
                            orderLock.notifyAll();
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
                audioThread.join(500);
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
                    client.setSendBufferSize(2 * 1024 * 1024);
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
        try (DataOutputStream out = new DataOutputStream(client.getOutputStream())) {
            long lastPingMs = System.currentTimeMillis();

            while (serverAlive && !client.isClosed()) {
                if (!recording && !draining && activeSessionJson == null) {
                    Thread.sleep(200);
                    if (System.currentTimeMillis() - lastPingMs > 1000) {
                        out.writeByte('P');
                        out.writeLong(0L);
                        out.writeInt(0);
                        out.flush();
                        lastPingMs = System.currentTimeMillis();
                    }
                    continue;
                }

                // 1. Send session start header once ('S' for 4K Studio, 'H' for Astro)
                String hdrJson = activeSessionJson;
                if (hdrJson != null && !sessionHeaderSent) {
                    byte[] jb = hdrJson.getBytes(StandardCharsets.UTF_8);
                    out.writeByte(sessionHeaderByte);
                    out.writeLong(0L);
                    out.writeInt(jb.length);
                    out.write(jb);
                    out.flush();
                    sessionHeaderSent = true;
                }

                boolean didWork = false;

                // 2. Drain audio chunks immediately from RAM
                byte[] pcm;
                while ((pcm = audioQueue.poll()) != null) {
                    out.writeByte('A');
                    out.writeLong(0L);
                    out.writeInt(pcm.length);
                    out.write(pcm);
                    didWork = true;
                }

                // 3. Drain ordered 4K frames directly from RAM (or overflow cache) and auto-clean immediately
                while (true) {
                    EncodedItem nextItem;
                    synchronized (orderLock) {
                        nextItem = orderedVideoMap.get(nextSendSeq);
                        if (nextItem != null) {
                            orderedVideoMap.remove(nextSendSeq);
                            nextSendSeq++;
                        }
                    }
                    if (nextItem == null) {
                        break;
                    }
                    didWork = true;
                    byte[] payload = nextItem.ramData;
                    if (payload != null) {
                        ramBytesInFlight.addAndGet(-payload.length);
                        if (payload.length > 0) {
                            out.writeByte(nextItem.packetType);
                            out.writeLong(nextItem.timestampNs);
                            out.writeInt(payload.length);
                            out.write(payload);
                            int sf = sentFrames.incrementAndGet();
                            if (sf % 5 == 0 || nextItem.packetType != (byte) 'F') {
                                notifyProgress();
                            }
                        }
                    } else if (nextItem.overflowFile != null && nextItem.overflowFile.exists()) {
                        long fLen = nextItem.overflowFile.length();
                        if (fLen > 0 && fLen <= Integer.MAX_VALUE) {
                            out.writeByte(nextItem.packetType);
                            out.writeLong(nextItem.timestampNs);
                            out.writeInt((int) fLen);
                            byte[] xfer = new byte[65536];
                            try (FileInputStream fis = new FileInputStream(nextItem.overflowFile)) {
                                int nRead;
                                while ((nRead = fis.read(xfer)) > 0) {
                                    out.write(xfer, 0, nRead);
                                }
                            }
                            int sf = sentFrames.incrementAndGet();
                            if (sf % 5 == 0 || nextItem.packetType != (byte) 'F') {
                                notifyProgress();
                            }
                        }
                        nextItem.overflowFile.delete(); // Auto-clean spool file immediately with 0 heap spike!
                    }
                }

                if (didWork) {
                    out.flush();
                    lastPingMs = System.currentTimeMillis();
                } else {
                    boolean allEncoded = (encodedCount.get() >= capturedFrames.get());
                    boolean mapEmpty;
                    synchronized (orderLock) {
                        mapEmpty = orderedVideoMap.isEmpty();
                    }
                    if (!recording && draining && allEncoded && mapEmpty && audioQueue.isEmpty()) {
                        out.writeByte('E');
                        out.writeLong(sentFrames.get());
                        out.writeInt(0);
                        out.flush();

                        purgeSpoolFiles();
                        ramBytesInFlight.set(0);
                        activeSessionJson = null;
                        sessionHeaderSent = false;
                        draining = false;
                        notifyProgress();
                    } else {
                        synchronized (orderLock) {
                            orderLock.wait(25);
                        }
                    }
                }
            }
        } catch (Exception e) {
            if (recording || draining) {
                Log.w(TAG, "Spool client disconnected: " + e.getMessage());
            }
        } finally {
            try {
                client.close();
            } catch (Exception ignored) {
            }
        }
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
        jpegWorkers.shutdownNow();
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
