package com.pocketcam.app;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.TimePickerDialog;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.ServiceConnection;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Matrix;
import android.graphics.SurfaceTexture;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.provider.Settings;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.TextureView;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.SeekBar;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

public class MainActivity extends Activity implements CameraStreamerService.StateListener {
    private static final int REQ_PERMS = 101;

    private CameraStreamerService service;
    private boolean bound = false;

    private TextureView textureView;
    private Button tabWebcam;
    private Button tab4k;
    private Button tabAstro;
    private TextView statusBadge;
    private TextView subStatusText;
    private Button btnRes;
    private Button btnDim;

    private LinearLayout studioCard;
    private TextView studioInfoText;
    private Button btnRecord4k;

    private LinearLayout astroCard;
    private TextView astroTierText;
    private TextView astroInfoText;
    private Button btnAstroAutoMode;
    private Button btnAstroDarks;
    private Button btnAstroClock;
    private Button btnFocusAssist;
    private Button btnBatteryUnrestrict;
    private Button btnAstroStart;
    private String lastClockMode = "dawn";
    private String lastStopAtTime = "05:15";
    private int lastDurMin = 240;
    private boolean lastAutoDawn = true;
    private boolean lastAstroAutoMode = true;
    private boolean lastAstroActive = false;
    private String lastWizardStep = "idle";

    private FrameLayout wizardOverlay;
    private TextView wizardStepBadge;
    private TextView wizardTitleText;
    private TextView wizardBodyText;
    private Button wizardPrimaryBtn;
    private Button wizardSecondaryBtn;
    private Button wizardCancelBtn;

    private Button btnFlip;
    private Button btnRotate;
    private Button btnMirror;
    private Button btnTorch;
    private SeekBar zoomSlider;
    private TextView zoomLabel;
    private FrameLayout dimOverlay;

    private int lastStreamW = 1920;
    private int lastStreamH = 1080;
    private boolean updatingUiFromState = false;
    private boolean prevAstroSkyActive = false;
    private final Handler uiHandler = new Handler(Looper.getMainLooper());
    private final Runnable autoDimRunnable = () -> setDimMode(true);

    private final ServiceConnection conn = new ServiceConnection() {
        @Override
        public void onServiceConnected(ComponentName name, IBinder binder) {
            CameraStreamerService.LocalBinder lb = (CameraStreamerService.LocalBinder) binder;
            service = lb.getService();
            bound = true;
            service.setStateListener(MainActivity.this);
            if (textureView != null && textureView.isAvailable()) {
                service.attachPreviewTexture(textureView.getSurfaceTexture());
            }
        }

        @Override
        public void onServiceDisconnected(ComponentName name) {
            bound = false;
            service = null;
        }
    };

    private void dismissUsbPromptNotification() {
        android.app.NotificationManager nm =
                (android.app.NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) {
            nm.cancel(UsbPromptReceiver.PROMPT_NOTIF_ID);
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        dismissUsbPromptNotification();
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        dismissUsbPromptNotification();
        requestWindowFeature(Window.FEATURE_NO_TITLE);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true);
            setTurnScreenOn(true);
        }
        getWindow().addFlags(
                WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
                        | WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED
                        | WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON
        );
        getWindow().setStatusBarColor(Color.parseColor("#090D16"));
        getWindow().setNavigationBarColor(Color.parseColor("#090D16"));

        buildUi();
        ensurePermissionsAndStart();
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (hasCameraPermission()) {
            startAndBindService();
        }
    }

    @Override
    protected void onStop() {
        if (bound && service != null) {
            service.setStateListener(null);
        }
        super.onStop();
    }

    @Override
    protected void onDestroy() {
        if (bound) {
            try {
                unbindService(conn);
            } catch (Exception ignored) {
            }
            bound = false;
        }
        super.onDestroy();
    }

    private boolean hasCameraPermission() {
        return checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;
    }

    private void ensurePermissionsAndStart() {
        List<String> needed = new ArrayList<>();
        if (!hasCameraPermission()) {
            needed.add(Manifest.permission.CAMERA);
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.RECORD_AUDIO);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.POST_NOTIFICATIONS);
            }
        }
        if (!needed.isEmpty()) {
            requestPermissions(needed.toArray(new String[0]), REQ_PERMS);
        } else {
            startAndBindService();
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (hasCameraPermission()) {
            startAndBindService();
        } else {
            statusBadge.setText("CAMERA PERMISSION REQUIRED");
            statusBadge.setBackground(makePill("#DC2626", 20));
            subStatusText.setText("Grant Camera permission in Settings.");
        }
    }

    private void startAndBindService() {
        Intent svcIntent = new Intent(this, CameraStreamerService.class);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(svcIntent);
        } else {
            startService(svcIntent);
        }
        if (!bound) {
            bindService(svcIntent, conn, Context.BIND_AUTO_CREATE);
        }
    }

    private void buildUi() {
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#090D16"));

        // 1. Live Camera TextureView
        textureView = new TextureView(this);
        textureView.setSurfaceTextureListener(new TextureView.SurfaceTextureListener() {
            @Override
            public void onSurfaceTextureAvailable(SurfaceTexture surface, int width, int height) {
                configurePreviewTransform(width, height);
                if (bound && service != null) {
                    service.attachPreviewTexture(surface);
                }
            }

            @Override
            public void onSurfaceTextureSizeChanged(SurfaceTexture surface, int width, int height) {
                configurePreviewTransform(width, height);
            }

            @Override
            public boolean onSurfaceTextureDestroyed(SurfaceTexture surface) {
                if (bound && service != null) {
                    service.detachPreviewTexture(surface);
                    return false;
                }
                return true;
            }

            @Override
            public void onSurfaceTextureUpdated(SurfaceTexture surface) {
            }
        });
        root.addView(textureView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
                Gravity.CENTER
        ));

        // 2. Top Header Overlay with Mode Switcher (Webcam vs 4K Studio)
        LinearLayout topPanel = new LinearLayout(this);
        topPanel.setOrientation(LinearLayout.VERTICAL);
        topPanel.setPadding(dp(16), dp(18), dp(16), dp(16));
        topPanel.setBackground(makeScrim(true));

        // Segmented Mode Toggle Bar
        LinearLayout modeBar = new LinearLayout(this);
        modeBar.setOrientation(LinearLayout.HORIZONTAL);
        modeBar.setPadding(dp(4), dp(4), dp(4), dp(4));
        modeBar.setBackground(makePill("#CC0F172A", 22));
        LinearLayout.LayoutParams modeBarLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        modeBarLp.bottomMargin = dp(10);

        tabWebcam = makeTabButton("Webcam", true);
        tabWebcam.setOnClickListener(v -> {
            if (service != null) service.setMode("webcam");
        });

        tab4k = makeTabButton("4K Studio", false);
        tab4k.setOnClickListener(v -> {
            if (service != null) service.setMode("4k_studio");
        });

        tabAstro = makeTabButton("Astro", false);
        tabAstro.setOnClickListener(v -> {
            if (service != null) service.setMode("astro");
        });

        modeBar.addView(tabWebcam, new LinearLayout.LayoutParams(0, dp(36), 1f));
        modeBar.addView(tab4k, new LinearLayout.LayoutParams(0, dp(36), 1f));
        modeBar.addView(tabAstro, new LinearLayout.LayoutParams(0, dp(36), 1f));
        topPanel.addView(modeBar, modeBarLp);

        // Status Row
        LinearLayout topRow = new LinearLayout(this);
        topRow.setOrientation(LinearLayout.HORIZONTAL);
        topRow.setGravity(Gravity.CENTER_VERTICAL);

        statusBadge = new TextView(this);
        statusBadge.setText("USB WEBCAM READY");
        statusBadge.setTextColor(Color.WHITE);
        statusBadge.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        statusBadge.setTypeface(Typeface.DEFAULT_BOLD);
        statusBadge.setPadding(dp(12), dp(6), dp(12), dp(6));
        statusBadge.setBackground(makePill("#D97706", 20));
        LinearLayout.LayoutParams badgeLp = new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f
        );
        badgeLp.rightMargin = dp(8);
        topRow.addView(statusBadge, badgeLp);

        btnRes = makeSmallButton("1080p", "#1E293B");
        btnRes.setOnClickListener(v -> {
            if (service == null) return;
            if (lastStreamW >= 1920) {
                service.setResolution(1280, 720);
            } else {
                service.setResolution(1920, 1080);
            }
        });
        LinearLayout.LayoutParams resLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, dp(34)
        );
        resLp.rightMargin = dp(8);
        topRow.addView(btnRes, resLp);

        btnDim = makeSmallButton("OLED Dim", "#1E293B");
        btnDim.setOnClickListener(v -> setDimMode(true));
        topRow.addView(btnDim, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, dp(34)
        ));

        topPanel.addView(topRow);

        subStatusText = new TextView(this);
        subStatusText.setText("Plug USB cable into Linux PC — auto-connects");
        subStatusText.setTextColor(Color.parseColor("#CBD5E1"));
        subStatusText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        subStatusText.setPadding(dp(4), dp(6), dp(4), 0);
        topPanel.addView(subStatusText);

        root.addView(topPanel, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.TOP
        ));

        // 3. Bottom Control Dock (includes 4K Studio Capture Panel when in 4K mode)
        LinearLayout bottomDock = new LinearLayout(this);
        bottomDock.setOrientation(LinearLayout.VERTICAL);
        bottomDock.setPadding(dp(16), dp(16), dp(16), dp(22));
        bottomDock.setBackground(makeScrim(false));

        // 4K Studio Capture Panel (shown when mode == "4k_studio")
        studioCard = new LinearLayout(this);
        studioCard.setOrientation(LinearLayout.VERTICAL);
        studioCard.setPadding(dp(14), dp(12), dp(14), dp(12));
        studioCard.setBackground(makePill("#E60F172A", 16));
        studioCard.setVisibility(View.GONE);
        LinearLayout.LayoutParams scLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        scLp.bottomMargin = dp(12);

        studioInfoText = new TextView(this);
        studioInfoText.setText("4K Studio Spool • Sends raw 4K frames over USB & auto-cleans phone");
        studioInfoText.setTextColor(Color.parseColor("#E2E8F0"));
        studioInfoText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        studioInfoText.setGravity(Gravity.CENTER);
        studioInfoText.setPadding(0, 0, 0, dp(10));
        studioCard.addView(studioInfoText);

        btnRecord4k = new Button(this);
        btnRecord4k.setAllCaps(false);
        btnRecord4k.setText("●  RECORD 4K STUDIO VIDEO");
        btnRecord4k.setTextColor(Color.WHITE);
        btnRecord4k.setTypeface(Typeface.DEFAULT_BOLD);
        btnRecord4k.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        btnRecord4k.setBackground(makePill("#DC2626", 24));
        btnRecord4k.setOnClickListener(v -> {
            if (service != null) service.toggleStudioRecording();
        });
        studioCard.addView(btnRecord4k, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ));

        bottomDock.addView(studioCard, scLp);

        // Astrophotography Panel (shown when mode == "astro")
        astroCard = new LinearLayout(this);
        astroCard.setOrientation(LinearLayout.VERTICAL);
        astroCard.setPadding(dp(14), dp(12), dp(14), dp(12));
        astroCard.setBackground(makePill("#E60B1324", 16));
        astroCard.setVisibility(View.GONE);
        LinearLayout.LayoutParams acLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        acLp.bottomMargin = dp(12);

        astroTierText = new TextView(this);
        astroTierText.setText("Dumb-Sensor RAW Pipeline • Streams to PC & keeps 0 MB on phone");
        astroTierText.setTextColor(Color.parseColor("#38BDF8"));
        astroTierText.setTypeface(Typeface.DEFAULT_BOLD);
        astroTierText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        astroTierText.setGravity(Gravity.CENTER);
        astroTierText.setPadding(0, 0, 0, dp(4));
        astroCard.addView(astroTierText);

        astroInfoText = new TextView(this);
        astroInfoText.setText("Set tripod toward sky • Adjust settings from Laptop GUI");
        astroInfoText.setTextColor(Color.parseColor("#E2E8F0"));
        astroInfoText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        astroInfoText.setGravity(Gravity.CENTER);
        astroInfoText.setPadding(0, 0, 0, dp(10));
        astroCard.addView(astroInfoText);

        LinearLayout astroToolRow = new LinearLayout(this);
        astroToolRow.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams atrLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        );
        atrLp.bottomMargin = dp(8);

        btnAstroAutoMode = makeActionButton("✨ Auto", "#0284C7");
        btnAstroAutoMode.setOnClickListener(v -> {
            if (service != null) service.setAstroAutoMode(!lastAstroAutoMode);
        });
        btnAstroDarks = makeActionButton("10 Darks", "#334155");
        btnAstroDarks.setOnClickListener(v -> {
            if (service != null) service.startAstroCapture(true, 10);
        });
        btnAstroClock = makeActionButton("🌅 Dawn", "#0F766E");
        btnAstroClock.setOnClickListener(v -> showAutoStopClockDialog());
        btnFocusAssist = makeActionButton("Focus 4x", "#1E293B");
        btnFocusAssist.setOnClickListener(v -> {
            if (service != null) service.toggleFocusAssist();
        });
        btnBatteryUnrestrict = makeActionButton("Unrestrict", "#1E293B");
        btnBatteryUnrestrict.setOnClickListener(v -> openBatteryOptimizationSettings());

        addWeighted(astroToolRow, btnAstroAutoMode);
        addWeighted(astroToolRow, btnAstroDarks);
        addWeighted(astroToolRow, btnAstroClock);
        addWeighted(astroToolRow, btnFocusAssist);
        addWeighted(astroToolRow, btnBatteryUnrestrict);
        astroCard.addView(astroToolRow, atrLp);

        btnAstroStart = new Button(this);
        btnAstroStart.setAllCaps(false);
        btnAstroStart.setText("★  START AUTO ASTRO (GUIDED)");
        btnAstroStart.setTextColor(Color.WHITE);
        btnAstroStart.setTypeface(Typeface.DEFAULT_BOLD);
        btnAstroStart.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        btnAstroStart.setBackground(makePill("#0284C7", 24));
        btnAstroStart.setOnClickListener(v -> {
            if (service == null) return;
            if (lastAstroActive || !"idle".equals(lastWizardStep) || lastAstroAutoMode) {
                service.toggleAstroCapture();
            } else {
                new AlertDialog.Builder(this)
                        .setTitle("Raw Files Cleanup")
                        .setMessage("Auto-clean raw frames after final rendering, or keep them for manual one-tap cleanup later?")
                        .setPositiveButton("🧹 Auto-Clean After Render", (d, w) -> {
                            if (service != null) {
                                service.setAstroKeepRaw(false);
                                service.startAstroCapture(false, 0);
                            }
                        })
                        .setNeutralButton("💾 Keep Raw (Manual)", (d, w) -> {
                            if (service != null) {
                                service.setAstroKeepRaw(true);
                                service.startAstroCapture(false, 0);
                            }
                        })
                        .setNegativeButton("Cancel", null)
                        .show();
            }
        });
        astroCard.addView(btnAstroStart, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ));

        bottomDock.addView(astroCard, acLp);

        // Zoom Row
        LinearLayout zoomRow = new LinearLayout(this);
        zoomRow.setOrientation(LinearLayout.HORIZONTAL);
        zoomRow.setGravity(Gravity.CENTER_VERTICAL);
        zoomRow.setPadding(0, 0, 0, dp(10));

        zoomLabel = new TextView(this);
        zoomLabel.setText("1.0x");
        zoomLabel.setTextColor(Color.WHITE);
        zoomLabel.setTypeface(Typeface.DEFAULT_BOLD);
        zoomLabel.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        zoomLabel.setWidth(dp(46));
        zoomRow.addView(zoomLabel);

        zoomSlider = new SeekBar(this);
        zoomSlider.setMax(90);
        zoomSlider.setProgress(0);
        zoomSlider.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override
            public void onProgressChanged(SeekBar seekBar, int progress, boolean fromUser) {
                float z = 1.0f + (progress / 10.0f);
                zoomLabel.setText(String.format(Locale.US, "%.1fx", z));
                if (fromUser && !updatingUiFromState && service != null) {
                    service.setZoom(z);
                }
            }

            @Override
            public void onStartTrackingTouch(SeekBar seekBar) {
            }

            @Override
            public void onStopTrackingTouch(SeekBar seekBar) {
            }
        });
        zoomRow.addView(zoomSlider, new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f
        ));

        float[] presets = {1.0f, 2.0f, 5.0f};
        for (float pz : presets) {
            Button zb = makeSmallButton((int) pz + "x", "#334155");
            zb.setOnClickListener(v -> {
                if (service != null) service.setZoom(pz);
            });
            LinearLayout.LayoutParams zlp = new LinearLayout.LayoutParams(dp(42), dp(32));
            zlp.leftMargin = dp(6);
            zoomRow.addView(zb, zlp);
        }
        bottomDock.addView(zoomRow);

        // Action Buttons Row
        LinearLayout actionRow = new LinearLayout(this);
        actionRow.setOrientation(LinearLayout.HORIZONTAL);
        actionRow.setGravity(Gravity.CENTER);

        btnFlip = makeActionButton("Rear", "#0F766E");
        btnFlip.setOnClickListener(v -> {
            if (service != null) service.flipCamera();
        });

        btnRotate = makeActionButton("Rot 0°", "#1E293B");
        btnRotate.setOnClickListener(v -> {
            if (service != null) service.cycleRotation();
        });

        btnMirror = makeActionButton("Mirror", "#1E293B");
        btnMirror.setOnClickListener(v -> {
            if (service != null) service.toggleMirror();
        });

        btnTorch = makeActionButton("Torch", "#1E293B");
        btnTorch.setOnClickListener(v -> {
            if (service != null) service.toggleTorch();
        });

        Button btnStop = makeActionButton("Exit", "#991B1B");
        btnStop.setOnClickListener(v -> {
            stopService(new Intent(this, CameraStreamerService.class));
            finish();
        });

        addWeighted(actionRow, btnFlip);
        addWeighted(actionRow, btnRotate);
        addWeighted(actionRow, btnMirror);
        addWeighted(actionRow, btnTorch);
        addWeighted(actionRow, btnStop);

        bottomDock.addView(actionRow);

        root.addView(bottomDock, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.BOTTOM
        ));

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            root.setOnApplyWindowInsetsListener((v, insets) -> {
                android.graphics.Insets sys = insets.getInsets(
                        android.view.WindowInsets.Type.systemBars()
                                | android.view.WindowInsets.Type.displayCutout()
                );
                topPanel.setPadding(dp(16) + sys.left, dp(10) + sys.top, dp(16) + sys.right, dp(14));
                bottomDock.setPadding(dp(16) + sys.left, dp(16), dp(16) + sys.right, dp(16) + sys.bottom);
                return insets;
            });
        }

        // 3.5 Guided Auto Astro Wizard Overlay
        wizardOverlay = new FrameLayout(this);
        wizardOverlay.setBackgroundColor(Color.parseColor("#CC050A14"));
        wizardOverlay.setVisibility(View.GONE);
        wizardOverlay.setClickable(true);

        LinearLayout wizardCard = new LinearLayout(this);
        wizardCard.setOrientation(LinearLayout.VERTICAL);
        wizardCard.setGravity(Gravity.CENTER_HORIZONTAL);
        wizardCard.setBackground(makePill("#F00F172A", 24));
        wizardCard.setPadding(dp(22), dp(22), dp(22), dp(20));

        wizardStepBadge = new TextView(this);
        wizardStepBadge.setText("STEP 1 OF 3 • CALIBRATION");
        wizardStepBadge.setTextColor(Color.parseColor("#38BDF8"));
        wizardStepBadge.setTypeface(Typeface.DEFAULT_BOLD);
        wizardStepBadge.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        wizardStepBadge.setPadding(dp(12), dp(4), dp(12), dp(4));
        wizardStepBadge.setBackground(makePill("#1E293B", 12));
        wizardCard.addView(wizardStepBadge, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        wizardTitleText = new TextView(this);
        wizardTitleText.setText("Cover the Rear Camera Lens");
        wizardTitleText.setTextColor(Color.WHITE);
        wizardTitleText.setTypeface(Typeface.DEFAULT_BOLD);
        wizardTitleText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 19);
        wizardTitleText.setGravity(Gravity.CENTER);
        wizardTitleText.setPadding(0, dp(12), 0, dp(8));
        wizardCard.addView(wizardTitleText);

        wizardBodyText = new TextView(this);
        wizardBodyText.setText("Cover the lens completely so zero light enters.");
        wizardBodyText.setTextColor(Color.parseColor("#CBD5E1"));
        wizardBodyText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        wizardBodyText.setGravity(Gravity.CENTER);
        wizardBodyText.setPadding(0, 0, 0, dp(16));
        wizardCard.addView(wizardBodyText);

        wizardPrimaryBtn = new Button(this);
        wizardPrimaryBtn.setAllCaps(false);
        wizardPrimaryBtn.setText("✓  Lens Covered — Capture 10 Darks");
        wizardPrimaryBtn.setTextColor(Color.WHITE);
        wizardPrimaryBtn.setTypeface(Typeface.DEFAULT_BOLD);
        wizardPrimaryBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        wizardPrimaryBtn.setBackground(makePill("#0284C7", 24));
        wizardPrimaryBtn.setOnClickListener(v -> {
            if (service == null) return;
            if ("cleanup_choice".equals(lastWizardStep)) {
                service.wizardSetCleanupChoice(true);
            } else if ("cover_lens".equals(lastWizardStep)) {
                service.wizardConfirmCovered();
            } else if ("uncover_lens".equals(lastWizardStep)) {
                service.wizardConfirmUncovered();
            }
        });
        LinearLayout.LayoutParams wpLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(50)
        );
        wpLp.bottomMargin = dp(10);
        wizardCard.addView(wizardPrimaryBtn, wpLp);

        LinearLayout wizardSubRow = new LinearLayout(this);
        wizardSubRow.setOrientation(LinearLayout.HORIZONTAL);
        wizardSecondaryBtn = makeActionButton("Skip Darks", "#334155");
        wizardSecondaryBtn.setOnClickListener(v -> {
            if (service == null) return;
            if ("cleanup_choice".equals(lastWizardStep)) {
                service.wizardSetCleanupChoice(false);
            } else if ("cover_lens".equals(lastWizardStep)) {
                service.wizardSkipDarks();
            } else if ("uncover_lens".equals(lastWizardStep)) {
                service.wizardExtendCountdown();
            }
        });
        wizardCancelBtn = makeActionButton("Cancel", "#7F1D1D");
        wizardCancelBtn.setOnClickListener(v -> {
            if (service != null) service.wizardCancel();
        });
        addWeighted(wizardSubRow, wizardSecondaryBtn);
        addWeighted(wizardSubRow, wizardCancelBtn);
        wizardCard.addView(wizardSubRow, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(40)
        ));

        FrameLayout.LayoutParams wcLp = new FrameLayout.LayoutParams(
                dp(340), ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER
        );
        wcLp.setMargins(dp(16), dp(16), dp(16), dp(16));
        wizardOverlay.addView(wizardCard, wcLp);
        root.addView(wizardOverlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
        ));

        // 4. Pure Black OLED Saver Overlay (tap anywhere to wake)
        dimOverlay = new FrameLayout(this);
        dimOverlay.setBackgroundColor(Color.BLACK);
        dimOverlay.setVisibility(View.GONE);
        TextView dimHint = new TextView(this);
        dimHint.setText("PocketCam Active (OLED Power Saver)\nDO NOT press Power button (keeps Android from killing capture)\nTap anywhere to show preview");
        dimHint.setTextColor(Color.parseColor("#475569"));
        dimHint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        dimHint.setGravity(Gravity.CENTER);
        dimOverlay.addView(dimHint, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER
        ));
        dimOverlay.setOnClickListener(v -> setDimMode(false));
        root.addView(dimOverlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
        ));

        setContentView(root);
    }

    private void setDimMode(boolean dim) {
        if (!dim) {
            uiHandler.removeCallbacks(autoDimRunnable);
        }
        dimOverlay.setVisibility(dim ? View.VISIBLE : View.GONE);
        WindowManager.LayoutParams lp = getWindow().getAttributes();
        lp.screenBrightness = dim ? 0.01f : WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE;
        getWindow().setAttributes(lp);
    }

    private void openBatteryOptimizationSettings() {
        try {
            Intent i = new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS);
            startActivity(i);
        } catch (Exception e) {
            try {
                Intent i = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                        Uri.parse("package:" + getPackageName()));
                startActivity(i);
            } catch (Exception ignored) {
            }
        }
    }

    private void showAutoStopClockDialog() {
        String[] options = new String[]{
                "🌅 Till Dawn (Auto Sunrise Detect)",
                "⏰ Set Stop Clock Time (Current: " + lastStopAtTime + ")...",
                "⏱ Stop after 30 minutes",
                "⏱ Stop after 1 hour",
                "⏱ Stop after 2 hours",
                "⏱ Stop after 4 hours",
                "🎞 Stop after Frame Count",
                "∞ Manual Stop (No Timer)"
        };
        new AlertDialog.Builder(this)
                .setTitle("Auto-Stop Sleep Timer")
                .setItems(options, (dlg, which) -> {
                    if (service == null) return;
                    if (which == 0) {
                        service.setAstroAutoStop("dawn", lastStopAtTime, -1, true);
                    } else if (which == 1) {
                        int hh = 5;
                        int mm = 15;
                        try {
                            String[] parts = lastStopAtTime.split(":");
                            hh = Integer.parseInt(parts[0]);
                            mm = Integer.parseInt(parts[1]);
                        } catch (Exception ignored) {
                        }
                        new TimePickerDialog(this, (picker, hourOfDay, minute) -> {
                            String t = String.format(Locale.US, "%02d:%02d", hourOfDay, minute);
                            service.setAstroAutoStop("clock", t, -1, lastAutoDawn);
                        }, hh, mm, false).show();
                    } else if (which == 2) {
                        service.setAstroAutoStop("timer", lastStopAtTime, 30, lastAutoDawn);
                    } else if (which == 3) {
                        service.setAstroAutoStop("timer", lastStopAtTime, 60, lastAutoDawn);
                    } else if (which == 4) {
                        service.setAstroAutoStop("timer", lastStopAtTime, 120, lastAutoDawn);
                    } else if (which == 5) {
                        service.setAstroAutoStop("timer", lastStopAtTime, 240, lastAutoDawn);
                    } else if (which == 6) {
                        service.setAstroAutoStop("frames", lastStopAtTime, -1, lastAutoDawn);
                    } else {
                        service.setAstroAutoStop("manual", lastStopAtTime, -1, lastAutoDawn);
                    }
                })
                .show();
    }

    private void configurePreviewTransform(int viewW, int viewH) {
        if (textureView == null || viewW == 0 || viewH == 0) return;
        float bufW = lastStreamH;
        float bufH = lastStreamW;

        float scale = Math.max((float) viewW / bufW, (float) viewH / bufH);
        float scaledW = bufW * scale;
        float scaledH = bufH * scale;

        Matrix m = new Matrix();
        m.setScale(scaledW / viewW, scaledH / viewH, viewW / 2f, viewH / 2f);
        textureView.setTransform(m);
    }

    @Override
    public void onStateChanged(CameraStreamerService.StreamState st) {
        updatingUiFromState = true;
        try {
            lastStreamW = st.width;
            lastStreamH = st.height;
            if (textureView != null && textureView.isAvailable()) {
                configurePreviewTransform(textureView.getWidth(), textureView.getHeight());
            }

            boolean is4kMode = "4k_studio".equals(st.mode);
            boolean isAstroMode = "astro".equals(st.mode);
            boolean isWebcamMode = !is4kMode && !isAstroMode;

            tabWebcam.setBackground(makePill(isWebcamMode ? "#059669" : "#00000000", 18));
            tab4k.setBackground(makePill(is4kMode ? "#7C3AED" : "#00000000", 18));
            tabAstro.setBackground(makePill(isAstroMode ? "#0284C7" : "#00000000", 18));

            studioCard.setVisibility(is4kMode ? View.VISIBLE : View.GONE);
            astroCard.setVisibility(isAstroMode ? View.VISIBLE : View.GONE);
            btnRes.setVisibility(isWebcamMode ? View.VISIBLE : View.GONE);

            boolean skyActiveNow = st.astroActive && !st.astroCapturingDarks;
            if (skyActiveNow && !prevAstroSkyActive) {
                uiHandler.removeCallbacks(autoDimRunnable);
                uiHandler.postDelayed(autoDimRunnable, 5000);
            } else if (!skyActiveNow && prevAstroSkyActive) {
                uiHandler.removeCallbacks(autoDimRunnable);
                setDimMode(false);
            }
            prevAstroSkyActive = skyActiveNow;

            if (isAstroMode) {
                lastClockMode = st.astroAutoStopMode != null ? st.astroAutoStopMode : "clock";
                lastStopAtTime = st.astroStopAtTime != null ? st.astroStopAtTime : "05:15";
                lastDurMin = st.astroDurationMin;
                lastAutoDawn = st.astroAutoStopDawn;
                lastAstroAutoMode = st.astroAutoMode;
                lastAstroActive = st.astroActive;
                lastWizardStep = st.astroWizardStep != null ? st.astroWizardStep : "idle";

                btnAstroAutoMode.setText(st.astroAutoMode ? "✨ Auto" : "⚙ Manual");
                btnAstroAutoMode.setBackground(makePill(st.astroAutoMode ? "#0284C7" : "#475569", 12));
                btnAstroAutoMode.setEnabled(!st.astroActive && "idle".equals(lastWizardStep));
                btnAstroDarks.setVisibility(st.astroAutoMode ? View.GONE : View.VISIBLE);

                String clockLabel;
                if ("dawn".equals(lastClockMode)) {
                    clockLabel = "🌅 Dawn";
                } else if ("clock".equals(lastClockMode)) {
                    clockLabel = "⏰ " + lastStopAtTime;
                } else if ("timer".equals(lastClockMode)) {
                    clockLabel = (lastDurMin >= 60 && lastDurMin % 60 == 0)
                            ? ("⏱ " + (lastDurMin / 60) + "h")
                            : ("⏱ " + lastDurMin + "m");
                } else if ("frames".equals(lastClockMode)) {
                    clockLabel = "🎞 " + st.astroTargetFrames + "f";
                } else {
                    clockLabel = "∞ Manual";
                }
                btnAstroClock.setText(clockLabel);

                String tierTag = (st.astroTier == 1)
                        ? String.format(Locale.US, "TIER 1: RAW BAYER %dx%d (%s) • NPF %.1fs",
                                st.rawWidth, st.rawHeight, st.cfa, st.npfRecSec)
                        : String.format(Locale.US, "TIER 2: MANUAL YUV %dx%d • NPF %.1fs",
                                st.rawWidth, st.rawHeight, st.npfRecSec);
                astroTierText.setText(tierTag);

                if (st.astroActive) {
                    long mm = st.astroElapsedSec / 60;
                    long ss = st.astroElapsedSec % 60;
                    String tgtStr = st.astroTargetFrames > 0
                            ? (st.astroCaptured + "/" + st.astroTargetFrames)
                            : String.valueOf(st.astroCaptured);
                    statusBadge.setText(String.format(Locale.US,
                            "%s %s (%02d:%02d) • %.1f°C",
                            st.astroCapturingDarks ? "DARKS" : "ASTRO",
                            tgtStr, mm, ss, st.astroTempC));
                    statusBadge.setBackground(makePill(st.astroThermalCool ? "#D97706" : "#0284C7", 20));
                    String leftInfo = "";
                    if (st.astroRemainingSec >= 0) {
                        long lh = st.astroRemainingSec / 3600L;
                        long lm = (st.astroRemainingSec % 3600L) / 60L;
                        long ls = st.astroRemainingSec % 60L;
                        leftInfo = String.format(Locale.US, " • Left %02d:%02d:%02d", lh, lm, ls);
                    }
                    astroInfoText.setText(String.format(Locale.US,
                            "%s%s • Sent: %d • Phone: 0 MB",
                            st.astroCapturingDarks ? ("Keep Lens Covered! " + st.astroStatusMsg) : st.astroStatusMsg,
                            leftInfo, st.astroSent));
                    btnAstroStart.setText(st.astroCapturingDarks
                            ? "■  CANCEL DARK CALIBRATION"
                            : "■  STOP & PROCESS ON LAPTOP");
                    btnAstroStart.setBackground(makePill("#B91C1C", 24));
                    btnAstroDarks.setEnabled(false);
                    btnAstroClock.setEnabled(false);
                    btnFocusAssist.setEnabled(false);
                } else {
                    statusBadge.setText(String.format(Locale.US,
                            "%s • %s %.1fs ISO %d",
                            st.astroAutoMode ? "AUTO ASTRO" : "ASTRO MANUAL",
                            st.astroSubMode.toUpperCase(Locale.US), st.astroExpMs / 1000.0, st.astroIso));
                    statusBadge.setBackground(makePill("#0284C7", 20));
                    astroInfoText.setText(String.format(Locale.US,
                            "%sStop: %s%s • Focus=%.2f %s",
                            st.astroAutoMode ? "Guided Auto • " : "",
                            "dawn".equals(lastClockMode) ? "Till Dawn (Auto)" : clockLabel,
                            (!"dawn".equals(lastClockMode) && st.astroAutoStopDawn) ? " + Dawn Guard" : "",
                            st.astroFocusDist,
                            st.astroFocusDist <= 0.01f ? "(Infinity ∞)" : "(Manual)"));
                    btnAstroStart.setText(st.astroAutoMode
                            ? "★  START AUTO ASTRO (GUIDED)"
                            : "★  START ASTRO SESSION (MANUAL)");
                    btnAstroStart.setBackground(makePill("#0284C7", 24));
                    btnAstroDarks.setEnabled(true);
                    btnAstroClock.setEnabled(true);
                    btnFocusAssist.setEnabled(true);
                }
                btnFocusAssist.setBackground(makePill(st.focusAssist ? "#0284C7" : "#1E293B", 12));

                if ("cleanup_choice".equals(lastWizardStep)) {
                    wizardOverlay.setVisibility(View.VISIBLE);
                    wizardStepBadge.setText("STEP 1 OF 4 • STORAGE CLEANUP");
                    wizardStepBadge.setTextColor(Color.parseColor("#F59E0B"));
                    wizardTitleText.setText("Auto-Clean Raw Files After Render?");
                    wizardBodyText.setText("Choose before taking dark frames:\n\n• Auto-Clean: Deletes raw sub-frames automatically once Photo, 4K Video, Star-Trails & Social exports finish.\n• Keep Raw: Keeps raw frames on laptop for re-processing; clean anytime in one tap from the laptop app.");
                    wizardPrimaryBtn.setText("🧹  Auto-Clean After Render");
                    wizardPrimaryBtn.setBackground(makePill("#059669", 24));
                    wizardSecondaryBtn.setText("💾 Keep Raw");
                } else if ("cover_lens".equals(lastWizardStep)) {
                    wizardOverlay.setVisibility(View.VISIBLE);
                    wizardStepBadge.setText("STEP 2 OF 4 • DARK CALIBRATION");
                    wizardStepBadge.setTextColor(Color.parseColor("#38BDF8"));
                    wizardTitleText.setText("Cover the Rear Camera Lens");
                    wizardBodyText.setText(String.format(Locale.US,
                            "Place a cap, black cloth, or lay phone face-down on a dark surface so ZERO light enters the lens.\n\nStorage: %s\nAuto Config Ready: %.1fs • ISO %d • Infinity ∞ • %s",
                            st.astroKeepRaw ? "Keep Raw (Manual Cleanup)" : "Auto-Clean After Render",
                            st.astroExpMs / 1000.0, st.astroIso,
                            "dawn".equals(lastClockMode) ? "Till Dawn" : clockLabel));
                    wizardPrimaryBtn.setText("✓  Lens Covered — Capture Darks");
                    wizardPrimaryBtn.setBackground(makePill("#0284C7", 24));
                    wizardSecondaryBtn.setText("Skip Darks");
                } else if ("uncover_lens".equals(lastWizardStep)) {
                    wizardOverlay.setVisibility(View.VISIBLE);
                    wizardStepBadge.setText("STEP 4 OF 4 • READY FOR NIGHT SKY");
                    wizardStepBadge.setTextColor(Color.parseColor("#34D399"));
                    wizardTitleText.setText("Uncover Lens & Aim at the Sky!");
                    wizardBodyText.setText(String.format(Locale.US,
                            "Dark frames finished! Remove the lens cover carefully, frame the night sky on your tripod, then tap below.\n\nAuto-starting Sky Capture in %d s...",
                            st.astroWizardCountdown));
                    wizardPrimaryBtn.setText(String.format(Locale.US,
                            "★  Uncovered — Start Now (%ds)", st.astroWizardCountdown));
                    wizardPrimaryBtn.setBackground(makePill("#059669", 24));
                    wizardSecondaryBtn.setText("+15s More Time");
                } else {
                    wizardOverlay.setVisibility(View.GONE);
                }
            } else if (is4kMode) {
                wizardOverlay.setVisibility(View.GONE);
                String oisTag = st.hasOis ? " • OIS ON" : "";
                if (st.studioRecording) {
                    long mm = st.recSec / 60;
                    long ss = st.recSec % 60;
                    statusBadge.setText(String.format(Locale.US,
                            "REC 4K (%02d:%02d) • %dx%d%s", mm, ss, st.studioWidth, st.studioHeight, oisTag));
                    statusBadge.setBackground(makePill("#DC2626", 20));
                    studioInfoText.setText(String.format(Locale.US,
                            "Captured: %d  •  Sent & Cleaned: %d  •  Phone Queue: %d",
                            st.captured4k, st.sent4k, st.pending4k));
                    btnRecord4k.setText("■  STOP & MASTER 4K ON LAPTOP");
                    btnRecord4k.setBackground(makePill("#B91C1C", 24));
                    btnRecord4k.setEnabled(true);
                } else if (st.studioDraining) {
                    statusBadge.setText("FINISHING USB TRANSFER...");
                    statusBadge.setBackground(makePill("#D97706", 20));
                    studioInfoText.setText(String.format(Locale.US,
                            "Sending remaining %d frames to laptop & cleaning phone...", st.pending4k));
                    btnRecord4k.setText("Transferring & Cleaning...");
                    btnRecord4k.setBackground(makePill("#475569", 24));
                    btnRecord4k.setEnabled(false);
                } else {
                    statusBadge.setText(String.format(Locale.US,
                            "4K STUDIO READY • %dx%d%s", st.studioWidth, st.studioHeight, oisTag));
                    statusBadge.setBackground(makePill("#7C3AED", 20));
                    studioInfoText.setText(
                            "Laptop synced to 4K Mode • Streams raw 4K frames & auto-cleans phone");
                    btnRecord4k.setText("●  RECORD 4K STUDIO VIDEO");
                    btnRecord4k.setBackground(makePill("#DC2626", 24));
                    btnRecord4k.setEnabled(true);
                }
            } else {
                wizardOverlay.setVisibility(View.GONE);
                if (st.connectedClients > 0) {
                    statusBadge.setText(String.format(Locale.US,
                            "LIVE WEBCAM • %dx%d %dfps", st.width, st.height, st.fps));
                    statusBadge.setBackground(makePill("#059669", 20));
                } else {
                    statusBadge.setText(String.format(Locale.US,
                            "WAITING FOR PC • %dx%d", st.width, st.height));
                    statusBadge.setBackground(makePill("#D97706", 20));
                }
            }

            String camName = "back".equals(st.facing) ? "Rear Lens" : "Front Lens";
            String outInfo = isAstroMode
                    ? "Saves to videos/astro/ on PC"
                    : (is4kMode
                    ? "Saves to videos/ folder on PC"
                    : ((st.wifiIp != null && !st.wifiIp.isEmpty())
                    ? ("Wi-Fi " + st.wifiIp + ":" + CameraStreamerService.VIDEO_PORT)
                    : ("USB Port " + CameraStreamerService.VIDEO_PORT)));
            subStatusText.setText(camName + " • " + outInfo);

            boolean lockControls = st.studioRecording || st.astroActive;
            btnFlip.setEnabled(!lockControls);
            btnRotate.setEnabled(!lockControls);
            btnMirror.setEnabled(!lockControls);
            btnFlip.setAlpha(lockControls ? 0.45f : 1.0f);
            btnRotate.setAlpha(lockControls ? 0.45f : 1.0f);
            btnMirror.setAlpha(lockControls ? 0.45f : 1.0f);

            btnRes.setText(st.width >= 1920 ? "1080p" : "720p");
            btnFlip.setText("back".equals(st.facing) ? "Rear" : "Front");
            btnRotate.setText("Rot " + st.userRotation + "°");
            btnMirror.setBackground(makePill(st.mirror ? "#2563EB" : "#1E293B", 12));

            btnTorch.setEnabled(st.hasFlash);
            btnTorch.setAlpha(st.hasFlash ? 1.0f : 0.4f);
            btnTorch.setBackground(makePill(st.torch ? "#CA8A04" : "#1E293B", 12));

            int maxSteps = Math.max(10, Math.round((st.maxZoom - 1.0f) * 10f));
            zoomSlider.setMax(maxSteps);
            int curStep = Math.round((st.zoom - 1.0f) * 10f);
            zoomSlider.setProgress(Math.max(0, Math.min(maxSteps, curStep)));
            zoomLabel.setText(String.format(Locale.US, "%.1fx", st.zoom));
        } finally {
            updatingUiFromState = false;
        }
    }

    private Button makeTabButton(String text, boolean active) {
        Button b = new Button(this);
        b.setAllCaps(false);
        b.setText(text);
        b.setTextColor(Color.WHITE);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        b.setPadding(dp(8), 0, dp(8), 0);
        b.setBackground(makePill(active ? "#059669" : "#00000000", 18));
        return b;
    }

    private void addWeighted(LinearLayout row, View child) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, dp(42), 1f);
        lp.leftMargin = dp(3);
        lp.rightMargin = dp(3);
        row.addView(child, lp);
    }

    private Button makeSmallButton(String text, String hexBg) {
        Button b = new Button(this);
        b.setAllCaps(false);
        b.setText(text);
        b.setTextColor(Color.WHITE);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        b.setPadding(dp(10), 0, dp(10), 0);
        b.setBackground(makePill(hexBg, 16));
        return b;
    }

    private Button makeActionButton(String text, String hexBg) {
        Button b = new Button(this);
        b.setAllCaps(false);
        b.setText(text);
        b.setTextColor(Color.WHITE);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        b.setPadding(dp(4), 0, dp(4), 0);
        b.setBackground(makePill(hexBg, 12));
        return b;
    }

    private GradientDrawable makePill(String hexColor, int radiusDp) {
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(Color.parseColor(hexColor));
        gd.setCornerRadius(dp(radiusDp));
        return gd;
    }

    private GradientDrawable makeScrim(boolean topDown) {
        int[] colors = topDown
                ? new int[]{Color.parseColor("#E6090D16"), Color.parseColor("#00090D16")}
                : new int[]{Color.parseColor("#00090D16"), Color.parseColor("#EE090D16")};
        GradientDrawable gd = new GradientDrawable(
                topDown ? GradientDrawable.Orientation.TOP_BOTTOM : GradientDrawable.Orientation.BOTTOM_TOP,
                colors
        );
        return gd;
    }

    private int dp(int val) {
        return Math.round(val * getResources().getDisplayMetrics().density);
    }
}
