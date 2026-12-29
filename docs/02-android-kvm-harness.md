# 02 — Android 34 KVM Validation Harness (`harness/android/`)

This document specifies how the Android validation suite builds, deploys, instruments, and measures `liblogosdelivery.so` inside a local Linux KVM Android 34 emulator without Android Studio or Gradle.

---

## 1. Why an Installed APK (Real App UID) Is Mandatory

Running a cross-compiled native CLI binary via `adb push` + `adb shell /data/local/tmp/test_bin` executes as `UID 2000` (`shell`) or `UID 0` (`root`). On Android 10–14+:
1. `DeviceIdleController` (Doze) netfilter chains (`fw_dozable`, `fw_standby`, `fw_powersave`) match application UIDs (`UID >= 10000`, `u0_a*`) and exempt `root`/`shell`.
2. ActivityManager process lifecycle states, `BroadcastReceiver` background limits, `ForegroundService` (`dataSync`) permissions, and Cached App Freezer cgroups apply only to PackageManager-installed APKs.
3. Per-UID kernel packet accounting (`iptables -m owner --uid-owner <UID>`) isolates the exact packets emitted by the `logos-delivery` app from Android OS background traffic (`connectivitycheck.gstatic.com`, `android.googleapis.com` QUIC `:443`, mDNS `:5353`, ARP, and `adbd`).

Packaging `liblogosdelivery.so` inside `org.logosdelivery.pausetest` assigns it a dedicated Linux UID (`10192` in our AVD) while keeping build time under 3 seconds once `liblogosdelivery.so` is compiled.

---

## 2. Software Components

### 2.1 Host Core Service Node ([`harness/service_node.nim`](../harness/service_node.nim))
A standalone Nim binary compiled against the same `logos-delivery` tree under test. It boots a `Core` node on `0.0.0.0` (`TCP 60000`, `QUIC 60001`, `cluster-id = 3`, `shard = [0]`, Relay + Filter v2 + Store v3 `sqlite://:memory:` + Lightpush + PeerExchange, `nat = "none"`) and exposes an HTTP control server on `127.0.0.1:18645`:
- `GET /info` — returns `peerId`, `tcpPort`, `quicPort`, `pubsubTopic` (`/waku/2/rs/3/0`), and `listenAddrs`. From inside the Android guest, the host loopback/gateway is reachable at `10.0.2.2:60000`.
- `GET /peers` — returns live `peerManager.connectedPeers()` count and peer IDs with `wall_ms`.
- `POST /publish` — constructs a non-ephemeral `WakuMessage` with nanosecond timestamp, computes `computeMessageHash(pubsubTopic, msg)`, publishes to Relay, pushes directly into `wakuFilter.handleMessage` (so live Filter subscribers receive it even in a 1-Core-node test topology without Relay mesh peers), inserts directly into `wakuArchive.handleMessage` (so Store v3 serves it for backfill), and returns `msgHash` (`0x...`).
- `POST /disconnect_all` — calls `peerManager.disconnectAllPeers()` to simulate server eviction or NAT mapping expiry while the mobile client is frozen in Doze or `SIGSTOP`.
- `POST /quit` — orderly HTTP and node shutdown.

### 2.2 Command-Line Zero-Gradle APK Builder ([`harness/android/build_apk.sh`](../harness/android/build_apk.sh))
Builds `pausetest.apk` (`minSdkVersion = 30`, `targetSdkVersion = 34`) directly with SDK/NDK CLI tools in five steps:
1. **JNI Shared Library (`libpausetest_jni.so`)**: Compiles [`jni/pausetest_jni.c`](../harness/android/jni/pausetest_jni.c) together with `nim-ffi`'s vendored TinyCBOR C sources (`cborencoder.c`, `cborparser.c`, etc.) using `aarch64-linux-android30-clang` (or `x86_64-linux-android30-clang`), linking against `liblogosdelivery.so` and `-llog` with `-Wl,-rpath,'$ORIGIN'`. Passing `HAS_PAUSE=0` omits `-DHAS_PAUSE_RESUME` so baseline commits predating `logosdelivery_ctx_pause` still compile and run `s2`/`s3`.
2. **Java Compilation (`javac --release 11`)**: Compiles four classes against `platforms/android-34/android.jar`:
   - [`MainActivity.java`](../harness/android/src/org/logosdelivery/pausetest/MainActivity.java) — initializes `/data/user/0/org.logosdelivery.pausetest/files/events.jsonl` and registers a `ConnectivityManager.NetworkCallback` logging `onAvailable`, `onLost`, and `onCapabilitiesChanged` (Wi-Fi/cellular/validated internet).
   - [`ControlReceiver.java`](../harness/android/src/org/logosdelivery/pausetest/ControlReceiver.java) — exported `BroadcastReceiver` handling `org.logosdelivery.pausetest.CMD` intents asynchronously via `goAsync()` on a single-thread executor (`op = create | start | subscribe | pause | resume | send | stop | destroy | clock | start_fg | stop_fg`, with base64-encoded JSON config payloads via `arg_b64`).
   - [`EdgeService.java`](../harness/android/src/org/logosdelivery/pausetest/EdgeService.java) — optional Android 14 `FOREGROUND_SERVICE_TYPE_DATA_SYNC` service for testing foreground-service exemptions.
   - [`NativeBridge.java`](../harness/android/src/org/logosdelivery/pausetest/NativeBridge.java) — `native` method declarations backed by `libpausetest_jni.so`.
3. **DEX Bytecode (`d8 --min-api 30`)**: Converts `.class` files into `classes.dex`.
4. **Resource Packaging (`aapt2 link` + `zip` + `zipalign -p 4`)**: Packages `AndroidManifest.xml`, `classes.dex`, `lib/<abi>/liblogosdelivery.so`, and `lib/<abi>/libpausetest_jni.so` (`android:extractNativeLibs="true"`).
5. **V2/V3 APK Signing (`apksigner sign`)**: Auto-generates an ephemeral debug RSA-2048 keystore on first run and outputs signed `build/<abi>/pausetest.apk`.

### 2.3 Triple-Clock C JNI Bridge ([`harness/android/jni/pausetest_jni.c`](../harness/android/jni/pausetest_jni.c))
Wraps asynchronous `liblogosdelivery.h` C callbacks (`logosdelivery_ctx_create`, `logosdelivery_ctx_start_node`, `logosdelivery_ctx_subscribe`, `logosdelivery_ctx_pause`, `logosdelivery_ctx_resume`, `logosdelivery_ctx_send`, `logosdelivery_ctx_stop_node`, `logosdelivery_ctx_destroy`) in `pthread_cond_t` `WaitBox` primitives on the background executor thread (never blocking Chronos's internal Nim thread) and registers all 8 FFI event listeners (`onMessageReceived`, `onMessageSent`, `onMessagePropagated`, `onMessageError`, `onConnectionStatusChange`, `onConnectionChange`, `onTopicHealthChange`, `onNodeError`).

Every `call`, `reply`, `event`, `lifecycle`, and `network` transition records `CLOCK_REALTIME` (`wall_ms`), `CLOCK_MONOTONIC` (`mono_ms`), `CLOCK_BOOTTIME` (`boot_ms`), and `boot_ms - mono_ms` (`drift_ms`) atomically to both `logcat` (`TAG=LOGOS_PAUSE_TEST`) and `events.jsonl`.

### 2.4 Dual Packet Instrumentation ([`harness/android/run_android_suite.py`](../harness/android/run_android_suite.py))
Each scenario captures network activity through two independent mechanisms simultaneously:
1. **Per-UID Netfilter Chain (`LOGOS_ACCT`)**:
   ```bash
   iptables -N LOGOS_ACCT
   iptables -A LOGOS_ACCT -p udp --dport 53 -j RETURN      # DNS (OnlineMonitor 1.1.1.1:53, DNS disc)
   iptables -A LOGOS_ACCT -p tcp --dport 60000 -j RETURN   # Waku service node TCP
   iptables -A LOGOS_ACCT -p udp --dport 60001 -j RETURN   # Waku service node QUIC
   iptables -A LOGOS_ACCT -p udp -j RETURN                 # Other UDP (discv5 :9000, NAT-PMP :5351, SSDP :1900)
   iptables -A LOGOS_ACCT -p tcp -j RETURN                 # Other TCP
   iptables -A LOGOS_ACCT -j RETURN                        # Any other IP protocol
   iptables -I OUTPUT 1 -m owner --uid-owner 10192 -j LOGOS_ACCT
   iptables -Z LOGOS_ACCT
   ```
   Inserted at rule position 1 of `OUTPUT` (ahead of Android's `fw_dozable` drop chains!), so in `s1` (`pause`) it proves **0 packets attempted by the app socket layer**, and in `s2` (`Deep Doze`) it counts **every packet the app attempted** even when Android's Doze firewall subsequently drops them before `wlan0`.
2. **Guest Kernel Packet Capture (`/system/bin/tcpdump -U -i any -w /data/local/tmp/<scenario>.pcap`)**:
   Captures raw `DLT_LINUX_SLL2` frames inside the Android guest across loopback and `wlan0`/`eth0`, pulled via `adb pull` and decoded by [`harness/analyze_pcap.py`](../harness/analyze_pcap.py).

---

## 3. Scenario Matrix

| Scenario ID | Config | Procedure | Pass Invariants (Fixed Stack) |
| --- | --- | --- | --- |
| `s1a` (`s1a_pause_no_discv5`) | Edge, `discv5=false` | Connect -> verify live Filter msg -> `pause(0)` -> wait 3 s -> zero `LOGOS_ACCT` -> publish `gap1` & `gap2` across 45 s quiet window -> read `LOGOS_ACCT` -> `resume()` -> await Store backfill -> verify post-resume live Filter msg | `pause_reply_ret == 0`, `Disconnected - onReply <= 0 ms`, `uid_quiet_packets.total_pkts == 0` (`0 B`), `leaked_during_pause == 0`, both gaps recovered (`source == "history"`), post-resume live msg delivered. |
| `s1b` (`s1b_pause_default_discv5`) | Edge, `discv5` omitted (mode/preset default) | Same as `s1a` with `discv5-discovery` unset in JSON overrides | Same as `s1a`. |
| `s1c` (`s1c_pause_discv5_on`) | Edge, `discv5=true`, `discv5-udp-port=0` | Same as `s1a` with `discv5` UDP DHT explicitly active prior to `pause(0)` | Same as `s1a` (verifies `discv5` UDP socket and search/reconcile loops stop completely during pause and rebind cleanly on resume). |
| `s2` (`s2_doze_no_pause`) | Edge, `discv5=false`, **no `pause`/`resume` calls** | Connect -> verify live msg -> `KEYCODE_HOME` -> `dumpsys battery unplug` -> `dumpsys deviceidle force-idle` -> publish `gap1`, `/disconnect_all`, `gap2` over 60 s -> `deviceidle unforce` -> `am start MainActivity` (no `resume()`) | Measures unpaused Doze packet attempts vs on-wire drops and verifies automatic Store backfill recovery time (`~68 s`, governed by `RecvService` `archiveTime = 60 s` + variance). |
| `s3` (`s3_freeze_no_pause`) | Edge, `discv5=false`, **no `pause`/`resume` calls** | Connect -> verify live msg -> `kill -STOP <app_pid>` -> publish `gap1`, `/disconnect_all`, `gap2` over 45 s -> `kill -CONT <app_pid>` (no `resume()`) | Verifies unpaused survival and automatic Store backfill (`~67 s`) after Android Cached App Freezer / `SIGSTOP` process suspension + server peer eviction. |

---

## 4. Exact Reproduction Commands

```bash
# 1. Cross-compile arm64-v8a liblogosdelivery.so inside your logos-delivery checkout
cd /path/to/logos-delivery
make -j4 build-liblogosdelivery-for-android-arch \
  DISABLE_RLN=true \
  ANDROID_ARCH=aarch64-linux-android \
  CROSS_TARGET=aarch64-linux-android \
  CPU=arm64 \
  ABIDIR=arm64-v8a \
  ANDROID_COMPILER=aarch64-linux-android30-clang

# 2. Build pausetest.apk
/path/to/logos-delivery-mobile-bench/harness/android/build_apk.sh \
  /path/to/logos-delivery arm64-v8a 1

# 3. Compile host service_node against the same logos-delivery checkout
NIM_BIN="$(ls -d "$PWD"/nimbledeps/pkgs2/nim-2.2.*/bin | head -n1)/nim"
cp /path/to/logos-delivery-mobile-bench/harness/service_node.nim build/service_node.nim
"$NIM_BIN" c --mm:orc --threads:on -d:disable_rln -d:chronicles_log_level=INFO \
  -o:build/service_node build/service_node.nim
rm -f build/service_node.nim

# 4. Boot headless KVM Android 34 AVD (requires userdebug/google_apis image for `adb root`)
~/Android/Sdk/emulator/emulator -avd logos_api34 \
  -no-window -no-audio -no-boot-anim -no-snapshot-save -gpu swiftshader_indirect &
~/Android/Sdk/platform-tools/adb wait-for-device

# 5. Run the suite
python3 /path/to/logos-delivery-mobile-bench/harness/android/run_android_suite.py \
  --apk /path/to/logos-delivery-mobile-bench/harness/android/build/arm64-v8a/pausetest.apk \
  --service-bin /path/to/logos-delivery/build/service_node \
  --pcap /tmp/unused.pcap \
  --workdir /tmp/android-run \
  --only s1a,s1b,s1c
```
