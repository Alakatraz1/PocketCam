package com.pocketcam.app;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.graphics.ImageFormat;
import android.graphics.Rect;
import android.graphics.SurfaceTexture;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import org.json.JSONObject;
import android.os.Binder;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.util.Log;
import android.util.Range;
import android.util.Size;
import android.view.Surface;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.CopyOnWriteArrayList;

public class CameraStreamerService extends Service {
    private static final String TAG = "PocketCamSvc";
    private static final String CHANNEL_ID = "pocketcam_stream_channel";
    private static final int NOTIF_ID = 1001;

    public static final int VIDEO_PORT = 27183;
    public static final int CONTROL_PORT = 27184;

    public interface StateListener {
        void onStateChanged(StreamState state);
    }

    public static class StreamState {
        public String mode = "webcam"; // "webcam" | "4k_studio" | "astro"
        public String facing = "back";
        public int width = 1920;
        public int height = 1080;
        public int studioWidth = 3840;
        public int studioHeight = 2160;
        public int studioFps = 24;
        public int fps = 30;
        public float zoom = 1.0f;
        public float maxZoom = 8.0f;
        public boolean torch = false;
        public boolean hasFlash = true;
        public boolean hasOis = false;
        public int sensorOrientation = 90;
        public int userRotation = 0; // 0, 90, 180, 270
        public boolean mirror = false;
        public int connectedClients = 0;
        public String wifiIp = "";
        public String deviceModel = "";
        public boolean studioRecording = false;
        public boolean studioDraining = false;
        public int captured4k = 0;
        public int sent4k = 0;
        public int pending4k = 0;
        public long recSec = 0;

        // Astrophotography capabilities & live state
        public int astroTier = 2;
        public int rawWidth = 3840;
        public int rawHeight = 2160;
        public String cfa = "GBRG";
        public int isoMin = 100;
        public int isoMax = 3200;
        public int expMinMs = 1;
        public int expMaxMs = 300;
        public float npfRecSec = 6.0f;
        public boolean astroActive = false;
        public boolean astroCapturingDarks = false;
        public String astroSubMode = "overnight";
        public int astroIso = 1600;
        public int astroExpMs = 6000;
        public float astroFocusDist = 0.0f;
        public int astroTargetFrames = 150;
        public int astroBurstSize = 2;
        public int astroIntervalSec = 0;
        public int astroDurationMin = 240;
        public String astroAutoStopMode = "dawn";
        public String astroStopAtTime = "05:15";
        public boolean astroAutoStopDawn = true;
        public long astroRemainingSec = -1L;
        public boolean astroKeepRaw = false;
        public boolean astroStarTrails = true;
        public boolean astroPsfSharpen = true;
        public boolean astroAutoMode = true;
        public String astroWizardStep = "idle";
        public int astroWizardCountdown = 0;
        public int astroCaptured = 0;
        public int astroSent = 0;
        public long astroElapsedSec = 0;
        public float astroTempC = 30.0f;
        public boolean astroThermalCool = false;
        public boolean focusAssist = false;
        public String astroStatusMsg = "Astro ready";
    }

    public class LocalBinder extends Binder {
        public CameraStreamerService getService() {
            return CameraStreamerService.this;
        }
    }

    private final IBinder binder = new LocalBinder();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private StateListener stateListener;

    private HandlerThread cameraThread;
    private Handler cameraHandler;
    private HandlerThread imageReaderThread;
    private Handler imageReaderHandler;
    private PowerManager.WakeLock wakeLock;

    private CameraManager cameraManager;
    private CameraDevice cameraDevice;
    private CameraCaptureSession captureSession;
    private CaptureRequest.Builder captureBuilder;

    private MediaCodec encoder;
    private Surface encoderInputSurface;
    private volatile boolean encoderRunning = false;
    private Thread encoderDrainThread;
    private volatile byte[] latestCodecConfig = null;

    private ImageReader studioImageReader;
    private StudioSpoolManager spoolManager;
    private AstroCaptureManager astroManager;
    private volatile boolean focusAssist = false;
    private int encoderMaxWidth = 1920;
    private int encoderMaxHeight = 1080;

    private SurfaceTexture previewSurfaceTexture;
    private Surface previewSurface;

    private ServerSocket videoServerSocket;
    private ServerSocket controlServerSocket;
    private volatile boolean serversRunning = false;

    private static class ClientConn {
        final Socket socket;
        final OutputStream out;
        final ArrayBlockingQueue<byte[]> queue;
        final Runnable onOverflow;
        volatile boolean active = true;

        ClientConn(Socket s, boolean asyncQueue, Runnable onClosed, Runnable onOverflow) throws IOException {
            this.socket = s;
            this.out = s.getOutputStream();
            this.onOverflow = onOverflow;
            if (asyncQueue) {
                this.queue = new ArrayBlockingQueue<>(90);
                Thread writer = new Thread(() -> {
                    try {
                        while (active) {
                            byte[] pkt = queue.take();
                            out.write(pkt);
                            if (queue.isEmpty()) {
                                out.flush();
                            }
                        }
                    } catch (Exception ignored) {
                    } finally {
                        active = false;
                        closeQuietly();
                        if (onClosed != null) onClosed.run();
                    }
                }, "PocketCamVideoWriter");
                writer.start();
            } else {
                this.queue = null;
            }
        }

        void enqueueAsync(byte[] data, int offset, int len) {
            if (!active || queue == null) return;
            byte[] copy = new byte[len];
            System.arraycopy(data, offset, copy, 0, len);
            if (!queue.offer(copy)) {
                queue.clear();
                queue.offer(copy);
                if (onOverflow != null) onOverflow.run();
            }
        }

        synchronized void writePacket(byte[] data, int offset, int len) throws IOException {
            out.write(data, offset, len);
            out.flush();
        }

        void closeQuietly() {
            active = false;
            try {
                socket.close();
            } catch (Exception ignored) {
            }
        }
    }

    private final CopyOnWriteArrayList<ClientConn> videoClients = new CopyOnWriteArrayList<>();
    private final CopyOnWriteArrayList<ClientConn> controlClients = new CopyOnWriteArrayList<>();

    // Current camera parameters (mutated on cameraHandler)
    private String currentMode = "webcam"; // "webcam" | "4k_studio"
    private String currentFacing = "back";
    private int currentWidth = 1920;
    private int currentHeight = 1080;
    private int studioWidth = 3840;
    private int studioHeight = 2160;
    private int studioFps = 24;
    private Range<Integer> studioAeFpsRange = new Range<>(24, 24);
    private int currentFps = 30;
    private float currentZoom = 1.0f;
    private float currentMaxZoom = 8.0f;
    private boolean currentTorch = false;
    private boolean currentHasFlash = true;
    private boolean currentHasOis = false;
    private int currentSensorOrientation = 90;
    private Rect sensorActiveArray = null;
    private int userRotation = 0;
    private boolean userMirror = false;
    private volatile long encodedFrames = 0;
    private String astroWizardStep = "idle"; // "idle" | "cover_lens" | "capturing_darks" | "uncover_lens" | "capturing_sky"
    private int astroWizardCountdown = 0;
    private int wizardDarkCountOverride = 0;

    private final Runnable wizardCountdownTick = new Runnable() {
        @Override
        public void run() {
            if (!"uncover_lens".equals(astroWizardStep)) return;
            astroWizardCountdown--;
            if (astroWizardCountdown <= 0) {
                astroWizardCountdown = 0;
                launchSkyCaptureWithDrainWait(0);
            } else {
                broadcastState();
                if (cameraHandler != null) {
                    cameraHandler.postDelayed(this, 1000);
                }
            }
        }
    };

    private final Runnable retryRunnable = () -> {
        if (serversRunning && cameraDevice == null) {
            Log.i(TAG, "Auto-retrying camera pipeline...");
            restartPipelineInternal();
        }
    };

    private final Runnable recTicker = new Runnable() {
        @Override
        public void run() {
            boolean astroOn = (astroManager != null && astroManager.isActive());
            boolean spoolOn = (spoolManager != null && (spoolManager.isRecording() || spoolManager.isDraining()));
            if (astroOn || spoolOn) {
                broadcastState();
                cameraHandler.postDelayed(this, 500);
            }
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        cameraManager = (CameraManager) getSystemService(Context.CAMERA_SERVICE);

        PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
        if (pm != null) {
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "PocketCam::StreamWakeLock");
            wakeLock.setReferenceCounted(false);
            wakeLock.acquire();
        }

        cameraThread = new HandlerThread("PocketCamCameraThread");
        cameraThread.start();
        cameraHandler = new Handler(cameraThread.getLooper());

        imageReaderThread = new HandlerThread("PocketCam4KReader");
        imageReaderThread.start();
        imageReaderHandler = new Handler(imageReaderThread.getLooper());

        spoolManager = new StudioSpoolManager(this, () -> {
            if (cameraHandler != null) {
                cameraHandler.post(this::broadcastState);
            }
        });
        astroManager = new AstroCaptureManager(this, spoolManager, new AstroCaptureManager.Callback() {
            @Override
            public void onAstroStateChanged() {
                if (cameraHandler != null) {
                    cameraHandler.post(CameraStreamerService.this::broadcastState);
                }
            }

            @Override
            public void onAstroSessionFinished(boolean stoppedByUser) {
                if (cameraHandler != null) {
                    cameraHandler.post(() -> onAstroSessionFinishedInternal(stoppedByUser));
                }
            }
        });
        probeBestEncoderCeiling();

        startNetworkServers();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            Log.e(TAG, "CAMERA permission missing, stopping service");
            stopSelf();
            return START_NOT_STICKY;
        }

        startInForeground();
        cameraHandler.post(() -> {
            if (cameraDevice == null) {
                startPipelineInternal();
            } else {
                broadcastState();
            }
        });
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return binder;
    }

    @Override
    public void onDestroy() {
        serversRunning = false;
        closeServerSockets();
        if (astroManager != null) {
            astroManager.shutdown();
        }
        if (spoolManager != null) {
            spoolManager.shutdown();
        }

        if (cameraHandler != null) {
            final Object lock = new Object();
            cameraHandler.post(() -> {
                stopPipelineInternal();
                synchronized (lock) {
                    lock.notifyAll();
                }
            });
            synchronized (lock) {
                try {
                    lock.wait(1500);
                } catch (InterruptedException ignored) {
                }
            }
        }
        if (cameraThread != null) {
            cameraThread.quitSafely();
        }
        if (imageReaderThread != null) {
            imageReaderThread.quitSafely();
        }
        if (wakeLock != null && wakeLock.isHeld()) {
            wakeLock.release();
        }
        super.onDestroy();
    }

    private void startInForeground() {
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel ch = new NotificationChannel(
                    CHANNEL_ID,
                    "PocketCam Stream",
                    NotificationManager.IMPORTANCE_LOW
            );
            ch.setDescription("Keeps camera webcam & 4K studio capture active");
            nm.createNotificationChannel(ch);
        }

        Intent openIntent = new Intent(this, MainActivity.class);
        PendingIntent pi = PendingIntent.getActivity(
                this, 0, openIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );

        Notification notif = new Notification.Builder(this, CHANNEL_ID)
                .setContentTitle("PocketCam Active")
                .setContentText("Webcam & 4K Studio Capture ready")
                .setSmallIcon(android.R.drawable.ic_menu_camera)
                .setContentIntent(pi)
                .setOngoing(true)
                .build();

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            int fgsType = ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA;
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                fgsType |= ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE;
            }
            startForeground(NOTIF_ID, notif, fgsType);
        } else {
            startForeground(NOTIF_ID, notif);
        }
    }

    // ---- Public UI / Control API ----

    public void setStateListener(StateListener listener) {
        this.stateListener = listener;
        if (listener != null && cameraHandler != null) {
            cameraHandler.post(this::broadcastState);
        }
    }

    public void setMode(String mode) {
        cameraHandler.post(() -> {
            String m = mode == null ? "" : mode.toLowerCase(Locale.US);
            String norm;
            if ("4k".equals(m) || "4k_studio".equals(m)) {
                norm = "4k_studio";
            } else if ("astro".equals(m)) {
                norm = "astro";
            } else {
                norm = "webcam";
            }
            if (!norm.equals(currentMode)) {
                if (astroManager != null && astroManager.isActive()) {
                    astroManager.stopCapture(true);
                } else if (spoolManager.isRecording()) {
                    stopStudioRecordingInternal();
                }
                if (!"astro".equals(norm)) {
                    focusAssist = false;
                    cameraHandler.removeCallbacks(wizardCountdownTick);
                    astroWizardStep = "idle";
                    astroWizardCountdown = 0;
                    wizardDarkCountOverride = 0;
                }
                currentMode = norm;
                if (cameraDevice != null && encoderRunning) {
                    createCaptureSessionInternal();
                }
                broadcastState();
            } else {
                broadcastState();
            }
        });
    }

    public void setFocusAssist(boolean enabled) {
        cameraHandler.post(() -> {
            focusAssist = enabled;
            if (cameraDevice != null && captureSession != null && (astroManager == null || !astroManager.isActive())) {
                applyDynamicParameters();
            }
            broadcastState();
        });
    }

    public void toggleFocusAssist() {
        setFocusAssist(!focusAssist);
    }

    public void updateAstroConfig(String jsonStr) {
        cameraHandler.post(() -> {
            if (astroManager == null) return;
            try {
                JSONObject obj = new JSONObject(jsonStr);
                astroManager.getConfig().applyJson(obj, astroManager.getCapabilities());
                if ("astro".equals(currentMode) && cameraDevice != null && encoderRunning && !astroManager.isActive()) {
                    applyDynamicParameters();
                }
                broadcastState();
            } catch (Exception e) {
                Log.w(TAG, "Invalid ASTRO_CFG JSON: " + jsonStr, e);
            }
        });
    }

    public void setAstroAutoMode(boolean auto) {
        cameraHandler.post(() -> {
            if (astroManager == null) return;
            AstroCaptureManager.AstroConfig cfg = astroManager.getConfig();
            cfg.autoMode = auto;
            if (auto) {
                cfg.applyAutoPreset(astroManager.getCapabilities());
                if ("astro".equals(currentMode) && cameraDevice != null && encoderRunning && !astroManager.isActive()) {
                    applyDynamicParameters();
                }
            }
            broadcastState();
        });
    }

    public void startGuidedAstroWizard(int darkCountOverride) {
        cameraHandler.post(() -> {
            if (astroManager == null || cameraDevice == null) return;
            if (astroManager.isActive() || spoolManager.isRecording() || spoolManager.isDraining()) {
                return;
            }
            if (!"astro".equals(currentMode)) {
                currentMode = "astro";
                if (encoderRunning) {
                    createCaptureSessionInternal();
                }
            }
            cameraHandler.removeCallbacks(wizardCountdownTick);
            wizardDarkCountOverride = darkCountOverride;
            astroWizardCountdown = 0;
            astroWizardStep = "cleanup_choice";
            broadcastState();
        });
    }

    public void wizardSetCleanupChoice(boolean autoClean) {
        cameraHandler.post(() -> {
            if (!"cleanup_choice".equals(astroWizardStep)) return;
            if (astroManager != null) {
                astroManager.getConfig().keepRaw = !autoClean;
            }
            astroWizardStep = "cover_lens";
            broadcastState();
        });
    }

    public void setAstroKeepRaw(boolean keepRaw) {
        cameraHandler.post(() -> {
            if (astroManager != null) {
                astroManager.getConfig().keepRaw = keepRaw;
            }
            broadcastState();
        });
    }

    public void wizardConfirmCovered() {
        cameraHandler.post(() -> {
            if (!"cover_lens".equals(astroWizardStep)) return;
            if (astroManager == null || cameraDevice == null) {
                astroWizardStep = "idle";
                broadcastState();
                return;
            }
            if (astroManager.isActive() || spoolManager.isRecording() || spoolManager.isDraining()) {
                return;
            }
            astroWizardStep = "capturing_darks";
            astroWizardCountdown = 0;
            int cnt = wizardDarkCountOverride > 0 ? wizardDarkCountOverride : astroManager.getConfig().darkCount;
            startAstroCaptureInternal(true, cnt);
        });
    }

    public void wizardSkipDarks() {
        cameraHandler.post(() -> {
            if (!"cover_lens".equals(astroWizardStep)) return;
            astroWizardStep = "uncover_lens";
            astroWizardCountdown = 15;
            broadcastState();
            cameraHandler.removeCallbacks(wizardCountdownTick);
            cameraHandler.postDelayed(wizardCountdownTick, 1000);
        });
    }

    public void wizardConfirmUncovered() {
        cameraHandler.post(() -> {
            if (!"uncover_lens".equals(astroWizardStep)) return;
            cameraHandler.removeCallbacks(wizardCountdownTick);
            astroWizardCountdown = 0;
            launchSkyCaptureWithDrainWait(0);
        });
    }

    public void wizardExtendCountdown() {
        cameraHandler.post(() -> {
            if (!"uncover_lens".equals(astroWizardStep)) return;
            astroWizardCountdown = Math.min(120, astroWizardCountdown + 15);
            broadcastState();
        });
    }

    public void wizardCancel() {
        cameraHandler.post(() -> {
            cameraHandler.removeCallbacks(wizardCountdownTick);
            astroWizardStep = "idle";
            astroWizardCountdown = 0;
            wizardDarkCountOverride = 0;
            if (astroManager != null && astroManager.isActive()) {
                astroManager.stopCapture(true);
            }
            broadcastState();
        });
    }

    private void launchSkyCaptureWithDrainWait(int attempt) {
        if (!"uncover_lens".equals(astroWizardStep) && !"capturing_sky".equals(astroWizardStep)) {
            return;
        }
        if (astroManager == null || cameraDevice == null) {
            astroWizardStep = "idle";
            broadcastState();
            return;
        }
        if (astroManager.isActive() || spoolManager.isRecording() || spoolManager.isDraining()) {
            if (attempt < 25) {
                cameraHandler.postDelayed(() -> launchSkyCaptureWithDrainWait(attempt + 1), 300);
            } else {
                Log.w(TAG, "Timed out waiting for dark spool drain before sky capture");
                astroWizardStep = "idle";
                astroWizardCountdown = 0;
                broadcastState();
            }
            return;
        }
        astroWizardStep = "capturing_sky";
        astroWizardCountdown = 0;
        if (!"astro".equals(currentMode)) {
            currentMode = "astro";
        }
        startAstroCaptureInternal(false, 0);
    }

    public void startAstroCapture(boolean darks, int darkCountOverride) {
        cameraHandler.post(() -> {
            if (!"astro".equals(currentMode)) {
                currentMode = "astro";
            }
            startAstroCaptureInternal(darks, darkCountOverride);
        });
    }

    public void stopAstroCapture() {
        cameraHandler.post(() -> {
            if (astroManager != null && astroManager.isActive()) {
                astroManager.stopCapture(true);
            } else if (!"idle".equals(astroWizardStep)) {
                cameraHandler.removeCallbacks(wizardCountdownTick);
                astroWizardStep = "idle";
                astroWizardCountdown = 0;
                wizardDarkCountOverride = 0;
                broadcastState();
            }
        });
    }

    public void toggleAstroCapture() {
        cameraHandler.post(() -> {
            if (astroManager != null && astroManager.isActive()) {
                astroManager.stopCapture(true);
            } else if (!"idle".equals(astroWizardStep)) {
                cameraHandler.removeCallbacks(wizardCountdownTick);
                astroWizardStep = "idle";
                astroWizardCountdown = 0;
                wizardDarkCountOverride = 0;
                broadcastState();
            } else if (astroManager != null && astroManager.getConfig().autoMode) {
                startGuidedAstroWizard(0);
            } else {
                if (!"astro".equals(currentMode)) {
                    currentMode = "astro";
                }
                startAstroCaptureInternal(false, 0);
            }
        });
    }

    public void setAstroAutoStop(String mode, String stopAtTime, int durationMin, boolean autoStopDawn) {
        cameraHandler.post(() -> {
            if (astroManager == null) return;
            AstroCaptureManager.AstroConfig cfg = astroManager.getConfig();
            if ("dawn".equals(mode) || "clock".equals(mode) || "timer".equals(mode) || "frames".equals(mode) || "manual".equals(mode)) {
                cfg.autoStopMode = mode;
            }
            if (stopAtTime != null && stopAtTime.matches("^([01]?\\d|2[0-3]):[0-5]\\d$")) {
                String[] hm = stopAtTime.split(":");
                cfg.stopAtTime = String.format(Locale.US, "%02d:%02d",
                        Integer.parseInt(hm[0]), Integer.parseInt(hm[1]));
            }
            if (durationMin >= 0) {
                cfg.durationMin = durationMin;
                cfg.durationSec = 0;
            }
            cfg.autoStopDawn = "dawn".equals(mode) || autoStopDawn;
            cfg.clampTo(astroManager.getCapabilities());
            broadcastState();
        });
    }

    public void startStudioRecording() {
        cameraHandler.post(() -> {
            if (!"4k_studio".equals(currentMode)) {
                currentMode = "4k_studio";
            }
            startStudioRecordingInternal();
        });
    }

    public void stopStudioRecording() {
        cameraHandler.post(this::stopStudioRecordingInternal);
    }

    public void toggleStudioRecording() {
        cameraHandler.post(() -> {
            if (spoolManager.isRecording()) {
                stopStudioRecordingInternal();
            } else {
                if (!"4k_studio".equals(currentMode)) {
                    currentMode = "4k_studio";
                }
                startStudioRecordingInternal();
            }
        });
    }

    public void attachPreviewTexture(SurfaceTexture st) {
        cameraHandler.post(() -> {
            if (previewSurface != null) {
                previewSurface.release();
                previewSurface = null;
            }
            previewSurfaceTexture = st;
            if (st != null) {
                st.setDefaultBufferSize(currentWidth, currentHeight);
                previewSurface = new Surface(st);
            }
            if (cameraDevice == null || (encoderInputSurface == null && !spoolManager.isRecording())) {
                restartPipelineInternal();
            } else {
                createCaptureSessionInternal();
            }
        });
    }

    public void detachPreviewTexture(final SurfaceTexture st) {
        cameraHandler.post(() -> {
            if (previewSurfaceTexture == st) {
                previewSurfaceTexture = null;
            }
            if (captureSession != null) {
                try {
                    captureSession.close();
                } catch (Exception ignored) {
                }
                captureSession = null;
            }
            if (previewSurface != null) {
                previewSurface.release();
                previewSurface = null;
            }
            if (st != null) {
                try {
                    st.release();
                } catch (Exception ignored) {
                }
            }
            if (cameraDevice != null) {
                createCaptureSessionInternal();
            }
        });
    }

    public void flipCamera() {
        cameraHandler.post(() -> {
            if (spoolManager.isRecording() || (astroManager != null && astroManager.isActive())) return;
            currentFacing = "back".equals(currentFacing) ? "front" : "back";
            currentTorch = false;
            currentZoom = 1.0f;
            focusAssist = false;
            restartPipelineInternal();
        });
    }

    public void setFacing(String facing) {
        cameraHandler.post(() -> {
            if (spoolManager.isRecording() || (astroManager != null && astroManager.isActive())) return;
            String norm = "front".equalsIgnoreCase(facing) ? "front" : "back";
            if (!norm.equals(currentFacing)) {
                currentFacing = norm;
                currentTorch = false;
                currentZoom = 1.0f;
                focusAssist = false;
                restartPipelineInternal();
            } else {
                broadcastState();
            }
        });
    }

    public void setResolution(int w, int h) {
        cameraHandler.post(() -> {
            if (spoolManager.isRecording() || (astroManager != null && astroManager.isActive())) return;
            int cw = Math.min(w, encoderMaxWidth);
            int ch = Math.min(h, encoderMaxHeight);
            if (cw != currentWidth || ch != currentHeight) {
                currentWidth = cw;
                currentHeight = ch;
                if (previewSurfaceTexture != null) {
                    previewSurfaceTexture.setDefaultBufferSize(cw, ch);
                }
                restartPipelineInternal();
            }
        });
    }

    public void toggleTorch() {
        setTorch(!currentTorch);
    }

    public void setTorch(boolean enabled) {
        cameraHandler.post(() -> {
            if (!currentHasFlash) {
                currentTorch = false;
            } else {
                currentTorch = enabled;
            }
            applyDynamicParameters();
            broadcastState();
        });
    }

    public void setZoom(float zoom) {
        cameraHandler.post(() -> {
            float clamped = Math.max(1.0f, Math.min(currentMaxZoom, zoom));
            currentZoom = clamped;
            applyDynamicParameters();
            broadcastState();
        });
    }

    public void cycleRotation() {
        cameraHandler.post(() -> {
            if (spoolManager.isRecording() || (astroManager != null && astroManager.isActive())) return;
            userRotation = (userRotation + 90) % 360;
            broadcastState();
        });
    }

    public void setRotation(int deg) {
        cameraHandler.post(() -> {
            if (spoolManager.isRecording() || (astroManager != null && astroManager.isActive())) return;
            int norm = ((deg % 360) + 360) % 360;
            if (norm == 0 || norm == 90 || norm == 180 || norm == 270) {
                userRotation = norm;
            }
            broadcastState();
        });
    }

    public void toggleMirror() {
        setMirror(!userMirror);
    }

    public void setMirror(boolean mirror) {
        cameraHandler.post(() -> {
            if (spoolManager.isRecording() || (astroManager != null && astroManager.isActive())) return;
            userMirror = mirror;
            broadcastState();
        });
    }

    public void requestKeyframe() {
        cameraHandler.post(this::requestSyncFrameInternal);
    }

    private void probeBestEncoderCeiling() {
        try {
            MediaCodecList list = new MediaCodecList(MediaCodecList.REGULAR_CODECS);
            for (MediaCodecInfo info : list.getCodecInfos()) {
                if (!info.isEncoder()) continue;
                String[] types = info.getSupportedTypes();
                for (String t : types) {
                    if (MediaFormat.MIMETYPE_VIDEO_AVC.equalsIgnoreCase(t)) {
                        MediaCodecInfo.CodecCapabilities caps = info.getCapabilitiesForType(t);
                        MediaCodecInfo.VideoCapabilities vcaps = caps != null ? caps.getVideoCapabilities() : null;
                        if (vcaps != null) {
                            encoderMaxWidth = vcaps.getSupportedWidths().getUpper();
                            encoderMaxHeight = vcaps.getSupportedHeights().getUpper();
                            if (encoderMaxWidth >= 1920 && encoderMaxHeight >= 1080) {
                                return;
                            }
                        }
                    }
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "Encoder probe fallback to 1080p", e);
        }
        if (currentWidth > encoderMaxWidth || currentHeight > encoderMaxHeight) {
            currentWidth = Math.min(currentWidth, 1280);
            currentHeight = Math.min(currentHeight, 720);
        }
    }

    // ---- Astro Capture Session Lifecycle (on cameraHandler) ----

    private void startAstroCaptureInternal(boolean darks, int darkCountOverride) {
        if (astroManager == null || cameraDevice == null) return;
        if (astroManager.isActive() || spoolManager.isRecording() || spoolManager.isDraining()) {
            return;
        }
        focusAssist = false;
        stopEncoderOnlyInternal();
        closeStudioReaderInternal();
        if (astroManager.prepareSession(darks, darkCountOverride)) {
            createCaptureSessionInternal();
            cameraHandler.removeCallbacks(recTicker);
            cameraHandler.postDelayed(recTicker, 500);
            broadcastState();
        }
    }

    private void onAstroSessionFinishedInternal(boolean stoppedByUser) {
        if (captureSession != null) {
            try {
                captureSession.close();
            } catch (Exception ignored) {
            }
            captureSession = null;
        }
        if (astroManager != null) {
            astroManager.closeReader();
        }
        boolean finishedWizardDarks = !stoppedByUser && "capturing_darks".equals(astroWizardStep);
        if (finishedWizardDarks) {
            astroWizardStep = "uncover_lens";
            astroWizardCountdown = 15;
            cameraHandler.removeCallbacks(wizardCountdownTick);
            cameraHandler.postDelayed(wizardCountdownTick, 1000);
        } else {
            astroWizardStep = "idle";
            astroWizardCountdown = 0;
            wizardDarkCountOverride = 0;
            cameraHandler.removeCallbacks(wizardCountdownTick);
        }
        if (cameraDevice != null && serversRunning) {
            try {
                setupEncoderInternal(currentWidth, currentHeight, currentFps);
                createCaptureSessionInternal();
            } catch (Exception e) {
                Log.e(TAG, "Failed restoring preview after Astro session", e);
                restartPipelineInternal();
            }
        }
        broadcastState();
    }

    // ---- 4K Studio Recording Lifecycle (on cameraHandler) ----

    private void startStudioRecordingInternal() {
        if (spoolManager.isRecording() || spoolManager.isDraining() || cameraDevice == null) {
            return;
        }
        // Pause 1080p H.264 encoder so 100% of ISP & USB 2.0 bandwidth goes to 4K Studio spooling
        stopEncoderOnlyInternal();

        closeStudioReaderInternal();
        // Use zero-stall YUV_420_888 (0 ns ISP stall) with 14 buffers + immediate RAM handoff
        studioImageReader = ImageReader.newInstance(studioWidth, studioHeight, ImageFormat.YUV_420_888, 14);
        studioImageReader.setOnImageAvailableListener(reader -> {
            Image img = null;
            try {
                img = reader.acquireNextImage();
                if (img != null && spoolManager.isRecording()) {
                    spoolManager.submitYuvImage(img);
                }
            } catch (Exception e) {
                Log.w(TAG, "4K ImageReader error: " + e.getMessage());
            } finally {
                if (img != null) {
                    img.close();
                }
            }
        }, imageReaderHandler);

        spoolManager.startRecordingSession(studioWidth, studioHeight, studioFps, userRotation, userMirror);
        createCaptureSessionInternal();
        cameraHandler.removeCallbacks(recTicker);
        cameraHandler.postDelayed(recTicker, 500);
        broadcastState();
    }

    private void stopStudioRecordingInternal() {
        if (!spoolManager.isRecording()) return;
        spoolManager.stopRecordingSession();
        if (captureSession != null) {
            try {
                captureSession.close();
            } catch (Exception ignored) {
            }
            captureSession = null;
        }
        closeStudioReaderInternal();

        // Resume live viewfinder H.264 stream immediately while spool finishes draining!
        try {
            setupEncoderInternal(currentWidth, currentHeight, currentFps);
            createCaptureSessionInternal();
        } catch (Exception e) {
            Log.e(TAG, "Failed restoring live encoder after 4K stop", e);
            restartPipelineInternal();
        }
        broadcastState();
    }

    private void closeStudioReaderInternal() {
        if (studioImageReader != null) {
            try {
                studioImageReader.close();
            } catch (Exception ignored) {
            }
            studioImageReader = null;
        }
    }

    private void stopEncoderOnlyInternal() {
        encoderRunning = false;
        if (encoderDrainThread != null) {
            try {
                encoderDrainThread.join(600);
            } catch (InterruptedException ignored) {
            }
            encoderDrainThread = null;
        }
        if (encoder != null) {
            try {
                encoder.stop();
            } catch (Exception ignored) {
            }
            try {
                encoder.release();
            } catch (Exception ignored) {
            }
            encoder = null;
        }
        if (encoderInputSurface != null) {
            encoderInputSurface.release();
            encoderInputSurface = null;
        }
    }

    // ---- Camera2 + MediaCodec Pipeline (runs on cameraHandler) ----

    private void scheduleRetryPipeline(long delayMs) {
        if (!serversRunning || cameraHandler == null) return;
        cameraHandler.removeCallbacks(retryRunnable);
        cameraHandler.postDelayed(retryRunnable, delayMs);
    }

    private void restartPipelineInternal() {
        cameraHandler.removeCallbacks(retryRunnable);
        stopPipelineInternal();
        startPipelineInternal();
    }

    private void stopPipelineInternal() {
        if (captureSession != null) {
            try {
                captureSession.close();
            } catch (Exception ignored) {
            }
            captureSession = null;
        }
        if (cameraDevice != null) {
            try {
                cameraDevice.close();
            } catch (Exception ignored) {
            }
            cameraDevice = null;
        }
        closeStudioReaderInternal();
        stopEncoderOnlyInternal();
    }

    private void startPipelineInternal() {
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            return;
        }
        try {
            String camId = selectCameraId(currentFacing);
            if (camId == null) {
                Log.e(TAG, "No camera found for facing=" + currentFacing);
                return;
            }

            CameraCharacteristics chars = cameraManager.getCameraCharacteristics(camId);
            if (astroManager != null) {
                astroManager.updateCharacteristics(chars);
            }
            Integer sensorOri = chars.get(CameraCharacteristics.SENSOR_ORIENTATION);
            currentSensorOrientation = (sensorOri != null) ? sensorOri : 90;

            Boolean flashAvail = chars.get(CameraCharacteristics.FLASH_INFO_AVAILABLE);
            currentHasFlash = (flashAvail != null && flashAvail);
            if (!currentHasFlash) {
                currentTorch = false;
            }

            currentHasOis = false;
            int[] oisModes = chars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_OPTICAL_STABILIZATION);
            if (oisModes != null) {
                for (int m : oisModes) {
                    if (m == CaptureRequest.LENS_OPTICAL_STABILIZATION_MODE_ON) {
                        currentHasOis = true;
                        break;
                    }
                }
            }

            // Pick highest 16:9 4K YUV_420_888 resolution & zero-stall target FPS for this lens
            StreamConfigurationMap map = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
            studioWidth = 3840;
            studioHeight = 2160;
            studioFps = 24;
            if (map != null) {
                Size[] yuvSizes = map.getOutputSizes(ImageFormat.YUV_420_888);
                if (yuvSizes != null) {
                    boolean found3840 = false;
                    Size best169 = null;
                    for (Size sz : yuvSizes) {
                        if (sz.getWidth() == 3840 && sz.getHeight() == 2160) {
                            found3840 = true;
                            break;
                        }
                        if (Math.abs((sz.getWidth() / (double) sz.getHeight()) - (16.0 / 9.0)) < 0.05) {
                            if (best169 == null || sz.getWidth() > best169.getWidth()) {
                                best169 = sz;
                            }
                        }
                    }
                    if (!found3840 && best169 != null) {
                        studioWidth = best169.getWidth();
                        studioHeight = best169.getHeight();
                    }
                    long minDurNs = map.getOutputMinFrameDuration(
                            ImageFormat.YUV_420_888, new Size(studioWidth, studioHeight));
                    if (minDurNs > 0) {
                        int maxHwFps = (int) Math.round(1_000_000_000.0 / minDurNs);
                        studioFps = (maxHwFps >= 28) ? 30 : 24;
                    }
                }
            }

            // Select tightest AE FPS range that locks minimum FPS >= 24 (prevents indoor shutter drop to 10-15fps!)
            studioAeFpsRange = new Range<>(studioFps, studioFps);
            Range<Integer>[] aeRanges = chars.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES);
            if (aeRanges != null) {
                Range<Integer> exactMatch = null;
                Range<Integer> highMinMatch = null;
                for (Range<Integer> r : aeRanges) {
                    if (r.getLower() == studioFps && r.getUpper() == studioFps) {
                        exactMatch = r;
                        break;
                    }
                    if (r.getLower() >= 24 && r.getUpper() <= 30) {
                        highMinMatch = r;
                    } else if (highMinMatch == null && r.getUpper() == 30 && r.getLower() >= 15) {
                        highMinMatch = r;
                    }
                }
                if (exactMatch != null) {
                    studioAeFpsRange = exactMatch;
                } else if (highMinMatch != null) {
                    studioAeFpsRange = highMinMatch;
                }
            }

            sensorActiveArray = chars.get(CameraCharacteristics.SENSOR_INFO_ACTIVE_ARRAY_SIZE);
            currentMaxZoom = 8.0f;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                Range<Float> zr = chars.get(CameraCharacteristics.CONTROL_ZOOM_RATIO_RANGE);
                if (zr != null && zr.getUpper() != null) {
                    currentMaxZoom = Math.min(10.0f, zr.getUpper());
                }
            } else {
                Float maxDz = chars.get(CameraCharacteristics.SCALER_AVAILABLE_MAX_DIGITAL_ZOOM);
                if (maxDz != null) {
                    currentMaxZoom = Math.min(10.0f, maxDz);
                }
            }

            setupEncoderInternal(currentWidth, currentHeight, currentFps);

            cameraManager.openCamera(camId, new CameraDevice.StateCallback() {
                @Override
                public void onOpened(CameraDevice camera) {
                    cameraDevice = camera;
                    createCaptureSessionInternal();
                    broadcastState();
                }

                @Override
                public void onDisconnected(CameraDevice camera) {
                    Log.w(TAG, "Camera disconnected, scheduling retry");
                    camera.close();
                    if (cameraDevice == camera) {
                        cameraDevice = null;
                        captureSession = null;
                    }
                    broadcastState();
                    scheduleRetryPipeline(1500);
                }

                @Override
                public void onError(CameraDevice camera, int error) {
                    Log.e(TAG, "Camera error: " + error);
                    camera.close();
                    if (cameraDevice == camera) {
                        cameraDevice = null;
                        captureSession = null;
                    }
                    broadcastState();
                    scheduleRetryPipeline(1500);
                }
            }, cameraHandler);

        } catch (Exception e) {
            Log.e(TAG, "Failed to start camera pipeline", e);
            scheduleRetryPipeline(2000);
        }
    }

    private String selectCameraId(String facing) throws CameraAccessException {
        int wanted = "front".equalsIgnoreCase(facing)
                ? CameraCharacteristics.LENS_FACING_FRONT
                : CameraCharacteristics.LENS_FACING_BACK;

        for (String id : cameraManager.getCameraIdList()) {
            CameraCharacteristics c = cameraManager.getCameraCharacteristics(id);
            Integer lens = c.get(CameraCharacteristics.LENS_FACING);
            if (lens != null && lens == wanted) {
                return id;
            }
        }
        String[] all = cameraManager.getCameraIdList();
        return all.length > 0 ? all[0] : null;
    }

    private void setupEncoderInternal(int width, int height, int fps) throws IOException {
        int bitrate = (width >= 1920) ? 8_500_000 : 4_500_000;
        MediaFormat format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height);
        format.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        format.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
        format.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
        format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
        format.setInteger(MediaFormat.KEY_PRIORITY, 0);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            format.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
        }

        encoder = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        try {
            encoder.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        } catch (Exception fallbackEx) {
            MediaFormat basic = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height);
            basic.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
            basic.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
            basic.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
            basic.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
            encoder.reset();
            encoder.configure(basic, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        }

        encoderInputSurface = encoder.createInputSurface();
        encoder.start();
        encoderRunning = true;

        final MediaCodec activeEncoder = encoder;
        encoderDrainThread = new Thread(() -> drainEncoderLoop(activeEncoder), "PocketCamEncoderDrain");
        encoderDrainThread.start();
    }

    private void createCaptureSessionInternal() {
        if (cameraDevice == null) {
            return;
        }
        if (captureSession != null) {
            try {
                captureSession.close();
            } catch (Exception ignored) {
            }
            captureSession = null;
        }

        boolean isAstroCap = (astroManager != null && astroManager.isActive() && astroManager.getReaderSurface() != null);
        boolean is4kRec = (!isAstroCap && spoolManager != null && spoolManager.isRecording() && studioImageReader != null);
        if (!isAstroCap && !is4kRec && encoderInputSurface == null) {
            return;
        }

        try {
            List<Surface> targets = new ArrayList<>();

            if (isAstroCap) {
                Surface astroSurf = astroManager.getReaderSurface();
                targets.add(astroSurf);
                cameraDevice.createCaptureSession(targets, new CameraCaptureSession.StateCallback() {
                    @Override
                    public void onConfigured(CameraCaptureSession session) {
                        if (cameraDevice == null) return;
                        captureSession = session;
                        astroManager.onCaptureSessionReady(cameraDevice, session, cameraHandler);
                        broadcastState();
                    }

                    @Override
                    public void onConfigureFailed(CameraCaptureSession session) {
                        Log.e(TAG, "Astro CaptureSession configure failed");
                        if (astroManager != null && astroManager.isActive()) {
                            astroManager.stopCapture(false);
                        }
                    }
                }, cameraHandler);
                return;
            }

            if (is4kRec) {
                Surface yuvSurf = studioImageReader.getSurface();
                targets.add(yuvSurf);
                try {
                    captureBuilder = cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
                } catch (Exception e) {
                    captureBuilder = cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
                }
                captureBuilder.addTarget(yuvSurf);

                if (previewSurface != null && previewSurface.isValid()) {
                    targets.add(previewSurface);
                    captureBuilder.addTarget(previewSurface);
                }

                captureBuilder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);
                captureBuilder.set(CaptureRequest.EDGE_MODE, CaptureRequest.EDGE_MODE_FAST);
                captureBuilder.set(CaptureRequest.NOISE_REDUCTION_MODE, CaptureRequest.NOISE_REDUCTION_MODE_FAST);
                if (studioAeFpsRange != null) {
                    captureBuilder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, studioAeFpsRange);
                }
            } else {
                targets.add(encoderInputSurface);
                captureBuilder = cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
                captureBuilder.addTarget(encoderInputSurface);

                if (previewSurface != null && previewSurface.isValid()) {
                    targets.add(previewSurface);
                    captureBuilder.addTarget(previewSurface);
                }

                if ("astro".equals(currentMode)) {
                    // Star Focus Preview: lock manual infinity focus so user sees actual star sharpness!
                    captureBuilder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_OFF);
                    if (astroManager != null) {
                        captureBuilder.set(CaptureRequest.LENS_FOCUS_DISTANCE, astroManager.getConfig().focusDist);
                    }
                    captureBuilder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, new Range<>(15, 30));
                } else {
                    captureBuilder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);
                    captureBuilder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, new Range<>(currentFps, currentFps));
                }
            }

            applyParametersToBuilder(captureBuilder);

            cameraDevice.createCaptureSession(targets, new CameraCaptureSession.StateCallback() {
                @Override
                public void onConfigured(CameraCaptureSession session) {
                    if (cameraDevice == null) {
                        return;
                    }
                    captureSession = session;
                    try {
                        captureSession.setRepeatingRequest(captureBuilder.build(), null, cameraHandler);
                        if (!is4kRec) {
                            requestSyncFrameInternal();
                        }
                        broadcastState();
                    } catch (Exception e) {
                        Log.e(TAG, "Failed setRepeatingRequest", e);
                    }
                }

                @Override
                public void onConfigureFailed(CameraCaptureSession session) {
                    Log.e(TAG, "CameraCaptureSession configure failed");
                }
            }, cameraHandler);

        } catch (Exception e) {
            Log.e(TAG, "Failed createCaptureSession", e);
            if (cameraDevice != null) {
                try {
                    cameraDevice.close();
                } catch (Exception ignored) {
                }
                cameraDevice = null;
            }
            broadcastState();
            scheduleRetryPipeline(1500);
        }
    }

    private void applyParametersToBuilder(CaptureRequest.Builder b) {
        if (b == null) return;
        if (currentHasFlash) {
            b.set(CaptureRequest.FLASH_MODE,
                    currentTorch ? CaptureRequest.FLASH_MODE_TORCH : CaptureRequest.FLASH_MODE_OFF);
        }
        if (currentHasOis) {
            b.set(CaptureRequest.LENS_OPTICAL_STABILIZATION_MODE,
                    CaptureRequest.LENS_OPTICAL_STABILIZATION_MODE_ON);
        }
        if ("astro".equals(currentMode) && astroManager != null && !astroManager.isActive()) {
            b.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_OFF);
            b.set(CaptureRequest.LENS_FOCUS_DISTANCE, astroManager.getConfig().focusDist);
        }
        float effZoom = ("astro".equals(currentMode) && focusAssist)
                ? Math.min(currentMaxZoom, Math.max(4.0f, currentZoom))
                : currentZoom;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            b.set(CaptureRequest.CONTROL_ZOOM_RATIO, effZoom);
        } else if (sensorActiveArray != null && effZoom > 1.0f) {
            int cw = (int) (sensorActiveArray.width() / effZoom);
            int ch = (int) (sensorActiveArray.height() / effZoom);
            int cx = (sensorActiveArray.width() - cw) / 2;
            int cy = (sensorActiveArray.height() - ch) / 2;
            b.set(CaptureRequest.SCALER_CROP_REGION, new Rect(cx, cy, cx + cw, cy + ch));
        }
    }

    private void applyDynamicParameters() {
        if (captureSession == null || captureBuilder == null) return;
        try {
            applyParametersToBuilder(captureBuilder);
            captureSession.setRepeatingRequest(captureBuilder.build(), null, cameraHandler);
        } catch (Exception e) {
            Log.w(TAG, "Failed dynamic param update", e);
        }
    }

    private void requestSyncFrameInternal() {
        if (encoder == null || !encoderRunning) return;
        try {
            Bundle params = new Bundle();
            params.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
            encoder.setParameters(params);
        } catch (Exception ignored) {
        }
    }

    private void drainEncoderLoop(MediaCodec codec) {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        byte[] reusableBuf = new byte[512 * 1024];

        while (encoderRunning) {
            try {
                int outIdx = codec.dequeueOutputBuffer(info, 25_000);
                if (outIdx >= 0) {
                    ByteBuffer outBuf = codec.getOutputBuffer(outIdx);
                    if (outBuf != null && info.size > 0) {
                        if (reusableBuf.length < info.size) {
                            reusableBuf = new byte[info.size * 2];
                        }
                        outBuf.position(info.offset);
                        outBuf.limit(info.offset + info.size);
                        outBuf.get(reusableBuf, 0, info.size);

                        if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                            byte[] cfg = new byte[info.size];
                            System.arraycopy(reusableBuf, 0, cfg, 0, info.size);
                            latestCodecConfig = cfg;
                            broadcastVideoBytes(cfg, 0, cfg.length);
                        } else {
                            encodedFrames++;
                            boolean isKey = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                            byte[] cfg = latestCodecConfig;
                            if (isKey && cfg != null && !startsWithSps(reusableBuf, info.size)) {
                                broadcastVideoBytes(cfg, 0, cfg.length);
                            }
                            broadcastVideoBytes(reusableBuf, 0, info.size);
                        }
                    }
                    codec.releaseOutputBuffer(outIdx, false);
                }
            } catch (Exception e) {
                if (encoderRunning) {
                    Log.w(TAG, "Encoder drain error: " + e.getMessage());
                }
                break;
            }
        }
    }

    private boolean startsWithSps(byte[] data, int len) {
        if (len < 5) return false;
        if (data[0] == 0 && data[1] == 0 && data[2] == 0 && data[3] == 1) {
            return (data[4] & 0x1F) == 7;
        }
        if (data[0] == 0 && data[1] == 0 && data[2] == 1) {
            return (data[3] & 0x1F) == 7;
        }
        return false;
    }

    private void broadcastVideoBytes(byte[] data, int offset, int len) {
        if (videoClients.isEmpty()) return;
        for (ClientConn c : videoClients) {
            if (!c.active) {
                videoClients.remove(c);
                continue;
            }
            c.enqueueAsync(data, offset, len);
        }
    }

    // ---- TCP Video & Control Servers ----

    private void startNetworkServers() {
        serversRunning = true;

        Thread videoAcceptThread = new Thread(() -> {
            try {
                videoServerSocket = new ServerSocket();
                videoServerSocket.setReuseAddress(true);
                videoServerSocket.bind(new InetSocketAddress("0.0.0.0", VIDEO_PORT));
                while (serversRunning) {
                    Socket s = videoServerSocket.accept();
                    s.setTcpNoDelay(true);
                    s.setSendBufferSize(512 * 1024);

                    for (ClientConn old : videoClients) {
                        videoClients.remove(old);
                        old.closeQuietly();
                    }

                    final ClientConn[] holder = new ClientConn[1];
                    ClientConn conn = new ClientConn(s, true, () -> {
                        if (holder[0] != null) {
                            videoClients.remove(holder[0]);
                        }
                        if (cameraHandler != null) {
                            cameraHandler.post(this::broadcastState);
                        }
                    }, () -> {
                        if (cameraHandler != null) {
                            cameraHandler.post(this::requestSyncFrameInternal);
                        }
                    });
                    holder[0] = conn;

                    byte[] cfg = latestCodecConfig;
                    if (cfg != null) {
                        conn.enqueueAsync(cfg, 0, cfg.length);
                    }
                    videoClients.add(conn);
                    if (cameraHandler != null) {
                        cameraHandler.post(() -> {
                            requestSyncFrameInternal();
                            broadcastState();
                        });
                    }
                }
            } catch (IOException e) {
                if (serversRunning) {
                    Log.e(TAG, "Video server error", e);
                }
            }
        }, "PocketCamVideoServer");
        videoAcceptThread.start();

        Thread controlAcceptThread = new Thread(() -> {
            try {
                controlServerSocket = new ServerSocket();
                controlServerSocket.setReuseAddress(true);
                controlServerSocket.bind(new InetSocketAddress("0.0.0.0", CONTROL_PORT));
                while (serversRunning) {
                    Socket s = controlServerSocket.accept();
                    s.setTcpNoDelay(true);
                    ClientConn conn = new ClientConn(s, false, null, null);
                    controlClients.add(conn);
                    if (cameraHandler != null) {
                        cameraHandler.post(this::broadcastState);
                    }
                    Thread reader = new Thread(() -> handleControlClient(conn), "PocketCamCtrlClient");
                    reader.start();
                }
            } catch (IOException e) {
                if (serversRunning) {
                    Log.e(TAG, "Control server error", e);
                }
            }
        }, "PocketCamControlServer");
        controlAcceptThread.start();
    }

    private void handleControlClient(ClientConn conn) {
        try (BufferedReader br = new BufferedReader(
                new InputStreamReader(conn.socket.getInputStream(), StandardCharsets.UTF_8))) {
            String line;
            while (serversRunning && (line = br.readLine()) != null) {
                processControlCommand(line.trim());
            }
        } catch (IOException ignored) {
        } finally {
            controlClients.remove(conn);
            conn.closeQuietly();
        }
    }

    private void processControlCommand(String cmdLine) {
        if (cmdLine.isEmpty()) return;
        String[] parts = cmdLine.split("\\s+");
        String cmd = parts[0].toUpperCase(Locale.US);
        String arg = parts.length > 1 ? parts[1] : "";

        switch (cmd) {
            case "STATUS":
                cameraHandler.post(this::broadcastState);
                break;
            case "MODE":
                setMode(arg);
                break;
            case "RECORD":
                if ("start".equalsIgnoreCase(arg)) {
                    startStudioRecording();
                } else if ("stop".equalsIgnoreCase(arg)) {
                    stopStudioRecording();
                } else {
                    toggleStudioRecording();
                }
                break;
            case "FLIP":
                flipCamera();
                break;
            case "FACING":
                setFacing(arg);
                break;
            case "TORCH":
                if ("toggle".equalsIgnoreCase(arg)) {
                    toggleTorch();
                } else {
                    setTorch("on".equalsIgnoreCase(arg) || "1".equals(arg) || "true".equalsIgnoreCase(arg));
                }
                break;
            case "ZOOM":
                try {
                    setZoom(Float.parseFloat(arg));
                } catch (NumberFormatException ignored) {
                }
                break;
            case "SIZE":
                if (arg.contains("x")) {
                    String[] wh = arg.toLowerCase(Locale.US).split("x");
                    try {
                        int w = Integer.parseInt(wh[0]);
                        int h = Integer.parseInt(wh[1]);
                        setResolution(w, h);
                    } catch (Exception ignored) {
                    }
                }
                break;
            case "ROTATE":
                if ("cycle".equalsIgnoreCase(arg)) {
                    cycleRotation();
                } else {
                    try {
                        setRotation(Integer.parseInt(arg));
                    } catch (NumberFormatException ignored) {
                    }
                }
                break;
            case "MIRROR":
                if ("toggle".equalsIgnoreCase(arg)) {
                    toggleMirror();
                } else {
                    setMirror("on".equalsIgnoreCase(arg) || "1".equals(arg) || "true".equalsIgnoreCase(arg));
                }
                break;
            case "KEYFRAME":
                requestKeyframe();
                break;
            case "ASTRO_CFG": {
                int sp = cmdLine.indexOf(' ');
                if (sp > 0) {
                    updateAstroConfig(cmdLine.substring(sp + 1).trim());
                }
                break;
            }
            case "ASTRO_START":
                startAstroCapture(false, 0);
                break;
            case "ASTRO_GUIDED_START": {
                int cnt = 0;
                try {
                    if (!arg.isEmpty()) cnt = Integer.parseInt(arg);
                } catch (NumberFormatException ignored) {
                }
                startGuidedAstroWizard(cnt);
                break;
            }
            case "ASTRO_WIZARD_CLEANUP": {
                boolean autoClean = !("keep".equalsIgnoreCase(arg) || "false".equalsIgnoreCase(arg) || "0".equals(arg));
                wizardSetCleanupChoice(autoClean);
                break;
            }
            case "ASTRO_WIZARD_COVERED":
                wizardConfirmCovered();
                break;
            case "ASTRO_WIZARD_SKIP_DARKS":
                wizardSkipDarks();
                break;
            case "ASTRO_WIZARD_UNCOVERED":
                wizardConfirmUncovered();
                break;
            case "ASTRO_WIZARD_EXTEND":
                wizardExtendCountdown();
                break;
            case "ASTRO_WIZARD_CANCEL":
                wizardCancel();
                break;
            case "ASTRO_DARKS": {
                int cnt = 10;
                try {
                    if (!arg.isEmpty()) cnt = Integer.parseInt(arg);
                } catch (NumberFormatException ignored) {
                }
                startAstroCapture(true, cnt);
                break;
            }
            case "ASTRO_STOP":
                stopAstroCapture();
                break;
            case "FOCUS_ASSIST":
                if ("toggle".equalsIgnoreCase(arg)) {
                    toggleFocusAssist();
                } else {
                    setFocusAssist("on".equalsIgnoreCase(arg) || "1".equals(arg) || "true".equalsIgnoreCase(arg));
                }
                break;
            case "RESTART":
                cameraHandler.post(() -> {
                    if (!spoolManager.isRecording() && (astroManager == null || !astroManager.isActive())) {
                        restartPipelineInternal();
                    }
                });
                break;
        }
    }

    private void closeServerSockets() {
        try {
            if (videoServerSocket != null) videoServerSocket.close();
        } catch (Exception ignored) {
        }
        try {
            if (controlServerSocket != null) controlServerSocket.close();
        } catch (Exception ignored) {
        }
        for (ClientConn c : videoClients) c.closeQuietly();
        videoClients.clear();
        for (ClientConn c : controlClients) c.closeQuietly();
        controlClients.clear();
    }

    private void broadcastState() {
        final StreamState st = new StreamState();
        st.mode = currentMode;
        st.facing = currentFacing;
        st.width = currentWidth;
        st.height = currentHeight;
        st.studioWidth = studioWidth;
        st.studioHeight = studioHeight;
        st.studioFps = studioFps;
        st.fps = currentFps;
        st.zoom = currentZoom;
        st.maxZoom = currentMaxZoom;
        st.torch = currentTorch;
        st.hasFlash = currentHasFlash;
        st.hasOis = currentHasOis;
        st.sensorOrientation = currentSensorOrientation;
        st.userRotation = userRotation;
        st.mirror = userMirror;
        st.connectedClients = videoClients.size();
        st.wifiIp = detectWifiIp();
        st.deviceModel = Build.MANUFACTURER + " " + Build.MODEL;
        st.focusAssist = focusAssist;

        if (spoolManager != null) {
            boolean rawSpoolActive = spoolManager.isRecording();
            boolean astroRunningNow = (astroManager != null && astroManager.isActive());
            st.studioRecording = rawSpoolActive && !astroRunningNow;
            st.studioDraining = spoolManager.isDraining() && !astroRunningNow;
            st.captured4k = spoolManager.getCapturedFrames();
            st.sent4k = spoolManager.getSentFrames();
            st.pending4k = spoolManager.getPendingFrames();
            st.recSec = spoolManager.getElapsedSeconds();
        }

        if (astroManager != null) {
            AstroCaptureManager.AstroCapabilities ac = astroManager.getCapabilities();
            AstroCaptureManager.AstroConfig cfg = astroManager.getConfig();
            st.astroTier = ac.tier;
            st.rawWidth = ac.rawWidth;
            st.rawHeight = ac.rawHeight;
            st.cfa = ac.cfa;
            st.isoMin = ac.isoMin;
            st.isoMax = ac.isoMax;
            st.expMinMs = ac.expMinMs();
            st.expMaxMs = ac.expMaxMs();
            st.npfRecSec = ac.npfRecSec;

            st.astroActive = astroManager.isActive();
            st.astroCapturingDarks = astroManager.isCapturingDarks();
            st.astroSubMode = cfg.subMode;
            st.astroIso = cfg.iso;
            st.astroExpMs = cfg.exposureMs;
            st.astroFocusDist = cfg.focusDist;
            st.astroTargetFrames = astroManager.isActive() ? astroManager.getActiveTargetCount() : cfg.targetFrames;
            st.astroBurstSize = cfg.burstSize;
            st.astroIntervalSec = cfg.intervalSec;
            st.astroDurationMin = cfg.durationMin;
            st.astroAutoStopMode = cfg.autoStopMode;
            st.astroStopAtTime = cfg.stopAtTime;
            st.astroAutoStopDawn = cfg.autoStopDawn;
            st.astroRemainingSec = astroManager.getRemainingSeconds();
            st.astroKeepRaw = cfg.keepRaw;
            st.astroStarTrails = cfg.starTrails;
            st.astroPsfSharpen = cfg.psfSharpen;
            st.astroAutoMode = cfg.autoMode;
            st.astroWizardStep = astroWizardStep;
            st.astroWizardCountdown = astroWizardCountdown;
            st.astroCaptured = astroManager.getCapturedCount();
            st.astroSent = (spoolManager != null && st.astroActive) ? spoolManager.getSentFrames() : 0;
            st.astroElapsedSec = astroManager.getElapsedSeconds();
            st.astroTempC = astroManager.getLastBatteryTempC();
            st.astroThermalCool = astroManager.isThermalCooling();
            st.astroStatusMsg = astroManager.getStatusMsg();
        }

        boolean isStreaming = (cameraDevice != null && captureSession != null
                && (encoderRunning || st.studioRecording || st.astroActive));

        String json;
        try {
            JSONObject o = new JSONObject();
            o.put("mode", st.mode);
            o.put("facing", st.facing);
            o.put("width", st.width);
            o.put("height", st.height);
            o.put("studioWidth", st.studioWidth);
            o.put("studioHeight", st.studioHeight);
            o.put("studioFps", st.studioFps);
            o.put("fps", st.fps);
            o.put("zoom", Math.round(st.zoom * 100.0) / 100.0);
            o.put("maxZoom", Math.round(st.maxZoom * 100.0) / 100.0);
            o.put("torch", st.torch);
            o.put("hasFlash", st.hasFlash);
            o.put("hasOis", st.hasOis);
            o.put("sensorOrientation", st.sensorOrientation);
            o.put("userRotation", st.userRotation);
            o.put("mirror", st.mirror);
            o.put("clients", st.connectedClients);
            o.put("streaming", isStreaming);
            o.put("frames", encodedFrames);
            o.put("studioRecording", st.studioRecording);
            o.put("studioDraining", st.studioDraining);
            o.put("captured4k", st.captured4k);
            o.put("sent4k", st.sent4k);
            o.put("pending4k", st.pending4k);
            o.put("recSec", st.recSec);
            o.put("wifiIp", st.wifiIp);
            o.put("deviceModel", st.deviceModel);

            o.put("astroTier", st.astroTier);
            o.put("rawWidth", st.rawWidth);
            o.put("rawHeight", st.rawHeight);
            o.put("cfa", st.cfa);
            o.put("isoMin", st.isoMin);
            o.put("isoMax", st.isoMax);
            o.put("expMinMs", st.expMinMs);
            o.put("expMaxMs", st.expMaxMs);
            o.put("npfRecSec", st.npfRecSec);
            o.put("astroActive", st.astroActive);
            o.put("astroCapturingDarks", st.astroCapturingDarks);
            o.put("astroSubMode", st.astroSubMode);
            o.put("astroIso", st.astroIso);
            o.put("astroExpMs", st.astroExpMs);
            o.put("astroFocusDist", st.astroFocusDist);
            o.put("astroTargetFrames", st.astroTargetFrames);
            o.put("astroBurstSize", st.astroBurstSize);
            o.put("astroIntervalSec", st.astroIntervalSec);
            o.put("astroDurationMin", st.astroDurationMin);
            o.put("astroAutoStopMode", st.astroAutoStopMode);
            o.put("astroStopAtTime", st.astroStopAtTime);
            o.put("astroAutoStopDawn", st.astroAutoStopDawn);
            o.put("astroRemainingSec", st.astroRemainingSec);
            o.put("astroKeepRaw", st.astroKeepRaw);
            o.put("astroStarTrails", st.astroStarTrails);
            o.put("astroPsfSharpen", st.astroPsfSharpen);
            o.put("astroAutoMode", st.astroAutoMode);
            o.put("astroWizardStep", st.astroWizardStep);
            o.put("astroWizardCountdown", st.astroWizardCountdown);
            o.put("astroCaptured", st.astroCaptured);
            o.put("astroSent", st.astroSent);
            o.put("astroElapsedSec", st.astroElapsedSec);
            o.put("astroTempC", st.astroTempC);
            o.put("astroThermalCool", st.astroThermalCool);
            o.put("focusAssist", st.focusAssist);
            o.put("astroStatusMsg", st.astroStatusMsg);

            json = o.toString() + "\n";
        } catch (Exception e) {
            return;
        }
        byte[] jsonBytes = json.getBytes(StandardCharsets.UTF_8);

        for (ClientConn c : controlClients) {
            try {
                c.writePacket(jsonBytes, 0, jsonBytes.length);
            } catch (IOException e) {
                controlClients.remove(c);
                c.closeQuietly();
            }
        }

        StateListener l = stateListener;
        if (l != null) {
            mainHandler.post(() -> l.onStateChanged(st));
        }
    }

    private String detectWifiIp() {
        try {
            List<NetworkInterface> interfaces = Collections.list(NetworkInterface.getNetworkInterfaces());
            for (NetworkInterface intf : interfaces) {
                if (!intf.isUp() || intf.isLoopback()) continue;
                String name = intf.getName().toLowerCase(Locale.US);
                if (!name.startsWith("wlan") && !name.startsWith("eth") && !name.startsWith("rndis")) {
                    continue;
                }
                for (InetAddress addr : Collections.list(intf.getInetAddresses())) {
                    if (!addr.isLoopbackAddress() && addr instanceof Inet4Address) {
                        return addr.getHostAddress();
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return "";
    }
}
