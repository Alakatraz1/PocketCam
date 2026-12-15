package com.pocketcam.app;

import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.graphics.ImageFormat;
import android.graphics.Rect;
import android.graphics.YuvImage;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CaptureFailure;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.TotalCaptureResult;
import android.hardware.camera2.params.BlackLevelPattern;
import android.hardware.camera2.params.ColorSpaceTransform;
import android.hardware.camera2.params.LensShadingMap;
import android.hardware.camera2.params.RggbChannelVector;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;
import android.util.Range;
import android.util.Rational;
import android.util.Size;
import android.util.SizeF;
import android.view.Surface;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Calendar;
import java.util.Date;
import java.util.Iterator;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.zip.Deflater;
import java.util.zip.DeflaterOutputStream;

/**
 * Pure Dumb-Sensor Astrophotography Capture Controller.
 *
 * Bypasses smartphone ISP sharpening/denoising via Camera2 RAW_SENSOR (Tier 1)
 * or NR-OFF/Edge-OFF YUV_420_888 fallback (Tier 2), extracts per-frame HAL
 * black levels, color matrices, and LensShadingMap flat-fields, compresses off
 * the camera thread, and streams straight to Linux via StudioSpoolManager.
 */
public class AstroCaptureManager {
    private static final String TAG = "PocketCamAstro";
    private static final float THERMAL_THROTTLE_C = 43.0f;

    public interface Callback {
        void onAstroStateChanged();
        void onAstroSessionFinished(boolean stoppedByUser);
    }

    public static class AstroCapabilities {
        public boolean supportsRaw = false;
        public boolean supportsManualSensor = false;
        public int tier = 2; // 1 = 10/12-bit RAW_SENSOR Bayer, 2 = Manual YUV_420_888 fallback
        public int rawWidth = 3840;
        public int rawHeight = 2160;
        public String cfa = "GBRG";
        public int whiteLevel = 1023;
        public int[] blackLevelPattern = new int[]{64, 64, 64, 64};
        public int isoMin = 100;
        public int isoMax = 3200;
        public long expMinNs = 100_000L;
        public long expMaxNs = 300_000_000L;
        public long vendorMaxExpNs = 300_000_000L;
        public float minFocusDistance = 10.0f;
        public float hyperfocalDistance = 0.33f;
        public float focalLengthMm = 4.7f;
        public float aperture = 1.8f;
        public float pixelPitchUm = 0.8f;
        public float npfRecSec = 6.0f;
        public int sensorOrientation = 90;

        public long effectiveMaxExpNs() {
            return Math.max(expMaxNs, vendorMaxExpNs);
        }

        public int expMinMs() {
            return Math.max(1, (int) (expMinNs / 1_000_000L));
        }

        public int expMaxMs() {
            return (int) Math.min(30_000L, Math.max(100L, effectiveMaxExpNs() / 1_000_000L));
        }
    }

    public static class AstroConfig {
        public boolean autoMode = true;
        public boolean initialPresetApplied = false;
        public String subMode = "overnight"; // "overnight" | "photo" | "timelapse"
        public int iso = 1600;
        public int exposureMs = 4000;
        public float focusDist = 0.0f; // 0.0f = optical infinity
        public int targetFrames = 150;
        public int burstSize = 2;
        public int intervalSec = 0;
        public int durationMin = 240;
        public int durationSec = 0; // optional exact seconds override for short timer tests
        public String autoStopMode = "dawn"; // "dawn" | "clock" | "timer" | "frames" | "manual"
        public String stopAtTime = "05:15";   // 24h HH:MM
        public boolean autoStopDawn = true;
        public boolean keepRaw = false;
        public boolean starTrails = true;
        public boolean psfSharpen = true;
        public int darkCount = 10;

        public void applyAutoPreset(AstroCapabilities caps) {
            iso = Math.max(caps.isoMin, Math.min(caps.isoMax, 1600));
            double npfVal = caps.npfRecSec > 0.1f ? caps.npfRecSec : 4.0;
            double targetSec = Math.min(6.0, Math.max(2.0, Math.round(npfVal * 2.0) / 2.0));
            exposureMs = (int) Math.round(targetSec * 1000.0);
            focusDist = 0.0f;
            burstSize = 2;
            intervalSec = 0;
            keepRaw = false;
            starTrails = true;
            psfSharpen = true;
            darkCount = 10;
            if (!"clock".equals(autoStopMode) && !"timer".equals(autoStopMode) && !"frames".equals(autoStopMode)) {
                autoStopMode = "dawn";
                autoStopDawn = true;
            }
            clampTo(caps);
        }

        public void clampTo(AstroCapabilities caps) {
            iso = Math.max(caps.isoMin, Math.min(caps.isoMax, iso));
            exposureMs = Math.max(caps.expMinMs(), Math.min(caps.expMaxMs(), exposureMs));
            focusDist = Math.max(0.0f, Math.min(Math.max(0.5f, caps.minFocusDistance), focusDist));
            targetFrames = Math.max(0, Math.min(2000, targetFrames));
            burstSize = Math.max(1, Math.min(8, burstSize));
            intervalSec = Math.max(0, Math.min(120, intervalSec));
            durationMin = Math.max(0, Math.min(720, durationMin));
            durationSec = Math.max(0, Math.min(43200, durationSec));
            darkCount = Math.max(3, Math.min(30, darkCount));
        }

        public void applyJson(JSONObject obj, AstroCapabilities caps) {
            if (obj == null) return;
            boolean switchedToAuto = false;
            if (obj.has("autoMode")) {
                boolean nextAuto = obj.optBoolean("autoMode", autoMode);
                switchedToAuto = nextAuto && !autoMode;
                autoMode = nextAuto;
            }
            if (switchedToAuto && !obj.has("exposureMs") && !obj.has("iso")) {
                applyAutoPreset(caps);
            }
            String sm = obj.optString("subMode", subMode).toLowerCase(Locale.US);
            if ("overnight".equals(sm) || "photo".equals(sm) || "timelapse".equals(sm)) {
                subMode = sm;
            }
            String am = obj.optString("autoStopMode", autoStopMode).toLowerCase(Locale.US);
            if ("dawn".equals(am) || "clock".equals(am) || "timer".equals(am) || "frames".equals(am) || "manual".equals(am)) {
                autoStopMode = am;
                if ("dawn".equals(am)) {
                    autoStopDawn = true;
                }
            }
            if (obj.has("stopAtTime")) {
                String st = obj.optString("stopAtTime", stopAtTime).trim();
                if (st.matches("^([01]?\\d|2[0-3]):[0-5]\\d$")) {
                    String[] hm = st.split(":");
                    stopAtTime = String.format(Locale.US, "%02d:%02d",
                            Integer.parseInt(hm[0]), Integer.parseInt(hm[1]));
                }
            }
            if (obj.has("autoStopDawn")) autoStopDawn = obj.optBoolean("autoStopDawn", autoStopDawn);
            if (obj.has("iso")) iso = obj.optInt("iso", iso);
            if (obj.has("exposureMs")) exposureMs = obj.optInt("exposureMs", exposureMs);
            if (obj.has("focusDist")) focusDist = (float) obj.optDouble("focusDist", focusDist);
            if (obj.has("targetFrames")) targetFrames = obj.optInt("targetFrames", targetFrames);
            if (obj.has("burstSize")) burstSize = obj.optInt("burstSize", burstSize);
            if (obj.has("intervalSec")) intervalSec = obj.optInt("intervalSec", intervalSec);
            if (obj.has("durationMin")) durationMin = obj.optInt("durationMin", durationMin);
            if (obj.has("durationSec")) durationSec = obj.optInt("durationSec", durationSec);
            if (obj.has("keepRaw")) keepRaw = obj.optBoolean("keepRaw", keepRaw);
            if (obj.has("starTrails")) starTrails = obj.optBoolean("starTrails", starTrails);
            if (obj.has("psfSharpen")) psfSharpen = obj.optBoolean("psfSharpen", psfSharpen);
            if (obj.has("darkCount")) darkCount = obj.optInt("darkCount", darkCount);
            clampTo(caps);
        }
    }

    private static class PendingImage {
        final byte[] data;
        final int width;
        final int height;
        final long createdMs;

        PendingImage(byte[] data, int w, int h) {
            this.data = data;
            this.width = w;
            this.height = h;
            this.createdMs = System.currentTimeMillis();
        }
    }

    private static class CaptureMeta {
        final long timestampNs;
        final long exposureNs;
        final int iso;
        final float focusDistance;
        final float[] dynBlackLevel;
        final float[] asShotNeutral;
        final float[] ccm;
        final int lsmW;
        final int lsmH;
        final float[] lsmGains;
        final long createdMs;

        CaptureMeta(long ts, long expNs, int iso, float focus,
                    float[] dynBl, float[] neutral, float[] ccm,
                    int lsmW, int lsmH, float[] lsmGains) {
            this.timestampNs = ts;
            this.exposureNs = expNs;
            this.iso = iso;
            this.focusDistance = focus;
            this.dynBlackLevel = dynBl;
            this.asShotNeutral = neutral;
            this.ccm = ccm;
            this.lsmW = lsmW;
            this.lsmH = lsmH;
            this.lsmGains = lsmGains;
            this.createdMs = System.currentTimeMillis();
        }
    }

    private final Context context;
    private final StudioSpoolManager spoolManager;
    private final Callback callback;

    private final HandlerThread readerThread;
    private final Handler readerHandler;
    private final ExecutorService compressWorkers = Executors.newSingleThreadExecutor();

    private volatile AstroCapabilities caps = new AstroCapabilities();
    private final AstroConfig config = new AstroConfig();

    private ImageReader astroReader;
    private volatile boolean active = false;
    private volatile boolean capturingDarks = false;
    private volatile boolean stopRequested = false;
    private volatile boolean thermalCooling = false;
    private volatile boolean hasOis = false;
    private volatile float lastBatteryTempC = 30.0f;
    private volatile String statusMsg = "Astro sensor idle";

    private volatile long sessionStartMs = 0L;
    private volatile long sessionDeadlineMs = 0L;
    private int consecutiveDawnFrames = 0;
    private double nightSkyBaseline = -1.0;
    private volatile double lastSkyPct = 0.0;
    private final Runnable deadlineStopRunnable = () -> {
        if (active && !capturingDarks && !stopRequested) {
            Log.i(TAG, "Auto-stop sleep clock/timer reached — ending Astro session cleanly.");
            stopCapture(false);
        }
    };
    private final AtomicInteger capturedCount = new AtomicInteger(0);
    private int activeTotalTarget = 0;
    private int currentBurstIdx = 0;
    private int currentBurstGroup = 1;
    private long clampedExpNsForSession = 0L;

    private CameraDevice activeCamera;
    private CameraCaptureSession activeSession;
    private Handler cameraHandler;

    private final ConcurrentHashMap<Long, PendingImage> pendingImages = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<Long, CaptureMeta> pendingMetas = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<Long, Integer> seqIndexMap = new ConcurrentHashMap<>();
    private final ConcurrentHashMap<Long, Integer> burstGroupMap = new ConcurrentHashMap<>();
    private final AtomicInteger frameSequenceCounter = new AtomicInteger(0);
    private final AtomicInteger inFlightFrames = new AtomicInteger(0);
    private volatile boolean drainingSession = false;
    private final Runnable captureWatchdogRunnable = () -> {
        if (active && !stopRequested) {
            Log.w(TAG, "Capture watchdog timed out waiting for Camera2 callback — recovering next frame");
            int cur = inFlightFrames.decrementAndGet();
            if (cur < 0) inFlightFrames.set(0);
            scheduleNextCapture(500);
        }
    };

    public AstroCaptureManager(Context ctx, StudioSpoolManager spool, Callback cb) {
        this.context = ctx;
        this.spoolManager = spool;
        this.callback = cb;
        this.readerThread = new HandlerThread("PocketCamAstroReader");
        this.readerThread.start();
        this.readerHandler = new Handler(readerThread.getLooper());
    }

    public AstroCapabilities getCapabilities() {
        return caps;
    }

    public AstroConfig getConfig() {
        return config;
    }

    public boolean isActive() {
        return active;
    }

    public boolean isCapturingDarks() {
        return capturingDarks;
    }

    public boolean isThermalCooling() {
        return thermalCooling;
    }

    public float getLastBatteryTempC() {
        return lastBatteryTempC;
    }

    public String getStatusMsg() {
        return statusMsg;
    }

    public int getCapturedCount() {
        return capturedCount.get();
    }

    public int getActiveTargetCount() {
        return activeTotalTarget;
    }

    public long getElapsedSeconds() {
        if (!active) return 0L;
        return Math.max(0L, (System.currentTimeMillis() - sessionStartMs) / 1000L);
    }

    public long getRemainingSeconds() {
        if (!active || capturingDarks || sessionDeadlineMs <= 0L) return -1L;
        return Math.max(0L, (sessionDeadlineMs - System.currentTimeMillis()) / 1000L);
    }

    public Surface getReaderSurface() {
        return astroReader != null ? astroReader.getSurface() : null;
    }

    public static AstroCapabilities probeCapabilities(CameraCharacteristics chars) {
        AstroCapabilities c = new AstroCapabilities();
        if (chars == null) return c;

        Integer ori = chars.get(CameraCharacteristics.SENSOR_ORIENTATION);
        if (ori != null) c.sensorOrientation = ori;

        int[] availCaps = chars.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES);
        boolean hasRawCap = false;
        boolean hasManualCap = false;
        if (availCaps != null) {
            for (int cap : availCaps) {
                if (cap == CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES_RAW) {
                    hasRawCap = true;
                } else if (cap == CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES_MANUAL_SENSOR) {
                    hasManualCap = true;
                }
            }
        }
        c.supportsManualSensor = hasManualCap;

        StreamConfigurationMap map = chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        Size bestRaw = null;
        if (hasRawCap && map != null) {
            Size[] rawSizes = map.getOutputSizes(ImageFormat.RAW_SENSOR);
            if (rawSizes != null) {
                for (Size sz : rawSizes) {
                    if (bestRaw == null || (long) sz.getWidth() * sz.getHeight() > (long) bestRaw.getWidth() * bestRaw.getHeight()) {
                        bestRaw = sz;
                    }
                }
            }
        }

        if (hasRawCap && hasManualCap && bestRaw != null) {
            c.supportsRaw = true;
            c.tier = 1;
            c.rawWidth = bestRaw.getWidth();
            c.rawHeight = bestRaw.getHeight();
        } else {
            c.supportsRaw = false;
            c.tier = 2;
            if (map != null) {
                Size[] yuvSizes = map.getOutputSizes(ImageFormat.YUV_420_888);
                Size bestYuv = null;
                if (yuvSizes != null) {
                    for (Size sz : yuvSizes) {
                        if (bestYuv == null || (long) sz.getWidth() * sz.getHeight() > (long) bestYuv.getWidth() * bestYuv.getHeight()) {
                            bestYuv = sz;
                        }
                    }
                }
                if (bestYuv != null) {
                    c.rawWidth = bestYuv.getWidth();
                    c.rawHeight = bestYuv.getHeight();
                }
            }
        }

        Integer cfaInt = chars.get(CameraCharacteristics.SENSOR_INFO_COLOR_FILTER_ARRANGEMENT);
        if (cfaInt != null) {
            switch (cfaInt) {
                case CameraCharacteristics.SENSOR_INFO_COLOR_FILTER_ARRANGEMENT_RGGB:
                    c.cfa = "RGGB";
                    break;
                case CameraCharacteristics.SENSOR_INFO_COLOR_FILTER_ARRANGEMENT_GRBG:
                    c.cfa = "GRBG";
                    break;
                case CameraCharacteristics.SENSOR_INFO_COLOR_FILTER_ARRANGEMENT_GBRG:
                    c.cfa = "GBRG";
                    break;
                case CameraCharacteristics.SENSOR_INFO_COLOR_FILTER_ARRANGEMENT_BGGR:
                    c.cfa = "BGGR";
                    break;
                default:
                    c.cfa = "GBRG";
                    break;
            }
        }

        Integer wl = chars.get(CameraCharacteristics.SENSOR_INFO_WHITE_LEVEL);
        if (wl != null && wl > 0) c.whiteLevel = wl;

        BlackLevelPattern blp = chars.get(CameraCharacteristics.SENSOR_BLACK_LEVEL_PATTERN);
        if (blp != null) {
            int[] arr = new int[4];
            blp.copyTo(arr, 0);
            c.blackLevelPattern = arr;
        }

        Range<Integer> isoRange = chars.get(CameraCharacteristics.SENSOR_INFO_SENSITIVITY_RANGE);
        if (isoRange != null) {
            c.isoMin = isoRange.getLower();
            c.isoMax = isoRange.getUpper();
        }

        Range<Long> expRange = chars.get(CameraCharacteristics.SENSOR_INFO_EXPOSURE_TIME_RANGE);
        if (expRange != null) {
            c.expMinNs = expRange.getLower();
            c.expMaxNs = expRange.getUpper();
            c.vendorMaxExpNs = expRange.getUpper();
        }

        // Safely probe Xiaomi/vendor extended exposure key if present (e.g., 30s on Redmi Note 11T 5G)
        try {
            CameraCharacteristics.Key<long[]> xiKey =
                    new CameraCharacteristics.Key<>("xiaomi.sensor.info.exposureTimeRange", long[].class);
            long[] xiRange = chars.get(xiKey);
            if (xiRange != null && xiRange.length >= 2 && xiRange[1] > c.expMaxNs) {
                c.vendorMaxExpNs = Math.min(xiRange[1], 30_000_000_000L);
            }
        } catch (Throwable ignored) {
        }

        Float minFd = chars.get(CameraCharacteristics.LENS_INFO_MINIMUM_FOCUS_DISTANCE);
        if (minFd != null) c.minFocusDistance = minFd;
        Float hyp = chars.get(CameraCharacteristics.LENS_INFO_HYPERFOCAL_DISTANCE);
        if (hyp != null) c.hyperfocalDistance = hyp;

        float[] focals = chars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS);
        if (focals != null && focals.length > 0 && focals[0] > 0.1f) {
            c.focalLengthMm = focals[0];
        }
        float[] apertures = chars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_APERTURES);
        if (apertures != null && apertures.length > 0 && apertures[0] > 0.5f) {
            c.aperture = apertures[0];
        }
        SizeF phys = chars.get(CameraCharacteristics.SENSOR_INFO_PHYSICAL_SIZE);
        Size pxArr = chars.get(CameraCharacteristics.SENSOR_INFO_PIXEL_ARRAY_SIZE);
        if (phys != null && pxArr != null && pxArr.getWidth() > 0 && phys.getWidth() > 0.1f) {
            c.pixelPitchUm = (phys.getWidth() * 1000.0f) / pxArr.getWidth();
        }

        // NPF rule using 35mm-equivalent focal length so smartphone wide lenses avoid star trailing
        double eqFocal = (phys != null && phys.getWidth() > 0.5f)
                ? (c.focalLengthMm * 36.0 / phys.getWidth())
                : (c.focalLengthMm * 6.0);
        double npfRaw = (35.0 * c.aperture + 30.0 * c.pixelPitchUm) / Math.max(12.0, eqFocal);
        double maxAllow = Math.min(10.0, c.effectiveMaxExpNs() / 1_000_000_000.0);
        double clampedNpf = Math.max(1.0, Math.min(maxAllow, npfRaw));
        c.npfRecSec = (float) (Math.round(clampedNpf * 2.0) / 2.0);
        return c;
    }

    public void updateCharacteristics(CameraCharacteristics chars) {
        AstroCapabilities probed = probeCapabilities(chars);
        this.caps = probed;
        this.hasOis = false;
        if (chars != null) {
            int[] oisModes = chars.get(CameraCharacteristics.LENS_INFO_AVAILABLE_OPTICAL_STABILIZATION);
            if (oisModes != null) {
                for (int m : oisModes) {
                    if (m == CaptureRequest.LENS_OPTICAL_STABILIZATION_MODE_ON) {
                        this.hasOis = true;
                        break;
                    }
                }
            }
        }
        // On initial probe (in Auto mode) or out-of-range config, adopt optimal Astro preset
        if (config.autoMode && !config.initialPresetApplied) {
            config.applyAutoPreset(probed);
            config.initialPresetApplied = true;
        } else if (config.exposureMs > probed.expMaxMs() || config.exposureMs < probed.expMinMs()) {
            config.exposureMs = Math.round(probed.npfRecSec * 1000.0f);
        }
        config.clampTo(probed);
        statusMsg = String.format(Locale.US, "Tier %d Ready • %dx%d %s • NPF %.1fs",
                probed.tier, probed.rawWidth, probed.rawHeight,
                probed.tier == 1 ? probed.cfa : "YUV", probed.npfRecSec);
    }

    public synchronized boolean prepareSession(boolean darks, int darkCountOverride) {
        if (active) return false;
        closeReader();

        int fmt = (caps.tier == 1) ? ImageFormat.RAW_SENSOR : ImageFormat.YUV_420_888;
        astroReader = ImageReader.newInstance(caps.rawWidth, caps.rawHeight, fmt, 3);
        astroReader.setOnImageAvailableListener(this::onImageAvailable, readerHandler);

        pendingImages.clear();
        pendingMetas.clear();
        seqIndexMap.clear();
        burstGroupMap.clear();
        frameSequenceCounter.set(0);
        capturedCount.set(0);
        inFlightFrames.set(0);
        drainingSession = false;

        this.capturingDarks = darks;
        this.stopRequested = false;
        this.thermalCooling = false;
        this.consecutiveDawnFrames = 0;
        this.nightSkyBaseline = -1.0;
        this.lastSkyPct = 0.0;
        this.sessionStartMs = System.currentTimeMillis();
        this.sessionDeadlineMs = 0L;
        this.currentBurstIdx = 0;
        this.currentBurstGroup = 1;
        this.clampedExpNsForSession = Math.min(
                caps.effectiveMaxExpNs(),
                Math.max(caps.expMinNs, config.exposureMs * 1_000_000L)
        );
        if (darks) {
            this.activeTotalTarget = Math.max(3, darkCountOverride > 0 ? darkCountOverride : config.darkCount);
        } else if ("dawn".equals(config.autoStopMode)) {
            // Shoot continuously until adaptive sunrise/dawn detection triggers, with a 07:30 AM failsafe ceiling
            this.activeTotalTarget = 0;
            Calendar cal = Calendar.getInstance();
            int curHour = cal.get(Calendar.HOUR_OF_DAY);
            int curMin = cal.get(Calendar.MINUTE);
            if (curHour >= 18 || (curHour < 7) || (curHour == 7 && curMin < 30)) {
                if (curHour >= 18) cal.add(Calendar.DAY_OF_MONTH, 1);
                cal.set(Calendar.HOUR_OF_DAY, 7);
                cal.set(Calendar.MINUTE, 30);
                cal.set(Calendar.SECOND, 0);
                cal.set(Calendar.MILLISECOND, 0);
                this.sessionDeadlineMs = cal.getTimeInMillis();
            } else {
                this.sessionDeadlineMs = this.sessionStartMs + 12L * 3600_000L;
            }
        } else if ("clock".equals(config.autoStopMode)) {
            this.activeTotalTarget = 0;
            try {
                String[] hm = config.stopAtTime.split(":");
                Calendar cal = Calendar.getInstance();
                cal.set(Calendar.HOUR_OF_DAY, Integer.parseInt(hm[0]));
                cal.set(Calendar.MINUTE, Integer.parseInt(hm[1]));
                cal.set(Calendar.SECOND, 0);
                cal.set(Calendar.MILLISECOND, 0);
                if (cal.getTimeInMillis() <= this.sessionStartMs + 30_000L) {
                    cal.add(Calendar.DAY_OF_MONTH, 1);
                }
                this.sessionDeadlineMs = cal.getTimeInMillis();
            } catch (Exception e) {
                this.sessionDeadlineMs = this.sessionStartMs + Math.max(1, config.durationMin) * 60_000L;
            }
        } else if ("timer".equals(config.autoStopMode)) {
            this.activeTotalTarget = 0;
            long durMs = (config.durationSec > 0)
                    ? (config.durationSec * 1000L)
                    : (Math.max(1, config.durationMin) * 60_000L);
            this.sessionDeadlineMs = this.sessionStartMs + durMs;
        } else if ("frames".equals(config.autoStopMode)) {
            this.activeTotalTarget = Math.max(1, config.targetFrames);
        } else {
            this.activeTotalTarget = 0;
        }

        this.active = true;
        refreshBatteryTemp();

        String sessionId = new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date());
        String astroMode = darks ? "darks" : config.subMode;
        try {
            JSONObject hdr = new JSONObject();
            hdr.put("sessionKind", "astro");
            hdr.put("sessionId", sessionId);
            hdr.put("astroMode", astroMode);
            hdr.put("tier", caps.tier);
            hdr.put("width", caps.rawWidth);
            hdr.put("height", caps.rawHeight);
            hdr.put("cfa", caps.cfa);
            hdr.put("whiteLevel", caps.whiteLevel);
            JSONArray blArr = new JSONArray();
            for (int v : caps.blackLevelPattern) blArr.put(v);
            hdr.put("blackLevelPattern", blArr);
            hdr.put("focalLengthMm", caps.focalLengthMm);
            hdr.put("aperture", caps.aperture);
            hdr.put("pixelPitchUm", caps.pixelPitchUm);
            hdr.put("sensorOrientation", caps.sensorOrientation);
            hdr.put("deviceModel", Build.MANUFACTURER + " " + Build.MODEL);
            hdr.put("iso", config.iso);
            hdr.put("exposureMs", (int) (clampedExpNsForSession / 1_000_000L));
            hdr.put("targetFrames", activeTotalTarget);
            hdr.put("burstSize", config.burstSize);
            hdr.put("intervalSec", config.intervalSec);
            hdr.put("durationMin", config.durationMin);
            hdr.put("autoStopMode", config.autoStopMode);
            hdr.put("stopAtTime", config.stopAtTime);
            hdr.put("autoStopDawn", config.autoStopDawn);
            hdr.put("sessionDeadlineMs", sessionDeadlineMs);
            hdr.put("keepRaw", config.keepRaw);
            hdr.put("starTrails", config.starTrails);
            hdr.put("psfSharpen", config.psfSharpen);

            spoolManager.startAstroSession(hdr.toString());
        } catch (Exception e) {
            Log.e(TAG, "Failed creating astro header JSON", e);
        }

        statusMsg = darks
                ? String.format(Locale.US, "Capturing Dark 0/%d (cover lens)...", activeTotalTarget)
                : String.format(Locale.US, "Capturing %s • %.1fs ISO %d...",
                        config.subMode.toUpperCase(Locale.US), clampedExpNsForSession / 1e9, config.iso);
        notifyState();
        return true;
    }

    public void onCaptureSessionReady(CameraDevice cam, CameraCaptureSession session, Handler handler) {
        this.activeCamera = cam;
        this.activeSession = session;
        this.cameraHandler = handler;
        if (!active || stopRequested) return;
        handler.removeCallbacks(deadlineStopRunnable);
        if (!capturingDarks && sessionDeadlineMs > 0L) {
            long remMs = Math.max(250L, sessionDeadlineMs - System.currentTimeMillis());
            handler.postDelayed(deadlineStopRunnable, remMs);
        }
        scheduleNextCapture(150);
    }

    public synchronized void stopCapture(boolean byUser) {
        if (!active && !drainingSession) return;
        if (drainingSession) return;
        stopRequested = true;
        drainingSession = true;
        if (cameraHandler != null) {
            cameraHandler.removeCallbacks(deadlineStopRunnable);
            cameraHandler.removeCallbacks(captureWatchdogRunnable);
        }
        if (byUser && activeSession != null) {
            try {
                activeSession.abortCaptures();
            } catch (Exception ignored) {
            }
        }
        statusMsg = byUser
                ? "Stopping & flushing remaining frames to laptop..."
                : "Capture complete — compressing & streaming final frames...";
        notifyState();

        new Thread(() -> {
            long deadline = System.currentTimeMillis() + 15_000L;
            while (inFlightFrames.get() > 0 && System.currentTimeMillis() < deadline) {
                try {
                    Thread.sleep(30);
                } catch (InterruptedException ignored) {
                    break;
                }
            }
            active = false;
            drainingSession = false;
            spoolManager.stopAstroSession();
            statusMsg = byUser
                    ? "Astro session stopped — processing on laptop..."
                    : "Astro capture finished — processing on laptop...";
            notifyState();
            if (callback != null) {
                callback.onAstroSessionFinished(byUser);
            }
        }, "PocketCamAstroDrain").start();
    }

    private void scheduleNextCapture(long delayMs) {
        if (!active || stopRequested || cameraHandler == null) return;
        cameraHandler.postDelayed(this::triggerSingleFrame, delayMs);
    }

    private void triggerSingleFrame() {
        if (!active || stopRequested || activeCamera == null || activeSession == null || astroReader == null) {
            return;
        }

        if (activeTotalTarget > 0 && capturedCount.get() >= activeTotalTarget) {
            stopCapture(false);
            return;
        }
        if (!capturingDarks && sessionDeadlineMs > 0L && System.currentTimeMillis() >= sessionDeadlineMs) {
            stopCapture(false);
            return;
        }

        refreshBatteryTemp();
        if (lastBatteryTempC > THERMAL_THROTTLE_C) {
            thermalCooling = true;
            statusMsg = String.format(Locale.US, "Thermal cooldown (%.1f°C) — pausing 5s...", lastBatteryTempC);
            notifyState();
            scheduleNextCapture(5000);
            return;
        }
        thermalCooling = false;

        try {
            CaptureRequest.Builder b;
            try {
                b = activeCamera.createCaptureRequest(CameraDevice.TEMPLATE_MANUAL);
            } catch (Exception e) {
                b = activeCamera.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE);
            }
            b.addTarget(astroReader.getSurface());

            try {
                b.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_OFF);
            } catch (Exception ignored) {
            }
            b.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_OFF);
            b.set(CaptureRequest.SENSOR_SENSITIVITY, config.iso);
            b.set(CaptureRequest.SENSOR_EXPOSURE_TIME, clampedExpNsForSession);
            b.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_OFF);
            b.set(CaptureRequest.LENS_FOCUS_DISTANCE, config.focusDist);
            b.set(CaptureRequest.CONTROL_AWB_MODE, CaptureRequest.CONTROL_AWB_MODE_OFF);
            b.set(CaptureRequest.FLASH_MODE, CaptureRequest.FLASH_MODE_OFF);
            if (hasOis) {
                b.set(CaptureRequest.LENS_OPTICAL_STABILIZATION_MODE, CaptureRequest.LENS_OPTICAL_STABILIZATION_MODE_OFF);
            }
            try {
                b.set(CaptureRequest.NOISE_REDUCTION_MODE, CaptureRequest.NOISE_REDUCTION_MODE_OFF);
                b.set(CaptureRequest.EDGE_MODE, CaptureRequest.EDGE_MODE_OFF);
                b.set(CaptureRequest.HOT_PIXEL_MODE, CaptureRequest.HOT_PIXEL_MODE_OFF);
                b.set(CaptureRequest.COLOR_CORRECTION_ABERRATION_MODE, CaptureRequest.COLOR_CORRECTION_ABERRATION_MODE_OFF);
                b.set(CaptureRequest.STATISTICS_LENS_SHADING_MAP_MODE, CaptureRequest.STATISTICS_LENS_SHADING_MAP_MODE_ON);
            } catch (Exception ignored) {
            }

            final int thisBurstGrp = currentBurstGroup;
            inFlightFrames.incrementAndGet();
            if (cameraHandler != null) {
                cameraHandler.removeCallbacks(captureWatchdogRunnable);
                cameraHandler.postDelayed(captureWatchdogRunnable, (clampedExpNsForSession / 1_000_000L) + 25_000L);
            }
            activeSession.capture(b.build(), new CameraCaptureSession.CaptureCallback() {
                @Override
                public void onCaptureCompleted(CameraCaptureSession session, CaptureRequest request, TotalCaptureResult result) {
                    if (cameraHandler != null) {
                        cameraHandler.removeCallbacks(captureWatchdogRunnable);
                    }
                    if (stopRequested && !drainingSession) {
                        inFlightFrames.decrementAndGet();
                        return;
                    }
                    Long tsObj = result.get(TotalCaptureResult.SENSOR_TIMESTAMP);
                    long ts = (tsObj != null) ? tsObj : System.nanoTime();
                    Log.i(TAG, "onCaptureCompleted ts=" + ts);

                    int seqIdx = frameSequenceCounter.incrementAndGet();
                    seqIndexMap.put(ts, seqIdx);
                    burstGroupMap.put(ts, thisBurstGrp);

                    CaptureMeta meta = extractCaptureMeta(ts, result);
                    pendingMetas.put(ts, meta);
                    tryPairAndDispatch(ts);

                    int done = capturedCount.incrementAndGet();
                    long remSec = getRemainingSeconds();
                    if (capturingDarks) {
                        statusMsg = String.format(Locale.US, "Dark frame %d/%d • Temp %.1f°C",
                                done, activeTotalTarget, lastBatteryTempC);
                    } else if ("dawn".equals(config.autoStopMode)) {
                        statusMsg = String.format(Locale.US, "Astro #%d • Till Dawn (Sky %.0f%%) • %.1f°C",
                                done, lastSkyPct, lastBatteryTempC);
                    } else if (activeTotalTarget > 0) {
                        statusMsg = String.format(Locale.US, "Astro frame %d/%d • Temp %.1f°C",
                                done, activeTotalTarget, lastBatteryTempC);
                    } else if (remSec >= 0L) {
                        long rh = remSec / 3600L;
                        long rm = (remSec % 3600L) / 60L;
                        long rs = remSec % 60L;
                        String leftStr = rh > 0
                                ? String.format(Locale.US, "%dh%02dm left", rh, rm)
                                : String.format(Locale.US, "%dm%02ds left", rm, rs);
                        statusMsg = String.format(Locale.US, "Astro #%d • %s • %.1f°C",
                                done, leftStr, lastBatteryTempC);
                    } else {
                        statusMsg = String.format(Locale.US, "Astro frame %d (%s) • Temp %.1f°C",
                                done, config.subMode, lastBatteryTempC);
                    }
                    notifyState();

                    // Check completion or interval pause
                    if (activeTotalTarget > 0 && done >= activeTotalTarget) {
                        scheduleNextCapture(80);
                        return;
                    }
                    long nextDelay = 80;
                    if (!capturingDarks && ("timelapse".equals(config.subMode) || "overnight".equals(config.subMode))) {
                        currentBurstIdx++;
                        if (currentBurstIdx >= Math.max(1, config.burstSize)) {
                            currentBurstIdx = 0;
                            currentBurstGroup++;
                            if (config.intervalSec > 0) {
                                nextDelay = config.intervalSec * 1000L;
                            }
                        }
                    }
                    scheduleNextCapture(nextDelay);
                }

                @Override
                public void onCaptureFailed(CameraCaptureSession session, CaptureRequest request, CaptureFailure failure) {
                    if (cameraHandler != null) {
                        cameraHandler.removeCallbacks(captureWatchdogRunnable);
                    }
                    inFlightFrames.decrementAndGet();
                    Log.w(TAG, "Astro capture failed reason=" + failure.getReason());
                    if (clampedExpNsForSession > caps.expMaxNs) {
                        Log.w(TAG, "Clamping vendor exposure down to standard expMaxNs=" + caps.expMaxNs);
                        clampedExpNsForSession = caps.expMaxNs;
                        scheduleNextCapture(300);
                    } else if (active && !stopRequested) {
                        scheduleNextCapture(500);
                    }
                }
            }, cameraHandler);

        } catch (IllegalArgumentException iae) {
            if (cameraHandler != null) cameraHandler.removeCallbacks(captureWatchdogRunnable);
            inFlightFrames.decrementAndGet();
            if (clampedExpNsForSession > caps.expMaxNs) {
                Log.w(TAG, "HAL rejected vendor long exposure, clamping to " + caps.expMaxNs, iae);
                clampedExpNsForSession = caps.expMaxNs;
                scheduleNextCapture(200);
            } else {
                Log.e(TAG, "Astro capture request rejected", iae);
                stopCapture(false);
            }
        } catch (CameraAccessException e) {
            if (cameraHandler != null) cameraHandler.removeCallbacks(captureWatchdogRunnable);
            inFlightFrames.decrementAndGet();
            Log.e(TAG, "Astro capture exception", e);
            stopCapture(false);
        }
    }

    private void onImageAvailable(ImageReader reader) {
        Image img = null;
        try {
            img = reader.acquireNextImage();
            if (img == null) return;
            if (!active && !drainingSession) return;

            long ts = img.getTimestamp();
            int w = img.getWidth();
            int h = img.getHeight();
            Log.i(TAG, "onImageAvailable ts=" + ts + " fmt=" + img.getFormat() + " " + w + "x" + h);
            byte[] payload;
            double normSky = 0.0;

            if (img.getFormat() == ImageFormat.RAW_SENSOR) {
                Image.Plane p = img.getPlanes()[0];
                ByteBuffer buf = p.getBuffer();
                int rowStride = p.getRowStride();
                int rowBytes = w * 2;
                payload = new byte[h * rowBytes];
                buf.position(0);
                if (rowStride == rowBytes) {
                    buf.get(payload, 0, payload.length);
                } else {
                    for (int r = 0; r < h; r++) {
                        buf.position(r * rowStride);
                        buf.get(payload, r * rowBytes, rowBytes);
                    }
                }
                long sum = 0;
                int samples = 0;
                int step = Math.max(2, payload.length / 512) & ~1;
                for (int i = 0; i + 1 < payload.length; i += step) {
                    int val = (payload[i] & 0xFF) | ((payload[i + 1] & 0xFF) << 8);
                    sum += val;
                    samples++;
                }
                double avg = samples > 0 ? (double) sum / samples : 0.0;
                double bl0 = caps.blackLevelPattern[0];
                double denom = Math.max(1.0, caps.whiteLevel - bl0);
                normSky = Math.max(0.0, Math.min(1.0, (avg - bl0) / denom));
            } else {
                byte[] nv21 = new byte[w * h * 3 / 2];
                StudioSpoolManager.extractYuv420ToNv21(img, nv21, w, h);
                long sum = 0;
                int yLen = w * h;
                int step = Math.max(1, yLen / 512);
                int samples = 0;
                for (int i = 0; i < yLen; i += step) {
                    sum += (nv21[i] & 0xFF);
                    samples++;
                }
                normSky = samples > 0 ? Math.max(0.0, Math.min(1.0, ((double) sum / samples) / 255.0)) : 0.0;

                ByteArrayOutputStream baos = new ByteArrayOutputStream(1500 * 1024);
                YuvImage yuvImg = new YuvImage(nv21, ImageFormat.NV21, w, h, null);
                yuvImg.compressToJpeg(new Rect(0, 0, w, h), 98, baos);
                payload = baos.toByteArray();
            }

            lastSkyPct = Math.max(0.0, Math.min(100.0, normSky * 100.0));

            pendingImages.put(ts, new PendingImage(payload, w, h));
            tryPairAndDispatch(ts);
            pruneStalePending();

            // Adaptive Sunrise / Dawn Brightness Detector (tracks night baseline, resists brief flashes)
            if (!capturingDarks && (config.autoStopDawn || "dawn".equals(config.autoStopMode))) {
                int cNow = capturedCount.get();
                if (cNow <= 5) {
                    if (nightSkyBaseline < 0.0) {
                        nightSkyBaseline = normSky;
                    } else if (normSky < nightSkyBaseline) {
                        nightSkyBaseline = nightSkyBaseline * 0.7 + normSky * 0.3;
                    }
                }
                if (clampedExpNsForSession >= 1_500_000_000L && cNow >= 8) {
                    double base = Math.max(0.02, nightSkyBaseline >= 0.0 ? nightSkyBaseline : 0.12);
                    double thresh = Math.min(0.65, Math.max(0.36, base * 2.5 + 0.16));
                    if (normSky > thresh || normSky > 0.68) {
                        consecutiveDawnFrames++;
                        if (consecutiveDawnFrames >= 5) {
                            Log.i(TAG, String.format(Locale.US,
                                    "Sunrise / dawn twilight detected (sky=%.0f%%, base=%.0f%%) — auto-stopping!",
                                    lastSkyPct, base * 100.0));
                            stopCapture(false);
                        }
                    } else {
                        consecutiveDawnFrames = 0;
                    }
                }
            }
        } catch (Exception e) {
            Log.e(TAG, "Error reading astro frame", e);
        } finally {
            if (img != null) {
                img.close();
            }
        }
    }

    private void tryPairAndDispatch(long ts) {
        PendingImage pi = pendingImages.get(ts);
        CaptureMeta meta = pendingMetas.get(ts);
        if (pi == null || meta == null) return;
        pendingImages.remove(ts);
        pendingMetas.remove(ts);

        int idx = seqIndexMap.containsKey(ts) ? seqIndexMap.remove(ts) : frameSequenceCounter.get();
        int bGrp = burstGroupMap.containsKey(ts) ? burstGroupMap.remove(ts) : 1;
        final boolean isDark = capturingDarks;
        final int tier = caps.tier;
        final byte pktType = (tier == 1) ? (isDark ? (byte) 'K' : (byte) 'R') : (byte) 'Y';

        compressWorkers.execute(() -> {
            File pktFile = null;
            try {
                JSONObject mJson = new JSONObject();
                mJson.put("frameIndex", idx);
                mJson.put("burstGroup", bGrp);
                mJson.put("timestampNs", meta.timestampNs);
                mJson.put("exposureNs", meta.exposureNs);
                mJson.put("iso", meta.iso);
                mJson.put("focusDistance", meta.focusDistance);
                mJson.put("isDark", isDark);
                mJson.put("tier", tier);
                mJson.put("width", pi.width);
                mJson.put("height", pi.height);
                mJson.put("cfa", caps.cfa);
                mJson.put("whiteLevel", caps.whiteLevel);
                mJson.put("batteryTempC", lastBatteryTempC);
                mJson.put("format", tier == 1 ? "raw16_zlib" : "jpg");

                if (meta.dynBlackLevel != null) {
                    JSONArray a = new JSONArray();
                    for (float f : meta.dynBlackLevel) a.put(f);
                    mJson.put("dynamicBlackLevel", a);
                }
                if (meta.asShotNeutral != null) {
                    JSONArray a = new JSONArray();
                    for (float f : meta.asShotNeutral) a.put(f);
                    mJson.put("asShotNeutral", a);
                }
                if (meta.ccm != null) {
                    JSONArray a = new JSONArray();
                    for (float f : meta.ccm) a.put(f);
                    mJson.put("colorCorrectionTransform", a);
                }
                if (meta.lsmGains != null && meta.lsmW > 0 && meta.lsmH > 0) {
                    JSONObject lsm = new JSONObject();
                    lsm.put("gridW", meta.lsmW);
                    lsm.put("gridH", meta.lsmH);
                    JSONArray gArr = new JSONArray();
                    for (float f : meta.lsmGains) gArr.put(f);
                    lsm.put("gains", gArr);
                    mJson.put("lensShadingMap", lsm);
                }

                byte[] jsonBytes = mJson.toString().getBytes(StandardCharsets.UTF_8);
                byte[] rawData = pi.data;
                pktFile = spoolManager.allocateAstroTempFile();

                try (DataOutputStream dos = new DataOutputStream(
                        new BufferedOutputStream(new FileOutputStream(pktFile), 65536))) {
                    dos.writeInt(jsonBytes.length);
                    dos.write(jsonBytes);
                    dos.flush();
                    if (tier == 1) {
                        Deflater def = new Deflater(Deflater.BEST_SPEED);
                        DeflaterOutputStream defOut = new DeflaterOutputStream(dos, def, 65536);
                        try {
                            int off = 0;
                            while (off < rawData.length) {
                                int chunk = Math.min(262144, rawData.length - off);
                                defOut.write(rawData, off, chunk);
                                off += chunk;
                            }
                            defOut.finish();
                            defOut.flush();
                        } finally {
                            def.end();
                        }
                    } else {
                        dos.write(rawData);
                        dos.flush();
                    }
                }

                long pktLen = pktFile.length();
                spoolManager.submitAstroFile(pktType, meta.timestampNs, pktFile);
                Log.i(TAG, "Dispatched Astro file type=" + (char) pktType + " idx=" + idx + " bytes=" + pktLen);
            } catch (Throwable t) {
                Log.e(TAG, "Failed packing astro frame", t);
                if (pktFile != null) pktFile.delete();
            } finally {
                inFlightFrames.decrementAndGet();
            }
        });
    }

    private CaptureMeta extractCaptureMeta(long ts, TotalCaptureResult res) {
        Long exp = res.get(TotalCaptureResult.SENSOR_EXPOSURE_TIME);
        Integer isoVal = res.get(TotalCaptureResult.SENSOR_SENSITIVITY);
        Float foc = res.get(TotalCaptureResult.LENS_FOCUS_DISTANCE);

        float[] dbl = res.get(TotalCaptureResult.SENSOR_DYNAMIC_BLACK_LEVEL);
        if (dbl == null || dbl.length < 4) {
            dbl = new float[]{
                    caps.blackLevelPattern[0],
                    caps.blackLevelPattern[1],
                    caps.blackLevelPattern[2],
                    caps.blackLevelPattern[3]
            };
        }

        float[] neutral = null;
        Rational[] ncp = res.get(TotalCaptureResult.SENSOR_NEUTRAL_COLOR_POINT);
        if (ncp != null && ncp.length >= 3) {
            neutral = new float[]{ncp[0].floatValue(), ncp[1].floatValue(), ncp[2].floatValue()};
        }

        float[] ccmArr = null;
        ColorSpaceTransform cst = res.get(TotalCaptureResult.COLOR_CORRECTION_TRANSFORM);
        if (cst != null) {
            Rational[] els = new Rational[9];
            cst.copyElements(els, 0);
            ccmArr = new float[9];
            for (int i = 0; i < 9; i++) {
                ccmArr[i] = els[i].floatValue();
            }
        }

        int lsmW = 0;
        int lsmH = 0;
        float[] lsmGains = null;
        LensShadingMap lsm = res.get(TotalCaptureResult.STATISTICS_LENS_SHADING_CORRECTION_MAP);
        if (lsm != null) {
            lsmW = lsm.getColumnCount();
            lsmH = lsm.getRowCount();
            if (lsmW > 0 && lsmH > 0) {
                lsmGains = new float[lsmW * lsmH * 4];
                lsm.copyGainFactors(lsmGains, 0);
            }
        }

        return new CaptureMeta(
                ts,
                exp != null ? exp : clampedExpNsForSession,
                isoVal != null ? isoVal : config.iso,
                foc != null ? foc : config.focusDist,
                dbl,
                neutral,
                ccmArr,
                lsmW,
                lsmH,
                lsmGains
        );
    }

    private void pruneStalePending() {
        long now = System.currentTimeMillis();
        Iterator<Map.Entry<Long, PendingImage>> itImg = pendingImages.entrySet().iterator();
        while (itImg.hasNext()) {
            if (now - itImg.next().getValue().createdMs > 45_000L) itImg.remove();
        }
        Iterator<Map.Entry<Long, CaptureMeta>> itMeta = pendingMetas.entrySet().iterator();
        while (itMeta.hasNext()) {
            if (now - itMeta.next().getValue().createdMs > 45_000L) itMeta.remove();
        }
    }

    private void refreshBatteryTemp() {
        try {
            Intent bat = context.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
            if (bat != null) {
                int tenths = bat.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, 300);
                lastBatteryTempC = tenths / 10.0f;
            }
        } catch (Exception ignored) {
        }
    }

    public void closeReader() {
        if (astroReader != null) {
            try {
                astroReader.close();
            } catch (Exception ignored) {
            }
            astroReader = null;
        }
    }

    public void shutdown() {
        stopCapture(false);
        closeReader();
        compressWorkers.shutdownNow();
        readerThread.quitSafely();
    }

    private void notifyState() {
        if (callback != null) {
            callback.onAstroStateChanged();
        }
    }
}
