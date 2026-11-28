package com.pocketcam.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

public class UsbPromptReceiver extends BroadcastReceiver {
    public static final String ACTION_USB_CONNECTED = "com.pocketcam.app.USB_CONNECTED";
    public static final String ACTION_DISMISS_PROMPT = "com.pocketcam.app.DISMISS_PROMPT";
    public static final String PROMPT_CHANNEL_ID = "pocketcam_usb_prompt_channel";
    public static final int PROMPT_NOTIF_ID = 2002;

    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || intent.getAction() == null) return;
        String action = intent.getAction();

        NotificationManager nm = (NotificationManager) context.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return;

        if (ACTION_DISMISS_PROMPT.equals(action)) {
            nm.cancel(PROMPT_NOTIF_ID);
            return;
        }

        if (ACTION_USB_CONNECTED.equals(action)) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                NotificationChannel ch = new NotificationChannel(
                        PROMPT_CHANNEL_ID,
                        "USB Webcam Prompt",
                        NotificationManager.IMPORTANCE_HIGH
                );
                ch.setDescription("Asks whether to start PocketCam when connected to PC via USB");
                nm.createNotificationChannel(ch);
            }

            Intent openIntent = new Intent(context, MainActivity.class);
            openIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            PendingIntent openPi = PendingIntent.getActivity(
                    context,
                    201,
                    openIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
            );

            Intent dismissIntent = new Intent(context, UsbPromptReceiver.class);
            dismissIntent.setAction(ACTION_DISMISS_PROMPT);
            PendingIntent dismissPi = PendingIntent.getBroadcast(
                    context,
                    202,
                    dismissIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
            );

            Notification.Action startAction = new Notification.Action.Builder(
                    android.R.drawable.ic_menu_camera,
                    "Start Webcam",
                    openPi
            ).build();

            Notification.Action dismissAction = new Notification.Action.Builder(
                    android.R.drawable.ic_menu_close_clear_cancel,
                    "Not Now",
                    dismissPi
            ).build();

            Notification notif = new Notification.Builder(context, PROMPT_CHANNEL_ID)
                    .setSmallIcon(android.R.drawable.ic_menu_camera)
                    .setContentTitle("PC Connected — Use as Webcam?")
                    .setContentText("Tap 'Start Webcam' to stream, or 'Not Now' for normal USB / file transfer.")
                    .setContentIntent(openPi)
                    .setAutoCancel(true)
                    .addAction(startAction)
                    .addAction(dismissAction)
                    .build();

            nm.notify(PROMPT_NOTIF_ID, notif);
        }
    }
}
