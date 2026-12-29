package org.logosdelivery.pausetest;

public final class NativeBridge {
    static {
        System.loadLibrary("logosdelivery");
        System.loadLibrary("pausetest_jni");
    }

    public static native void initLog(String logPath);
    public static native void logLifecycle(String kind, String detail);
    public static native String createNode(String configJson);
    public static native String startNode();
    public static native String subscribe(String contentTopic);
    public static native String pauseNode(long disconnectAfterMs, boolean keepReceiving);
    public static native String heartbeatNode();
    public static native String resumeNode();
    public static native String sendMessage(String messageJson);
    public static native String stopNode();
    public static native void destroyNode();
}
