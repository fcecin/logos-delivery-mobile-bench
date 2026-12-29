# Raw Emulator & Simulator Datasets (`runs/`)

Every subdirectory in `runs/` contains raw, unmodified machine outputs captured from real Android 34 KVM (`arm64-v8a` / `x86_64`) or iOS Simulator runs against [`harness/service_node.nim`](../harness/service_node.nim). Compiled `service_node` ELF binaries and redundant whole-boot `emu.pcap` files are omitted; all per-scenario packet captures, triple-clock event streams, service-node logs, and JSON summaries are preserved.

---

## Directory Index

| Directory | Target `logos-delivery` Commit | Scenarios Captured | Key Empirical Observation |
| --- | --- | --- | --- |
| [`01-pr4968-baseline-android/`](01-pr4968-baseline-android/) | `233c232abc53df08238b72a7836c24ea1dcd5b92` (draft Edge pause) | `s1a`, `s1b`, `s2_doze`, `s3_freeze` | `pause(0)` replies `+99 ms` / `+53 ms` *before* `EventDisconnected`; UID `10192` emits `25..26` outbound packets (`18` `1.1.1.1:53` DNS + TCP `SYN` handshake + `libplum` UPnP/NAT-PMP) in 45 s; unpaused Deep Doze (`s2`) and `SIGSTOP` (`s3`) auto-recover via Store backfill in `68.17 s` / `67.07 s` without calling `resume()`. |
| [`02-rescue-proto-android/`](02-rescue-proto-android/) | Early single-PR rescue prototype | `s1a`, `s1b`, `s1c` | First proof of `0` UID `10192` packets across 45 s with `discv5=true` (`-107 ms` disconnect-before-reply). |
| [`03-rescue-pre-nat-order-android/`](03-rescue-pre-nat-order-android/) | Pre-NAT-ordering 2-PR stack | `s1a`, `s1b`, `s1c` | `0` UID `10192` quiet-window packets, but `srv_disc_sec = 5.087..6.027 s` and `race = -5019..-5181 ms` exposed `NATService.stop()` running *after* `disconnectAllPeers()`, triggering a 5 s `PlumMapper.map()` NAT-PMP timeout on RFC1918 `10.0.2.16`. |
| [`04-rescue-nat-ordered-android/`](04-rescue-nat-ordered-android/) | `2774d97b` (`NATService` stopped first, before Edge `nat="none"` default) | `s1a`, `s1b`, `s1c` | Teardown dropped from `5.087 s -> 0.128 s` (`-26 / -53 / -20 ms`), `0` UID `10192` quiet packets, while guest pcap caught `1` residual NAT-PMP packet (`10.0.2.2:5351`) on `resume()` due to `DefaultCLINat = "any"`. |
| [`05-final-4a756ea7-android/`](05-final-4a756ea7-android/) | `4a756ea7e78fbb647b79a4d98817516bdcfb16ae` (Round 10 2-PR stack) | `s1a`, `s1b`, `s1c` | `0` UID `10192` packets / `0` bytes across all 45 s quiet windows, `0` NAT-PMP packets anywhere in the run, `48.52..48.54 s` unbroken Waku + `1.1.1.1:53` pcap silence, `-325..-327 ms` disconnect-before-reply (including QUIC `CloseWait` + SQLite WAL checkpoint), `history` + `history` Store backfill, and post-resume live delivery. |
| [`06-pr5055-d7a0c347-keep-receiving-android-kvm/`](06-pr5055-d7a0c347-keep-receiving-android-kvm/) | `d7a0c34797ec4b63ac4645ad5f7af2c5ac1230d4` (upstream heartbeat draft) | `s4_keep_receiving_heartbeat` | Live Filter delivery works (`11.2 ms`), while UID `10193` emits `70` outbound packets (`5,601 B`: `51` TCP service packets + `19` UDP packets) across a 45 s idle `keepReceiving=true` window; `heartbeat()` takes `1,075.8 ms` (alive) and `1,068.2 ms` (`404` resubscribe); upgrading `pause(0, true) -> pause(0, false)` returns `RET_OK` as a no-op (`peers=1`, `leaked=true`). |
| [`07-final-3pr-stack-android-kvm/`](07-final-3pr-stack-android-kvm/) | Final 3-PR stack (`#5075`..`#5077`, `0001..0003` on `fb188b6b`) | `s1a`, `s1b`, `s1c`, `s4_keep_receiving_heartbeat` | `0` UID `10195` packets / `0` bytes across all three 45 s silent-pause (`s1a..s1c`, `-303..-305 ms` disconnect-before-reply) windows; `0` client-initiated / `0` UDP packets across 45 s idle `keepReceiving=true` (`44.84 s` zero-packet silence + `4` TCP replies `376 B` to 1 inbound server probe), `20.9 ms` live Filter delivery while paused, `0` open peers / `0` leaked messages after `pause(0, true) -> pause(0, false)`, and immediate live delivery after `pause(0, false) -> pause(0, true)`. |

---

## File Schemas

### 1. `*_events.jsonl` (App-Side Triple-Clock Event Stream)
Written by [`harness/android/jni/pausetest_jni.c`](../harness/android/jni/pausetest_jni.c) on Android (`/data/user/0/org.logosdelivery.pausetest/files/events.jsonl`) and [`harness/ios/PauseTestApp/main.m`](../harness/ios/PauseTestApp/main.m) on iOS (`LOGOS_IOS_LOG_PATH`). Each line is one JSON object flushed immediately (`fflush`) under a `pthread_mutex_t`:

```json
{
  "wall_ms": 1798531942118,
  "mono_ms": 32844,
  "boot_ms": 32844,
  "drift_ms": 0,
  "kind": "event",
  "name": "onConnectionChange",
  "ret": 0,
  "payload": "{\"peerId\":\"16Uiu2HA...\",\"peerEvent\":\"EventDisconnected\"}"
}
```

| Field | Android Source | iOS Source | Meaning |
| --- | --- | --- | --- |
| `wall_ms` | `clock_gettime(CLOCK_REALTIME)` | `clock_gettime(CLOCK_REALTIME)` | Unix epoch milliseconds (subject to NTP/guest clock offset relative to host). |
| `mono_ms` | `clock_gettime(CLOCK_MONOTONIC)` | `mach_absolute_time()` scaled via `mach_timebase_info` | Monotonic awake clock in milliseconds (**pauses during hardware SoC suspend**; matches Nim Chronos `Moment.now()`). |
| `boot_ms` | `clock_gettime(CLOCK_BOOTTIME)` | `mach_continuous_time()` scaled via `mach_timebase_info` | Suspend-inclusive monotonic clock in milliseconds (**continues ticking across SoC sleep**). |
| `drift_ms` | `boot_ms - mono_ms` | `boot_ms - mono_ms` | Cumulative duration (ms) spent in hardware system suspend since boot. |
| `kind` | `"call" \| "reply" \| "event" \| "listener" \| "lifecycle" \| "network" \| "clock"` | Same | Record category (`call` logged immediately before C FFI invocation; `reply` logged inside C FFI completion callback). |
| `name` | FFI op or event name | Same | Operation (`create`, `start`, `subscribe`, `pause`, `resume`, `send`, `stop`, `destroy`, `bg_task_pause`) or callback (`onMessageReceived`, `onConnectionChange`, `onConnectionStatusChange`, `onTopicHealthChange`, `onNodeError`). |
| `ret` | `int` (`0 == RET_OK`) | `int` (`0 == RET_OK`) | Return status passed to the C FFI callback. |
| `payload` | UTF-8 string | UTF-8 string | Raw JSON event payload, error string, or argument summary. |

### 2. `android_report*.json` (Android Suite Summary)
Emitted by [`harness/android/run_android_suite.py`](../harness/android/run_android_suite.py):
- `uid`: Linux application UID assigned by Android PackageManager (`10192`, i.e., `u0_a192`).
- `pause_reply_ret`: C FFI callback status for `logosdelivery_ctx_pause(ctx, 0, ...)` (`0 == RET_OK`).
- `race_disconnected_minus_reply_ms`: `EventDisconnected.boot_ms - pause_reply.boot_ms` measured strictly on the guest kernel's `CLOCK_BOOTTIME`.
  - **Positive (`> 0`)**: `pause(0)` returned `RET_OK` *before* peers disconnected (teardown race defect).
  - **Negative or zero (`<= 0`)**: peers disconnected *before* `pause(0)` fired its `onReply` callback (required contract for iOS `endBackgroundTask`).
- `srv_disc_sec`: Host wall-clock seconds from sending the `pause(0)` intent until `service_node` `/peers` reported `count == 0`.
- `uid_quiet_packets`: Exact Linux kernel netfilter packet and byte counters from `iptables -L LOGOS_ACCT -v -n -x` matched via `-m owner --uid-owner 10192`, zeroed 3.0 s after `pause(0)` and read immediately before `resume()` (45.0 s window, completely immune to Android OS background noise and guest-vs-host wall-clock skew):
  1. `dns_udp_pkts` (`-p udp --dport 53`)
  2. `svc_tcp_pkts` (`-p tcp --dport 60000`)
  3. `svc_quic_pkts` (`-p udp --dport 60001`)
  4. `other_udp_pkts` (`-p udp`, catches `discv5` `:9000`, `NAT-PMP` `:5351`, `UPnP SSDP` `239.255.255.250:1900`)
  5. `other_tcp_pkts` (`-p tcp`)
  6. `other_pkts` (all remaining IP protocols)
- `pcap_quiet`: Output of `analyze_pcap.py` over the guest `/system/bin/tcpdump -U -i any` capture (`DLT_LINUX_SLL2 = 276`). Note: `analyze_pcap.py` filters by `[t_quiet_start, t_quiet_end]` in host `time.time()` epoch seconds; if the Android emulator's guest `CLOCK_REALTIME` lags or leads host epoch time by several seconds, `pcap_quiet` slices across the pre-pause or post-resume boundary even when `uid_quiet_packets.total_pkts == 0`. Inspecting packet-timestamp silence gaps directly inside the `.pcap` file (see [`docs/06-empirical-runs-and-pcap-ledger.md`](../docs/06-empirical-runs-and-pcap-ledger.md)) measures guest-relative wire silence independent of host clock offset.

### 3. `*.pcap` (Packet Captures)
Standard `libpcap` files (`magic = 0xa1b2c3d4`, microsecond resolution, `linktype = 276` `DLT_LINUX_SLL2` on Android `-i any`; `DLT_NULL = 0` on macOS `lo0`, `DLT_EN10MB = 1` on macOS `en0`). Analyze any capture with zero third-party packages via:

```bash
python3 harness/analyze_pcap.py runs/05-final-4a756ea7-android/s1a_pause_no_discv5.pcap
```
