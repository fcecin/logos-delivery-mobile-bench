package org.logosdelivery.pausetest;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.util.Base64;
import android.util.Log;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class ControlReceiver extends BroadcastReceiver {
    private static final String TAG = "LOGOS_PAUSE_TEST";
    private static final ExecutorService EXEC = Executors.newSingleThreadExecutor();

    @Override
    public void onReceive(final Context context, final Intent intent) {
        final String op = intent.getStringExtra("op");
        if (op == null) {
            return;
        }
        String rawArg = intent.getStringExtra("arg");
        final String argB64 = intent.getStringExtra("arg_b64");
        if (argB64 != null) {
            rawArg = new String(Base64.decode(argB64, Base64.DEFAULT), StandardCharsets.UTF_8);
        }
        final String arg = rawArg;
        final long ms = intent.getLongExtra("ms", 0L);
        final boolean keepReceiving = intent.getIntExtra("keep", 0) != 0;
        final String logPath = context.getFilesDir().getAbsolutePath() + "/events.jsonl";
        NativeBridge.initLog(logPath);

        if ("start_fg".equals(op)) {
            context.startForegroundService(new Intent(context, EdgeService.class));
            return;
        }
        if ("stop_fg".equals(op)) {
            context.stopService(new Intent(context, EdgeService.class));
            return;
        }

        final PendingResult pr = goAsync();
        EXEC.execute(() -> {
            try {
                String res = "ok";
                switch (op) {
                    case "create":
                        res = NativeBridge.createNode(arg != null ? arg : "{}");
                        break;
                    case "start":
                        res = NativeBridge.startNode();
                        break;
                    case "subscribe":
                        res = NativeBridge.subscribe(arg != null ? arg : "/pauseresume/1/test/proto");
                        break;
                    case "pause":
                        res = NativeBridge.pauseNode(ms, keepReceiving);
                        break;
                    case "heartbeat":
                        res = NativeBridge.heartbeatNode();
                        break;
                    case "resume":
                        res = NativeBridge.resumeNode();
                        break;
                    case "send":
                        res = NativeBridge.sendMessage(arg != null ? arg : "{}");
                        break;
                    case "stop":
                        res = NativeBridge.stopNode();
                        break;
                    case "destroy":
                        NativeBridge.destroyNode();
                        res = "destroyed";
                        break;
                    case "clock":
                        NativeBridge.logLifecycle("clock", arg != null ? arg : "mark");
                        res = "logged";
                        break;
                    default:
                        res = "unknown_op:" + op;
                        break;
                }
                Log.i(TAG, "CMD op=" + op + " res=" + res);
            } catch (Throwable t) {
                Log.e(TAG, "CMD op=" + op + " threw", t);
                NativeBridge.logLifecycle("error", "cmd_" + op + ":" + t.toString());
            } finally {
                pr.finish();
            }
        });
    }
}
