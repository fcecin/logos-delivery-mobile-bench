# 01 — Mobile OS Backgrounding, Clocks, and Socket Physics

This document records the operating-system facts governing `logos-delivery` Edge nodes on Android and iOS, and explains why desktop/server assumptions (`127.0.0.1` loopback tests, `CLOCK_MONOTONIC` timers, always-open listening sockets, and continuous 5–10 s health loops) fail on mobile hardware.

---

## 1. Two Distinct Mobile Backgrounding Regimes

Mobile applications embedding `liblogosdelivery` operate in one of two mutually incompatible regimes when moved out of the foreground:

| Property | Regime A: Silent Suspend (`pause` / `resume`) | Regime B: Low-Power Live Receive (Android Foreground Service) |
| --- | --- | --- |
| Target platform | iOS background transition; Android apps relying on push notifications or poll-on-open | Android apps holding `FOREGROUND_SERVICE` (`dataSync` / `connectedDevice` / persistent notification) without FCM/APNs |
| Desired network traffic while backgrounded | **Strictly `0` packets / `0` bytes** (both outbound and inbound) | Minimal keep-alive under Waku Filter's `300 s` subscription TTL (e.g., one `180 s` ping across `<= 3` peers) |
| Socket state while backgrounded | All TCP, QUIC, WebSocket, and `discv5` UDP file descriptors closed | Outbound TCP/QUIC connections to Filter service peers kept open |
| Local SQLite state | All queued writes committed and WAL-checkpointed onto `.db` before OS freeze | Normal incremental persistence |
| Recovery mechanism on foregrounding | `logosdelivery_ctx_resume()` restarts transports and triggers Store backfill | Continuous live Filter push; Store backfill only across connectivity drops or SoC sleep gaps |

Conflating Regime A and Regime B breaks both:
- Leaving `OnlineMonitor` (5 s), `keepAliveLoop` (10 s), `staticRedialLoop` (30 s), `discv5` UDP DHT, or `libplum` NAT renewal running in Regime A drains battery and risks OS background-execution termination.
- Calling hard-disconnect `pause()` in Regime B prevents receiving live messages for background notifications.

---

## 2. Android OS Enforcement Mechanisms

### 2.1 Deep Doze (`deviceidle`)
When an Android device is unplugged, stationary, and screen-off, `DeviceIdleController` enters Deep Doze (reproducible deterministically via `adb shell dumpsys battery unplug && adb shell dumpsys deviceidle force-idle`):
1. **Per-UID Netfilter Drop**: Android inserts kernel netfilter owner rules blocking network egress and ingress for non-whitelisted app UIDs (`u0_a*`, UID `>= 10000`). Note that `root` (`UID 0`) and `shell` (`UID 2000`) bypass Android's app UID netfilter chains — testing a native binary via `adb shell /data/local/tmp/binary` **does not exercise Doze firewalling**. Only a real installed APK (`UID 10192` in our runs) traverses the real Doze netfilter rules.
2. **Observed Effect on Unpaused `logos-delivery` (`runs/01-pr4968-baseline-android/s2_doze_*`)**:
   - When Doze drops packets locally in netfilter, `write()` / `sendto()` returns `EPERM` / `ENETUNREACH` or times out inside the app process without a single packet reaching `wlan0` (`pcap_doze.counts.total == 0`).
   - Inside the app UID, `OnlineMonitor` immediately sees 0 connected peers and attempts **48 UDP DNS packets** (`1.1.1.1:53`) plus **11 TCP** and **2 QUIC** packets (`61` packets / `6,204 B` in 60 s) against the local kernel firewall whenever the CPU is awake.
   - During real physical-device Doze, the SoC also suspends CPU execution between maintenance windows, pausing `CLOCK_MONOTONIC`.

### 2.2 Cached App Freezer (Android 11+ / API 30+)
When an Android app has no visible `Activity` and no active `ForegroundService`, ActivityManager moves its process into the cached cgroup freezer (equivalent to `SIGSTOP`) within seconds to minutes:
- All threads (`Chronos` event loop, `Persistency` SQLite worker threads, `ServiceDiscoveryWorker` threads, `libplum` C threads) stop executing instructions mid-flight with zero warning.
- Any open TCP connection receives no keepalives; remote fleet nodes or carrier NATs drop the mapping after 30–300 s.
- If the process is killed for memory pressure (`lmkd`) while frozen, any SQLite writes still queued in an un-flushed in-memory `nim-brokers` ring or un-checkpointed `-wal` sidecar without durable commit are lost.
- When the user returns (`SIGCONT`), `RecvService` must detect the subscription outage and query Waku Store (`runs/01-pr4968-baseline-android/s3_freeze_*` verified automatic Store backfill in `67.07 s` after a 45 s `SIGSTOP` + server-side `/disconnect_all`).

---

## 3. iOS Background Lifecycle & Suspension Physics

iOS enforces stricter deterministic limits than Android:

1. **`applicationDidEnterBackground:` -> `beginBackgroundTaskWithName:expirationHandler:`**:
   - When the user swipes to the Home screen or locks the phone, UIKit invokes `applicationDidEnterBackground:`.
   - Without `beginBackgroundTask`, UIKit suspends the process (kernel task freeze, analogous to `SIGSTOP`) within ~1–5 seconds.
   - With `beginBackgroundTask`, iOS grants a bounded grace window (typically ~25–30 seconds on modern iOS) purely to flush state and close network resources.
2. **The `endBackgroundTask:` Synchronization Invariant**:
   - As soon as the app calls `[UIApplication endBackgroundTask:]` inside `logosdelivery_ctx_pause(ctx, 0, onReply, ...)`'s `onReply` callback, **iOS is free to freeze the process on the exact next millisecond**.
   - Therefore, when `disconnectAfterMs == 0`, `onReply` **MUST NOT** fire until:
     1. Every in-flight channel/messaging operation has drained or aborted cleanly;
     2. Every outbound dial, RPC stream, discovery loop, and listening/connected TCP/QUIC/UDP socket has closed; and
     3. Every queued SQLite `PersistEvent` and `peers.db` WAL frame has committed and checkpointed.
   - In baseline draft `233c232a`, `MessagingClient.pause()` spawned `self.pauseAfter(0)` asynchronously and returned `ok()` synchronously, firing `onReply(RET_OK)` **53–99 ms before `EventDisconnected`** (Bug `0125`). Under immediate iOS post-`endBackgroundTask` suspension (`ios_s2_bg_task_suspend`), the process freezes with live sockets still open.
3. **File-Lock & Socket Kill Codes (`0xdead10cc`)**:
   - If an iOS process enters suspended state while holding an active SQLite file lock (`BEGIN IMMEDIATE` or active WAL checkpoint lock across shared containers) or receives wake traffic on unclosed listening sockets, SpringBoard/RunningBoard terminates the process (exception code `0xdead10cc` for held file locks).

---

## 4. Monotonic Clocks vs Suspend-Inclusive Clocks

A systemic bug across cross-platform networking libraries written in Nim/Chronos is assuming `Moment.now()` measures real elapsed time across sleep:

| OS | Chronos `Moment.now()` Syscall (`chronos/timer.nim:75-97`) | Advances During SoC Suspend? | Suspend-Inclusive Kernel Clock |
| --- | --- | --- | --- |
| Linux / Android | `clock_gettime(CLOCK_MONOTONIC)` | **NO** (pauses while CPU/SoC is suspended) | `clock_gettime(CLOCK_BOOTTIME)` |
| macOS / iOS | `mach_absolute_time()` | **NO** (pauses while system sleeps) | `mach_continuous_time()` |

Consequences observed in `logos-delivery`:
1. **`keepAliveLoop` Sleep Detector Blindness (`node_health_monitor.nim:660-684`)**:
   - `keepAliveLoop` sleeps `10 s` (`randomPeersKeepalive`) via `sleepAsync`, then checks `if Moment.now() - lastTimeExecuted > 30.seconds:` (`3 * randomPeersKeepalive`) to detect OS sleep and call `disconnectAllPeers()`.
   - Because both `sleepAsync` and `Moment.now()` run on `CLOCK_MONOTONIC` / `mach_absolute_time()`, a 20-minute hardware phone sleep advances `Moment.now()` by **0 ms**. When the phone wakes, `currentTime - lastTimeExecuted` is `~10.002 s` (`<= 30 s`), so `keepAliveLoop` **never detects hardware sleep**.
   - It only fires when the *process alone* was frozen via `SIGSTOP` / cgroup freezer while the device CPU stayed awake (`CLOCK_MONOTONIC` keeps ticking while the CPU runs other processes).
2. **Timer Stretching on Battery**:
   - Any `sleepAsync(60.seconds)` delay (such as `pause(disconnectAfter = 1.minutes)` or `edgeFilterConnectionLoop`'s 30 s ping) only counts *awake* CPU time. On an unplugged mobile device entering light/deep sleep cycles, a 60 s `CLOCK_MONOTONIC` timer can stretch to 5–17 minutes of real wall-clock time, well past the fleet's 300 s Filter subscription TTL and carrier NAT UDP/TCP timeouts.
