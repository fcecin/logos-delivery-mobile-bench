# 07 — Phase 2 Mobile-Native Edge QoS Roadmap

With explicit wire-silent `logosdelivery_ctx_pause` / `logosdelivery_ctx_resume` completed and verified in the 2-PR stack ([`patches/`](../patches/)), four structural improvements remain on `logos-delivery` `master` to make `LogosDeliveryMode.Edge` natively power-efficient even while **unpaused** (both in foreground idle and in Android Foreground Service live-receive mode).

---

## 1. Suspend-Inclusive Sleep Detection (`CLOCK_BOOTTIME` / `mach_continuous_time`)

- **Current Defect**: `NodeHealthMonitor.keepAliveLoop` (`node_health_monitor.nim:660-684`) compares `Moment.now() - lastTimeExecuted > 3 * randomPeersKeepalive` (`30 s`). Because Chronos `Moment.now()` reads `CLOCK_MONOTONIC` on Linux/Android and `mach_absolute_time()` on macOS/iOS, it stops ticking during hardware SoC sleep and never detects whole-device suspend.
- **Required Mechanism**:
  1. Introduce a thin platform clock helper `bootTimeNanoseconds()`:
     - Linux / Android: `clock_gettime(CLOCK_BOOTTIME, ts)`
     - macOS / iOS: `mach_continuous_time()` scaled by `mach_timebase_info`
     - Windows: `QueryInterruptTime` / `GetTickCount64`
  2. Sample `(lastBootNs, lastMonoMoment)` on each health tick. When `(bootDelta - monoDelta) > SuspendResetThreshold` (or `bootDelta > StaleConnectionThreshold`, e.g., `>= 120 s` while not intentionally `Paused`), immediately drop stale half-open sockets (`disconnectAllPeers()`), trigger immediate Edge Filter re-subscription, and wake `RecvService` Store backfill — without emitting `WARN` logs on healthy mobile nodes.

---

## 2. Strip Server/Reachability Protocols and Aggressive Polling from `LogosDeliveryMode.Edge`

`LogosDeliveryMode.Edge` is an outbound-only client (`Filter` client, `Lightpush` client, `Store` client, `PeerExchange` client). Today, starting an Edge node still mounts and runs infrastructure designed for public `Core` relay routers:

| Subsystem Currently Active on Edge | Current Interval / Cost | Target Edge Behavior |
| --- | --- | --- |
| `NATService` (`libplum` UPnP / NAT-PMP) | Background C renewal + 4–8 s RFC1918 stalls | **Done in PR 2 (`4a756ea7`)**: Edge defaults `nat = "none"` across all config frontends. |
| `AutonatService` client (`waku.nim:115-143`) | Probes 3 peers every `30 s` | Do not mount on Edge (`Edge` never needs inbound dialability; adjust `waku_node.nim` Mix sender check so outbound Mix senders do not wait on an AutoNAT verdict). |
| `.withAutonat()` server (`waku_switch.nim:137`) | Answers remote peers' dial-back probes | Do not mount on Edge. |
| `Relay.new()` CircuitRelay v2 **Hop Server** (`waku.nim:147-151, 246`) | Mounted whenever `circuitRelayClient == false`! Advertises `/libp2p/circuit/relay/0.2.0/hop` from phones | Mount **neither** CircuitRelay hop server nor client on Edge by default. |
| `discv5Discovery` via network presets (`networks_config.nim:218`) | Full UDP DHT on `:9000` (`> 400 MB/day` cellular data & 49 min radio-active in 2 h 25 m) | Force `discv5Discovery = false` in `Edge` mode unless explicitly overridden after preset expansion, relying on Peer Exchange + static/DNS bootstrap. |
| `keepAliveLoop` (`node_health_monitor.nim:733-737`) | Pings up to 10 peers every `10 s` + all peers every `2 min` | Disable 10 s random-peer ping loop on Edge; rely on Filter subscription health ping + suspend-inclusive sleep detector. |
| `OnlineMonitor` (`online_monitor.nim:41-69`) | Polls `1.1.1.1:53` every `5 s` whenever `hasConnectedPeers() == false` | Replace 5 s unconditional UDP DNS polling on Edge with backoff / on-demand probe or host `networkChanged` notifications. |

---

## 3. Instant Interface Handoff (`networkChanged`)

- **Problem**: When a phone switches between Wi-Fi and 5G/LTE (or loses and regains signal), existing TCP and QUIC sockets bound to the departed local IP remain half-open in `PeerManager` until application ping timeouts (`30–90 s`) expire.
- **Mechanism**: Expose a lightweight `networkChanged()` / `reconnect()` trigger (driven by Android `ConnectivityManager.NetworkCallback` — already prototyped in [`harness/android/src/org/logosdelivery/pausetest/MainActivity.java`](../harness/android/src/org/logosdelivery/pausetest/MainActivity.java) — and iOS `NWPathMonitor`) that immediately resets existing peer connections, clears transient dial-failure backoff (`LastFailedConnBook` / `NumberFailedConnBook`) caused by the dead interface, re-subscribes Filter peers, and wakes `RecvService` Store backfill.

---

## 4. Low-Power Live-Receive Mode (Android Foreground Service)

For Android applications running an explicit `ForegroundService` (`EdgeService.java`) to receive live background messages without Google FCM:
- Keep at most `2–3` outbound connections to Filter/Store service peers.
- Replace the `30 s` `CLOCK_MONOTONIC` `edgeFilterConnectionLoop` ping with a `180 s` `CLOCK_BOOTTIME` heartbeat (comfortably inside the `300 s` Waku Filter v2 subscription TTL), optionally backed on Linux/Android by a non-waking `CLOCK_BOOTTIME` `timerfd` so pings piggyback on existing OS radio wakes while still catching dead connections immediately upon device wake.
