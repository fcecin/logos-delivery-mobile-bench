#include "liblogosdelivery.h"
#include <android/log.h>
#include <jni.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define TAG "LOGOS_PAUSE_TEST"

static pthread_mutex_t g_log_mtx = PTHREAD_MUTEX_INITIALIZER;
static FILE *g_log_fp = NULL;
static char g_log_path[512] = {0};

static pthread_mutex_t g_ctx_mtx = PTHREAD_MUTEX_INITIALIZER;
static LogosDeliveryCtx *g_ctx = NULL;

static int64_t now_ms(clockid_t clk) {
    struct timespec ts;
    if (clock_gettime(clk, &ts) != 0) {
        return -1;
    }
    return (int64_t)ts.tv_sec * 1000LL + (int64_t)ts.tv_nsec / 1000000LL;
}

static void write_escaped(FILE *fp, const char *s, size_t len) {
    fputc('"', fp);
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        switch (c) {
            case '"':  fputs("\\\"", fp); break;
            case '\\': fputs("\\\\", fp); break;
            case '\n': fputs("\\n", fp);  break;
            case '\r': fputs("\\r", fp);  break;
            case '\t': fputs("\\t", fp);  break;
            default:
                if (c < 0x20) {
                    fprintf(fp, "\\u%04x", c);
                } else {
                    fputc(c, fp);
                }
        }
    }
    fputc('"', fp);
}

static void log_record(const char *kind, const char *name, int ret,
                       const char *payload, size_t payload_len) {
    int64_t wall = now_ms(CLOCK_REALTIME);
    int64_t mono = now_ms(CLOCK_MONOTONIC);
    int64_t boot = now_ms(CLOCK_BOOTTIME);

    __android_log_print(ANDROID_LOG_INFO, TAG,
                        "kind=%s name=%s ret=%d wall=%lld mono=%lld boot=%lld drift=%lld payload=%.*s",
                        kind, name, ret,
                        (long long)wall, (long long)mono, (long long)boot,
                        (long long)(boot - mono),
                        (int)(payload_len > 400 ? 400 : payload_len),
                        payload ? payload : "");

    pthread_mutex_lock(&g_log_mtx);
    if (g_log_fp != NULL) {
        fprintf(g_log_fp,
                "{\"wall_ms\":%lld,\"mono_ms\":%lld,\"boot_ms\":%lld,\"drift_ms\":%lld,\"kind\":",
                (long long)wall, (long long)mono, (long long)boot, (long long)(boot - mono));
        write_escaped(g_log_fp, kind, strlen(kind));
        fputs(",\"name\":", g_log_fp);
        write_escaped(g_log_fp, name, strlen(name));
        fprintf(g_log_fp, ",\"ret\":%d,\"payload\":", ret);
        if (payload != NULL) {
            write_escaped(g_log_fp, payload, payload_len);
        } else {
            fputs("\"\"", g_log_fp);
        }
        fputs("}\n", g_log_fp);
        fflush(g_log_fp);
    }
    pthread_mutex_unlock(&g_log_mtx);
}

typedef struct {
    pthread_mutex_t mtx;
    pthread_cond_t cond;
    bool done;
    int ret;
    char *text;
    LogosDeliveryCtx *created_ctx;
    const char *op_name;
} WaitBox;

static void waitbox_init(WaitBox *wb, const char *op_name) {
    pthread_mutex_init(&wb->mtx, NULL);
    pthread_cond_init(&wb->cond, NULL);
    wb->done = false;
    wb->ret = -1;
    wb->text = NULL;
    wb->created_ctx = NULL;
    wb->op_name = op_name;
}

static void waitbox_finish(WaitBox *wb, int ret, const char *text, LogosDeliveryCtx *ctx) {
    const char *t = text ? text : "";
    log_record("reply", wb->op_name, ret, t, strlen(t));
    pthread_mutex_lock(&wb->mtx);
    wb->ret = ret;
    wb->text = strdup(t);
    wb->created_ctx = ctx;
    wb->done = true;
    pthread_cond_signal(&wb->cond);
    pthread_mutex_unlock(&wb->mtx);
}

static void waitbox_wait(WaitBox *wb) {
    pthread_mutex_lock(&wb->mtx);
    while (!wb->done) {
        pthread_cond_wait(&wb->cond, &wb->mtx);
    }
    pthread_mutex_unlock(&wb->mtx);
}

static void waitbox_destroy(WaitBox *wb) {
    free(wb->text);
    pthread_mutex_destroy(&wb->mtx);
    pthread_cond_destroy(&wb->cond);
}

static void on_created_cb(int ret, LogosDeliveryCtx *ctx, const char *errMsg, void *userData) {
    WaitBox *wb = (WaitBox *)userData;
    waitbox_finish(wb, ret, ret == RET_OK ? "created" : (errMsg ? errMsg : "create_err"), ctx);
}

static void on_reply_cb(int ret, const char *const *reply, const char *errMsg, void *userData) {
    WaitBox *wb = (WaitBox *)userData;
    const char *txt = (ret == RET_OK)
        ? ((reply != NULL && *reply != NULL) ? *reply : "ok")
        : (errMsg != NULL ? errMsg : "err");
    waitbox_finish(wb, ret, txt, NULL);
}

static void on_event_cb(int ret, const char *msg, size_t len, void *userData) {
    const char *evName = (const char *)userData;
    log_record("event", evName ? evName : "unknown", ret, msg ? msg : "", len);
}

static void register_all_listeners(LogosDeliveryCtx *ctx) {
    static const char *EVENTS[] = {
        "onMessageReceived",
        "onMessageSent",
        "onMessagePropagated",
        "onMessageError",
        "onConnectionStatusChange",
        "onConnectionChange",
        "onTopicHealthChange",
        "onNodeError",
        NULL
    };
    for (int i = 0; EVENTS[i] != NULL; i++) {
        uint64_t id = logosdelivery_add_event_listener(
            ctx->ptr, EVENTS[i], on_event_cb, (void *)EVENTS[i]);
        char buf[64];
        snprintf(buf, sizeof(buf), "listener_id=%llu", (unsigned long long)id);
        log_record("listener", EVENTS[i], id != 0 ? 0 : 1, buf, strlen(buf));
    }
}

JNIEXPORT void JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_initLog(JNIEnv *env, jclass cls, jstring jpath) {
    (void)cls;
    const char *path = (*env)->GetStringUTFChars(env, jpath, NULL);
    if (!path) return;

    pthread_mutex_lock(&g_log_mtx);
    if (g_log_fp == NULL || strcmp(g_log_path, path) != 0) {
        if (g_log_fp != NULL) {
            fclose(g_log_fp);
            g_log_fp = NULL;
        }
        snprintf(g_log_path, sizeof(g_log_path), "%s", path);
        g_log_fp = fopen(g_log_path, "a");
    }
    pthread_mutex_unlock(&g_log_mtx);

    (*env)->ReleaseStringUTFChars(env, jpath, path);
}

JNIEXPORT void JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_logLifecycle(JNIEnv *env, jclass cls,
                                                           jstring jkind, jstring jdetail) {
    (void)cls;
    const char *kind = (*env)->GetStringUTFChars(env, jkind, NULL);
    const char *detail = (*env)->GetStringUTFChars(env, jdetail, NULL);
    log_record(kind ? kind : "lifecycle", detail ? detail : "", 0, detail ? detail : "",
               detail ? strlen(detail) : 0);
    if (kind) (*env)->ReleaseStringUTFChars(env, jkind, kind);
    if (detail) (*env)->ReleaseStringUTFChars(env, jdetail, detail);
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_createNode(JNIEnv *env, jclass cls, jstring jcfg) {
    (void)cls;
    const char *cfg = (*env)->GetStringUTFChars(env, jcfg, NULL);
    log_record("call", "create", 0, cfg ? cfg : "", cfg ? strlen(cfg) : 0);

    WaitBox wb;
    waitbox_init(&wb, "create");
    int rc = logosdelivery_ctx_create(cfg, on_created_cb, &wb);
    (*env)->ReleaseStringUTFChars(env, jcfg, cfg);
    if (rc == RET_OK) {
        waitbox_wait(&wb);
    } else {
        waitbox_finish(&wb, rc, "immediate_err", NULL);
    }

    if (wb.ret == RET_OK && wb.created_ctx != NULL) {
        pthread_mutex_lock(&g_ctx_mtx);
        g_ctx = wb.created_ctx;
        pthread_mutex_unlock(&g_ctx_mtx);
        register_all_listeners(wb.created_ctx);
    }

    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_startNode(JNIEnv *env, jclass cls) {
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (!ctx) return (*env)->NewStringUTF(env, "err:no_ctx");

    log_record("call", "start", 0, "", 0);
    WaitBox wb;
    waitbox_init(&wb, "start");
    int rc = logosdelivery_ctx_start_node(ctx, on_reply_cb, &wb);
    if (rc == RET_OK) waitbox_wait(&wb);
    else waitbox_finish(&wb, rc, "immediate_err", NULL);

    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_subscribe(JNIEnv *env, jclass cls, jstring jtopic) {
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (!ctx) return (*env)->NewStringUTF(env, "err:no_ctx");

    const char *topic = (*env)->GetStringUTFChars(env, jtopic, NULL);
    log_record("call", "subscribe", 0, topic ? topic : "", topic ? strlen(topic) : 0);
    WaitBox wb;
    waitbox_init(&wb, "subscribe");
    int rc = logosdelivery_ctx_subscribe(ctx, topic, on_reply_cb, &wb);
    (*env)->ReleaseStringUTFChars(env, jtopic, topic);
    if (rc == RET_OK) waitbox_wait(&wb);
    else waitbox_finish(&wb, rc, "immediate_err", NULL);

    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_pauseNode(JNIEnv *env, jclass cls, jlong ms, jboolean keepReceiving) {
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (!ctx) return (*env)->NewStringUTF(env, "err:no_ctx");

    char argbuf[96];
    snprintf(argbuf, sizeof(argbuf), "disconnectAfterMs=%lld,keepReceiving=%d",
             (long long)ms, keepReceiving ? 1 : 0);
    log_record("call", "pause", 0, argbuf, strlen(argbuf));

#ifdef HAS_PAUSE_RESUME
    WaitBox wb;
    waitbox_init(&wb, "pause");
#ifdef HAS_KEEP_RECEIVING
    int rc = logosdelivery_ctx_pause(ctx, (uint32_t)ms, keepReceiving ? true : false, on_reply_cb, &wb);
#else
    (void)keepReceiving;
    int rc = logosdelivery_ctx_pause(ctx, (uint32_t)ms, on_reply_cb, &wb);
#endif
    if (rc == RET_OK) waitbox_wait(&wb);
    else waitbox_finish(&wb, rc, "immediate_err", NULL);
    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
#else
    log_record("reply", "pause", 1, "not_compiled_with_pause_resume", 30);
    return (*env)->NewStringUTF(env, "err:not_compiled_with_pause_resume");
#endif
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_heartbeatNode(JNIEnv *env, jclass cls) {
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (!ctx) return (*env)->NewStringUTF(env, "err:no_ctx");

    log_record("call", "heartbeat", 0, "", 0);
#ifdef HAS_HEARTBEAT
    WaitBox wb;
    waitbox_init(&wb, "heartbeat");
    int rc = logosdelivery_ctx_heartbeat(ctx, on_reply_cb, &wb);
    if (rc == RET_OK) waitbox_wait(&wb);
    else waitbox_finish(&wb, rc, "immediate_err", NULL);
    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
#else
    log_record("reply", "heartbeat", 1, "not_compiled_with_heartbeat", 27);
    return (*env)->NewStringUTF(env, "err:not_compiled_with_heartbeat");
#endif
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_resumeNode(JNIEnv *env, jclass cls) {
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (!ctx) return (*env)->NewStringUTF(env, "err:no_ctx");

    log_record("call", "resume", 0, "", 0);
#ifdef HAS_PAUSE_RESUME
    WaitBox wb;
    waitbox_init(&wb, "resume");
    int rc = logosdelivery_ctx_resume(ctx, on_reply_cb, &wb);
    if (rc == RET_OK) waitbox_wait(&wb);
    else waitbox_finish(&wb, rc, "immediate_err", NULL);
    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
#else
    log_record("reply", "resume", 1, "not_compiled_with_pause_resume", 30);
    return (*env)->NewStringUTF(env, "err:not_compiled_with_pause_resume");
#endif
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_sendMessage(JNIEnv *env, jclass cls, jstring jmsg) {
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (!ctx) return (*env)->NewStringUTF(env, "err:no_ctx");

    const char *msg = (*env)->GetStringUTFChars(env, jmsg, NULL);
    log_record("call", "send", 0, msg ? msg : "", msg ? strlen(msg) : 0);
    WaitBox wb;
    waitbox_init(&wb, "send");
    int rc = logosdelivery_ctx_send(ctx, msg, on_reply_cb, &wb);
    (*env)->ReleaseStringUTFChars(env, jmsg, msg);
    if (rc == RET_OK) waitbox_wait(&wb);
    else waitbox_finish(&wb, rc, "immediate_err", NULL);

    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
}

JNIEXPORT jstring JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_stopNode(JNIEnv *env, jclass cls) {
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (!ctx) return (*env)->NewStringUTF(env, "err:no_ctx");

    log_record("call", "stop", 0, "", 0);
    WaitBox wb;
    waitbox_init(&wb, "stop");
    int rc = logosdelivery_ctx_stop_node(ctx, on_reply_cb, &wb);
    if (rc == RET_OK) waitbox_wait(&wb);
    else waitbox_finish(&wb, rc, "immediate_err", NULL);

    jstring out = (*env)->NewStringUTF(env, wb.text ? wb.text : "");
    waitbox_destroy(&wb);
    return out;
}

JNIEXPORT void JNICALL
Java_org_logosdelivery_pausetest_NativeBridge_destroyNode(JNIEnv *env, jclass cls) {
    (void)env;
    (void)cls;
    pthread_mutex_lock(&g_ctx_mtx);
    LogosDeliveryCtx *ctx = g_ctx;
    g_ctx = NULL;
    pthread_mutex_unlock(&g_ctx_mtx);
    if (ctx) {
        log_record("call", "destroy", 0, "", 0);
        logosdelivery_ctx_destroy(ctx);
        log_record("reply", "destroy", 0, "destroyed", 9);
    }
}
