package org.logosdelivery.pausetest;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;

public class EdgeService extends Service {
    private static final String CHANNEL_ID = "logos_edge_channel";

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        NotificationChannel ch = new NotificationChannel(
            CHANNEL_ID, "Logos Edge", NotificationManager.IMPORTANCE_LOW);
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null) {
            nm.createNotificationChannel(ch);
        }
        Notification notif = new Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("LogosDelivery Edge")
            .setContentText("Background edge test service running")
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .build();
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(1, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        } else {
            startForeground(1, notif);
        }
        NativeBridge.logLifecycle("lifecycle", "fg_service_started");
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        NativeBridge.logLifecycle("lifecycle", "fg_service_destroyed");
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
