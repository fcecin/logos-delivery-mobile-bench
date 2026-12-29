# 04 — Baseline Code Audit and Empirical Defects (`46f1c20d` & `233c232a`)

This document catalogs every defect identified on upstream `master` (`46f1c20d1122fcc23d2abc30504b76df62f5f938`) and the initial Edge pause/resume draft (`233c232abc53df08238b72a7836c24ea1dcd5b92`), pairing exact `file:line` root causes with Android 34 KVM packet and timestamp measurements from [`runs/01-pr4968-baseline-android/`](../runs/01-pr4968-baseline-android/).

---

## Defect 1: `OnlineMonitor` Emits 1,440 Outbound UDP DNS Packets/Hour *Because* the Node Disconnected

- **Source Locations**:
  - `logos_delivery/waku/api/edge_pause.nim:20-40` (at `233c232a`)
  - `logos_delivery/waku/node/health_monitor/online_monitor.nim:20-69` (at `46f1c20d`)
  - `logos_delivery/waku/node/health_monitor/node_health_monitor.nim:859-861` (at `46f1c20d`)
- **Mechanism**:
  1. `Waku.pause()` at `233c232a` stops `subscriptionManager` Edge filter loops, calls `switch.abortDials()`, and calls `peerManager.disconnectAllPeers()`, while leaving `NodeHealthMonitor` running under the assumption that `abortDials()` suppresses wire traffic.
  2. `OnlineMonitor.networkConnectivityLoop` wakes every `5 s` and evaluates:
     ```nim
     let peerConnected = not self.peerStore.isNil() and self.peerStore.hasConnectedPeers()
     let online =
       if peerConnected:
         true
       else:
         await checkInternetConnectivity(self.dnsNameServers)
     ```
  3. While connected before `pause()`, `peerConnected == true`, so `OnlineMonitor` emits **0 DNS packets**.
  4. Immediately after `pause()` disconnects all peers, `peerConnected` flips to `false`, activating `checkInternetConnectivity` every `5 s` against `DefaultFallbackServers` (`1.1.1.1:53`, `1.0.0.1:53`), sending both `A` and `AAAA` UDP DNS queries for `one.one.one.one` on raw Chronos UDP sockets completely outside libp2p's `DeliveryDialer`.
- **Empirical Measurement (`runs/01-pr4968-baseline-android/s1a_*`, `s1b_*`)**:
  - `18` outbound UDP DNS packets (`36` bidirectional DNS packets) in every `45.0 s` paused window (`1,440` outbound / `2,880` bidirectional DNS packets per hour), waking the cellular/Wi-Fi radio every 5 seconds.

---

## Defect 2: `DeliveryDialer.connect` / `dial` Completes a Full TCP 3-Way Handshake Before Checking `aborted`

- **Source Locations**:
  - `logos_delivery/waku/node/delivery_dialer.nim:137-162` (at `233c232a`)
  - `logos_delivery/waku/node/peer_manager/peer_manager.nim` (`staticRedialLoopHandle`, 30 s interval)
- **Mechanism**:
  - In `DeliveryDialer.connect` and `DeliveryDialer.dial`, `233c232a` called `procCall Dialer(self).connect(...)` *before* checking `if self.aborted:` (wrapping the already-started future in `finishesBeforeAbort`).
  - Every `30 s`, `PeerManager.staticRedialLoop` stays active during pause and dials the configured `entry-node` (`10.0.2.2:60000`). Because localhost/LAN TCP `SYN -> SYN-ACK -> ACK` completes inside `procCall` before `finishesBeforeAbort` cancels the upgrade 28 ms later, the paused node opens and tears down a real TCP socket on the wire every 30 seconds.
- **Empirical Measurement (`runs/01-pr4968-baseline-android/s1a_pause_no_discv5.pcap`)**:
  - `3` outbound UID `10192` TCP packets (`7` bidirectional TCP frames `SYN`, `SYN-ACK`, `ACK`, `FIN-ACK` to `10.0.2.2:60000`) observed mid-pause at `+30 s`.

---

## Defect 3: `NATService` (`libplum`) Emits UPnP SSDP & NAT-PMP UDP Packets and Stalls RFC1918 Teardown/Resume by 4–8 Seconds

- **Source Locations**:
  - `tools/confutils/cli_args.nim` (`DefaultCLINat = "any"`)
  - `logos_delivery/api/conf/modes.nim` / `logos_delivery_conf_json.nim` (Edge mode did not default `nat = "none"`)
  - `logos_delivery/waku/net/auto_port.nim` / `nim-libp2p` `NATService`
- **Mechanism**:
  1. Edge mode is strictly outbound client-only, yet inherited `nat = "any"`, spawning `libplum` background C port-mapping renewals (UPnP SSDP multicast `239.255.255.250:1900` and NAT-PMP/PCP `10.0.2.2:5351`).
  2. Furthermore, on any RFC1918 interface (`isPrivateMA("10.0.2.16") == true`, which `127.0.0.1` loopback unit tests never trigger because `isPrivateMA("127.0.0.1") == false`!):
     - Stopping `NATService` *after* `disconnectAllPeers()` causes `AutonatService.forgetObserver` -> `peerInfo.update()` -> `PlumMapper.map()`, blocking `pause(0)` for **5.05–5.54 seconds** (`runs/03-rescue-pre-nat-order-android/`).
     - Calling `peerInfo.update()` on `resume()` with `nat = "any"` blocks `resume()` for **4.03–8.41 seconds** (`runs/03-*` and `runs/04-*`).
- **Empirical Measurement**:
  - Baseline `233c232a`: `4–7` outbound UPnP/NAT-PMP UDP packets during the 45 s paused window (`54–60` NAT UDP packets across the run).
  - Final `4a756ea7` (Edge `nat = "none"` default + `NATService` stopped before `disconnectAllPeers()` when explicitly enabled): **`0` NAT UDP packets** across the entire run, and `resume()` duration dropped from **`8,032 ms` -> `4,097 ms` -> `36 ms`**.

---

## Defect 4: `discv5` UDP DHT, `dnsRetryLoop`, Listening Sockets, and Inbound Peer-Store Erasure

- **Source Locations**:
  - `logos_delivery/waku/waku.nim:454-489, 690-702` (`startDnsDiscoveryRetryLoop`, `discv5Discovery`)
  - `logos_delivery/waku/factory/networks_config.nim:218` (`StatusProdConf` sets `discv5Discovery: true`)
  - `logos_delivery/waku/node/peer_manager/peer_manager.nim` (`refreshPeerMetadata`)
- **Mechanism**:
  1. `discv5` binds its own separate UDP socket (`:9000` or ephemeral) untouched by `switch.abortDials()`, continuing DHT random walks and pings throughout pause whenever `discv5` is active (default on `status.prod`, `twn`, `logos.test`).
  2. `startDnsDiscoveryRetryLoop` sleeps `30 s` and queries DNS TXT trees directly via `DnsResolver`, bypassing `DeliveryDialer`.
  3. Because `233c232a` left libp2p transport listeners open during pause, any remote peer dialing the paused Edge node succeeds in opening an inbound connection; `PeerManager.refreshPeerMetadata` then attempts an outbound `WakuMetadataCodec` stream, hits `abortDials()`, and **executes `peerStore.delete(peerId)`**, deleting the service peer from the paused node's `PeerStore`.

---

## Defect 5: `logosdelivery_ctx_pause(0)` Fires `onReply(RET_OK)` 53–99 ms *Before* Disconnecting Peers

- **Source Locations**:
  - `logos_delivery/messaging/api/pause.nim:15-41` (at `233c232a`)
  - `library/logos_delivery_api/messaging_api.nim:35-46` (at `233c232a`)
  - `library/README.md:274-278` (at `233c232a`)
- **Mechanism**:
  - `library/README.md` instructs iOS callers: *"On iOS, call `logosdelivery_ctx_pause` with `disconnectAfterMs = 0` inside `beginBackgroundTask`, and end the task in the reply callback."*
  - Yet `MessagingClient.pause` was synchronous (`Result[void, string]`): it assigned `self.pauseFut = self.pauseAfter(disconnectAfter)` (which started with `await sleepAsync(0)`) and returned `ok()` immediately, discarding any error from `self.waku.pause()`.
  - `logosdelivery_pause` resolved on the same Chronos tick, firing the C `onReply` callback before a single socket closed.
- **Empirical Measurement (`runs/01-pr4968-baseline-android/s1a_pause_no_discv5_events.jsonl`, `s1b_*`)**:
  - `s1a`: `pause` `onReply` fired at `boot_ms = 1,039,903`, `EventDisconnected` fired at `boot_ms = 1,040,002` (**`+99 ms` late**), `ConnectionStatus = Disconnected` at **`+286 ms`**.
  - `s1b`: `pause` `onReply` fired at `boot_ms = 1,169,951`, `EventDisconnected` fired at `boot_ms = 1,170,004` (**`+53 ms` late**).

---

## Defect 6: Upper Layers (`SendService`, `RecvService`, `ReliableChannelManager`, `RlnEvm`, `Persistency`) Left Active or Unflushed

- **Source Locations**:
  - `logos_delivery/messaging/delivery_service/send_service/send_service.nim`
  - `logos_delivery/messaging/delivery_service/recv_service/recv_service.nim`
  - `logos_delivery/channels/reliable_channel.nim` & `scalable_data_sync.nim`
  - `logos_delivery/waku/rln/rln_evm/group_manager.nim`
  - `logos_delivery/waku/persistency/persistency.nim`
- **Mechanism**:
  - `233c232a` paused only `SubscriptionManager` Edge filter loops and `DeliveryDialer` in `Waku`, leaving:
    - `SendService` retry/Store-validation timers and `RateLimitManager` timers ticking;
    - `RecvService` message-pruner and `backfillWorker` loops active (without flushing the `TopicRecordState.Offline` outage timestamp to SQLite before `pause(0)` returned);
    - `ReliableChannel` segment-cleanup loops and `nim-sds` periodic repair/bloom sweeps active (emitting background SDS rebroadcasts and mutating channel state while paused);
    - Built-in `RlnEvm` on-chain Web3 RPC eth-client polling loop active;
    - `Persistency` fire-and-forget `PersistEvent` SQLite worker queues and `peers.db` WAL un-flushed and un-checkpointed when `pause(0)` returned `RET_OK`.

---

## Defect 7: Pre-Existing `master` Mobile Pathologies (Tracked for Phase 2 Train)

1. **Monotonic Sleep-Detector Blindness (`node_health_monitor.nim:660-684`, `chronos/timer.nim:75-97`)**:
   - `keepAliveLoop` compares `Moment.now() - lastTimeExecuted > 3 * randomPeersKeepalive` (`30 s`). Because `Moment.now()` reads `CLOCK_MONOTONIC` (Linux/Android) and `mach_absolute_time()` (macOS/iOS), both clocks halt during hardware SoC suspend, making `keepAliveLoop` blind to physical device sleep.
2. **Always-On Edge Reachability & Polling Bloat (`waku.nim:115-151, 246`, `waku_switch.nim:137`, `node_health_monitor.nim:733-822`)**:
   - `LogosDeliveryMode.Edge` unconditionally mounts `AutonatService` (30 s dial-back probes), `.withAutonat()` server, `Relay.new()` **CircuitRelay v2 hop server** (`/libp2p/circuit/relay/0.2.0/hop` when `circuitRelayClient == false`), `10 s` `keepAliveLoop` pinging up to 10 peers, `5 s` `OnlineMonitor`, and `5 s` `eventLoopMonitorLoop`.
