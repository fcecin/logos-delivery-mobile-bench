# logos-delivery-mobile-bench

External mobile OS validation harness, packet-level datasets, and architectural audit records for `logos-delivery` Edge backgrounding (`logosdelivery_ctx_pause` with silent and `keepReceiving = true` `CLOCK_BOOTTIME` modes, legacy `logosdelivery_ctx_heartbeat` draft comparison, and `logosdelivery_ctx_resume` across Android Doze, Android Cached App Freezer, and iOS `UIApplication` background suspension).

This code lives outside `logos-delivery` because full OS-level validation requires platform toolchains and privileged runtime hooks that do not fit unit-test CI:
- **Android**: a real-UID native APK (`org.logosdelivery.pausetest`, UID `10192`) running inside a local Linux KVM Android 34 (API 34) `arm64`/`x86_64` emulator, instrumented with Linux netfilter `iptables -m owner --uid-owner`, guest `/system/bin/tcpdump`, `dumpsys deviceidle force-idle` (Deep Doze), and `SIGSTOP` process freezing.
- **iOS**: a UIKit Objective-C application (`PauseTest.app`) linked against `liblogosdelivery.a` and executed on GitHub Actions macOS runners (`macos-15-intel` / `macos-15`) via `xcrun simctl`, exercising `applicationDidEnterBackground`, `beginBackgroundTaskWithName:`, `endBackgroundTask:`, immediate `SIGSTOP` suspension, and dual `lo0` + `en0` packet capture.

---

## Top-Line Empirical Summary (Android 34 KVM, 45 s Quiet Window)

| Run / Stack | `pause(0)` `Disconnected - onReply` | App UID `10192` Packets (45 s) | App UID Bytes (45 s) | Unbroken Waku + `1.1.1.1:53` PCAP Silence | `NAT-PMP` (`:5351`) / `SSDP` (`:1900`) Packets | Post-Resume Store Backfill |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline draft (`233c232a`, `s1a`, `discv5=false`) | `+99 ms` (reply raced ahead of teardown) | `25` (`18` DNS + `3` TCP + `4` NAT) | `1,785 B` | `< 5.0 s` (5 s `1.1.1.1:53` DNS loop + 30 s TCP redial) | `4` | `history` + `history` |
| Baseline draft (`233c232a`, `s1b`, `discv5=default`) | `+53 ms` (reply raced ahead of teardown) | `26` (`18` DNS + `1` TCP + `7` NAT) | `1,974 B` | `< 5.0 s` | `7` | `history` + `history` |
| Unpaused Deep Doze (`233c232a`, `s2`, 60 s `force-idle`) | n/a (`pause` not called) | `61` attempted (`48` DNS + `11` TCP + `2` QUIC; dropped by Doze firewall) | `6,204 B` | `60.0 s` on `wlan0` (kernel-dropped) | `0` | Auto-recovered in `68.17 s` without `resume()` |
| Unpaused `SIGSTOP` freeze (`233c232a`, `s3`, 45 s) | n/a (`pause` not called) | `3` TCP | `120 B` | `45.0 s` | `1` on wake | Auto-recovered in `67.07 s` without `resume()` |
| Pre-NAT-order fix (`rescue-android-final`, `s1a..s1c`) | `-5019` to `-5181 ms` (5.1 s `libplum` stall) | `0` | `0 B` | `45.0 s` | `1` during teardown | `history` + `history` (`66.93..68.11 s`) |
| Final 3-PR stack (`s1a`, `discv5=false`, silent pause) | `-305 ms` (disconnected before reply) | `0` | `0 B` | `45.0 s` (`0` Waku, `0` DNS) | `0` | `history` + `history` (`70.24 s`) + live post-msg |
| Final 3-PR stack (`s1b`, `discv5=default`, silent pause) | `-303 ms` (disconnected before reply) | `0` | `0 B` | `45.0 s` (`0` Waku, `0` DNS) | `0` | `history` + `history` (`70.96 s`) + live post-msg |
| Final 3-PR stack (`s1c`, `discv5=true`, silent pause) | `-303 ms` (disconnected before reply) | `0` | `0 B` | `45.0 s` (`0` Waku, `0` DNS, `0` discv5) | `0` | `history` + `history` (`70.98 s`) + live post-msg |

## `keepReceiving = true` on `CLOCK_BOOTTIME` Head-to-Head (`s4_keep_receiving_heartbeat`, Android 34 KVM, `discv5 = true`)

| Stack | Live Filter Rx Latency | App UID Idle Packets (45 s) | App UID Idle Bytes (45 s) | Post-Idle Live Rx | `pause(0, true) -> pause(0, false)` Open Peers / Leaked Rx | `pause(0, false) -> pause(0, true)` Wake & Live Rx |
| --- | ---: | ---: | ---: | --- | --- | --- |
| Upstream `keepReceiving` draft (`d7a0c347`, UID `10193`) | `11.2 ms` (`live`) | `70` (`51` TCP + `19` UDP) | `5,601 B` | `true` | `1` open peer, `leaked = true` (no-op) | n/a (`pauseFut != nil` no-op) |
| Final 3-PR stack (`b4d92a64`, `#5075`..`#5077`, UID `10195`) | `20.9 ms` (`live`) | `0` client-initiated / `0` UDP (`4` TCP replies to server probe) | `376 B` (`44.84 s` zero-packet silence) | `true` | `0` open peers, `leaked = false` | `1` peer (`RET_OK`), `wake_live_delivered = true` |

---

## Repository Map

### Documentation (`docs/`)
- [`docs/01-mobile-os-physics.md`](docs/01-mobile-os-physics.md) — OS kernel and runtime invariants: Android Doze (`deviceidle` netfilter chains), Android Cached App Freezer (`SIGSTOP`), `CLOCK_MONOTONIC` vs `CLOCK_BOOTTIME`, iOS `beginBackgroundTask` / `endBackgroundTask` / `0xdead10cc`, `mach_absolute_time` vs `mach_continuous_time`, and NAT timeout vs 300 s Waku Filter TTL.
- [`docs/02-android-kvm-harness.md`](docs/02-android-kvm-harness.md) — Local Linux KVM Android 34 architecture: command-line NDK/JNI/TinyCBOR/d8/aapt2 APK build (`pausetest.apk`), real app UID `10192`, `BroadcastReceiver` intents, triple-clock JSONL logging, `iptables -m owner` accounting, guest `tcpdump`, and reproduction commands.
- [`docs/03-ios-github-actions-harness.md`](docs/03-ios-github-actions-harness.md) — GitHub Actions iOS Simulator architecture: why iOS runs on hosted macOS runners (`macos-15-intel` x86_64 and `macos-15` arm64), static archive linking (`liblogosdelivery.a` + `libtinycbor.a` + `libleopard.a`), UIKit `PauseTest.app` TCP control protocol, `com.apple.Preferences` foreground swap + `SIGSTOP` race proof, and `macos-15` arm64 queue-starvation notes.
- [`docs/04-baseline-audit-and-defects.md`](docs/04-baseline-audit-and-defects.md) — Code-level root causes and `file:line` traces on `master` (`46f1c20d`) and baseline draft (`233c232a`): `OnlineMonitor` 5 s `1.1.1.1:53` DNS loop, `DeliveryDialer` pre-abort TCP handshake, `libplum` UPnP/NAT-PMP traffic and 5 s RFC1918 stall, `discv5` UDP socket, open listening sockets + `refreshPeerMetadata` peer deletion, `pause(0)` callback race, monotonic sleep-detector blindness, and Edge reachability bloat.
- [`docs/05-two-pr-architecture-and-rounds.md`](docs/05-two-pr-architecture-and-rounds.md) — Design of the converged 2-PR stack (`ff32a766` lower-layer restartability/cancellation/persistency + `4a756ea7` `LogosDelivery` single-lock top-down orchestration) and complete defect ledger across 10 adversarial audit rounds (`R1..R10`).
- [`docs/06-empirical-runs-and-pcap-ledger.md`](docs/06-empirical-runs-and-pcap-ledger.md) — Chronological data ledger across all 5 captured Android KVM datasets and iOS Simulator runs, including packet breakdowns, clock drift tables, and instructions for querying raw `.pcap` and `.jsonl` files.
- [`docs/07-phase2-mobile-native-roadmap.md`](docs/07-phase2-mobile-native-roadmap.md) — Technical specification for follow-up mobile-native Edge QoS: silent-pause apps vs live-receive foreground services, `CLOCK_BOOTTIME` / `mach_continuous_time` sleep detection, stripping AutoNAT/CircuitRelay-hop/10 s keepalive from Edge mode, `networkChanged`, and 180 s `CLOCK_BOOTTIME` filter heartbeats.

### Harness Software (`harness/` & `.github/workflows/`)
- [`harness/service_node.nim`](harness/service_node.nim) — Standalone Core service node (Relay + Filter + Store + Lightpush) exposing HTTP control endpoints (`/info`, `/peers`, `/publish`, `/disconnect_all`, `/quit`) on `127.0.0.1:18645`.
- [`harness/analyze_pcap.py`](harness/analyze_pcap.py) — Zero-dependency Python `libpcap` decoder supporting Ethernet, BSD Loopback, Linux SLL, Linux SLL2, and Raw IP frames with DNS QNAME extraction.
- [`harness/android/`](harness/android/) — Android APK sources (`jni/pausetest_jni.c`, Java Activity/BroadcastReceiver/ForegroundService, `build_apk.sh`, and `run_android_suite.py`).
- [`harness/ios/`](harness/ios/) — iOS UIKit app (`PauseTestApp/main.m`, `Info.plist`) and simulator orchestrator (`run_ios_suite.py`).
- [`.github/workflows/ios-sim-pauseresume.yml`](.github/workflows/ios-sim-pauseresume.yml) — Self-contained GitHub Actions workflow testing either baseline (`233c232a`) or patched (`4a756ea7`) `logos-delivery` on `macos-15-intel` or `macos-15`.

### Patches & Raw Run Datasets (`patches/` & `runs/`)
- [`patches/`](patches/) - Exact `git format-patch` commits for the 3-PR stack (`#5075` `e6fac0da` lower-layer restartability/cancellation/persistency, `#5076` `e1f73a0f` `LogosDelivery` silent pause/resume, `#5077` `b4d92a64` wire-quiet `keepReceiving` on `CLOCK_BOOTTIME` + QUIC-to-TCP migration + 3-connection cap) cleanly applicable onto `fb188b6b74928bb91ce70a684c1a6f0afb9d841e` (`#4968`).
- [`runs/README.md`](runs/README.md) - Schema reference and directory index for [`runs/01-pr4968-baseline-android/`](runs/01-pr4968-baseline-android/) through [`runs/07-final-3pr-stack-android-kvm/`](runs/07-final-3pr-stack-android-kvm/) (plus iOS Simulator datasets).
