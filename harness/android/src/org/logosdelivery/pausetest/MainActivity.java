package org.logosdelivery.pausetest;

import android.app.Activity;
import android.content.Context;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.os.Bundle;
import android.util.Log;
import android.widget.TextView;

public class MainActivity extends Activity {
    private static final String TAG = "LOGOS_PAUSE_TEST";
    private ConnectivityManager cm;
    private ConnectivityManager.NetworkCallback netCallback;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        String logPath = getFilesDir().getAbsolutePath() + "/events.jsonl";
        NativeBridge.initLog(logPath);
        NativeBridge.logLifecycle("lifecycle", "activity_onCreate");
        Log.i(TAG, "MainActivity onCreate logPath=" + logPath);

        TextView tv = new TextView(this);
        tv.setText("LogosDelivery Pause/Resume Test Harness\nLog: " + logPath);
        setContentView(tv);

        cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
        if (cm != null) {
            netCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    NativeBridge.logLifecycle("network", "onAvailable:" + network.toString());
                }

                @Override
                public void onLost(Network network) {
                    NativeBridge.logLifecycle("network", "onLost:" + network.toString());
                }

                @Override
                public void onCapabilitiesChanged(Network network, NetworkCapabilities caps) {
                    boolean wifi = caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI);
                    boolean cell = caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR);
                    boolean net = caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET);
                    NativeBridge.logLifecycle("network",
                        "onCapabilitiesChanged:wifi=" + wifi + ",cell=" + cell + ",internet=" + net);
                }
            };
            cm.registerNetworkCallback(new NetworkRequest.Builder().build(), netCallback);
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        NativeBridge.logLifecycle("lifecycle", "activity_onResume");
    }

    @Override
    protected void onPause() {
        super.onPause();
        NativeBridge.logLifecycle("lifecycle", "activity_onPause");
    }

    @Override
    protected void onStop() {
        super.onStop();
        NativeBridge.logLifecycle("lifecycle", "activity_onStop");
    }

    @Override
    protected void onDestroy() {
        if (cm != null && netCallback != null) {
            try {
                cm.unregisterNetworkCallback(netCallback);
            } catch (Exception ignored) {
            }
        }
        NativeBridge.logLifecycle("lifecycle", "activity_onDestroy");
        super.onDestroy();
    }
}
