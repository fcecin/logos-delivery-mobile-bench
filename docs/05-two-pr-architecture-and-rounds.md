# 05 — Converged 2-PR Stack Architecture and 10-Round Audit Ledger

This document details the final 2-PR stack ([`patches/0001-*.patch`](../patches/0001-fix-waku-make-transport-stop-RPC-cancel-RLN-and-disc.patch) at `ff32a766` and [`patches/0002-*.patch`](../patches/0002-fix-pause-orchestrate-full-stack-edge-pause-in-Logos.patch) at `4a756ea7`) stacked on `233c232abc53df08238b72a7836c24ea1dcd5b92`, and records every subtle concurrency, memory-management, SQLite WAL, Chronos, `nim-brokers`, `nim-libp2p`, and `nim-sds` failure caught across 10 adversarial audit rounds.

---

## 1. Two-PR Architectural Split

### PR 1 (`ff32a7660ac08d8b5736d0d1a6325f4edfe1540d`, 56 files, `+2,270 / -392` LOC)
**Title**: `fix(waku): make transport stop, RPC cancel, RLN, and discovery restartable`

Fixes lower-layer kernel primitives so `WakuNode`, libp2p `Switch`, protocol clients, discovery workers, on-chain RLN, and SQLite `Persistency` can stop their sockets/timers cleanly without destroying node identity, subscriptions, peer stores, or worker threads, and restart cleanly without FD/memory leaks or port collisions:
1. **`WakuNode.stopTransport()` vs `WakuNode.stop()` (`waku_node.nim`)**:
   - Stops `NATService` *before* `disconnectAllPeers()` (eliminating the 5 s `PlumMapper.map()` RFC1918 timeout during `pause(0)`), aborts and awaits in-flight outbound dials (`waitAbortedDials`), stops Edge filter loops, Kademlia, Rendezvous, StoreResume, metadata/ping handlers, and `Switch` (closing all TCP/QUIC/WS listening and connected sockets and clearing `switch.acceptFuts.setLen(0)`), and pauses `rlnPlugin` without destroying `PeerStore`, `SubscriptionManager` topic maps, or `Persistency`.
   - Shields `node.switch.start()` via `switchStartFut.join()` on external `CancelledError` so `stopTransport()` rolls back cleanly without racing `NATService.setupMappings` (`NilAccessDefect`), and avoids re-registering `AutonatService` status handlers across restarts (`reachabilityObservers.reset()` preserves `AutonatService.handlers`).
2. **Pre-Connect `DeliveryDialer` Abort & Stream Reset on RPC Cancellation**:
   - `DeliveryDialer.connect`, `dial`, and `QuicDialBudget` check `self.aborted` *before* `procCall Dialer(self)` and reset (`noCancel conn.reset()`) any raced `OptimisticStream` instead of waiting 5 s on `close()`.
   - Every Waku RPC client (`waku_filter_v2/client.nim`, `waku_lightpush/client.nim`, `waku_lightpush_legacy/client.nim`, `waku_store/client.nim`, `waku_peer_exchange/client.nim`, `waku_rendezvous/client.nim`, `waku_metadata/protocol.nim`, `waku_node/ping.nim`) re-raises `CancelledError` before `except CatchableError:`, resets stalled streams via `noCancel conn.reset()`, cleans `pingCache` / `connectToNodes` tracking on cancellation, and skips peer-failure backoff when `dialsAborted()` is set.
   - `StoreResume.start()` checks closed storage before entering its loop so `stopWait` never stalls 90 s.
3. **Worker-Thread Shared-Memory Reclamation & Cancellable Discovery (`service_discovery_worker.nim`, `external_service_discovery.nim`, `discv5_peer_discovery.nim`)**:
   - Wraps `BrokerInterface` `raises: []` discovery calls in `.join()` (`startDiscoveryCancellable`) so `cancelAndWait()` interrupts slow discovery starts and rolls back cleanly.
   - Tracks `pluginActive` directly on `ServiceDiscoveryWorker.workerMain` so a cancelled or timed-out `startDiscovery` still invokes `plugin.stop()` once when a slow C `plugin.start()` returns.
   - Calls `releaseThreadDispatcher()` (`teardownBrokerThread()` + `closeThreadDispatcher()`) *without* premature `clearPluginProviders(ctx)`, reclaiming **~7.6 MB/cycle** of `nim-brokers` `createShared` `(ring, slab, pool)` buffers and closing Chronos selector/wake-up FDs.
4. **Restartable On-Chain `RlnEvm` (`rln_evm/group_manager.nim`, `rln_evm.nim`, `relay.nim`)**:
   - Adds `pause()` / `resume()` to `RlnPlugin` and `OnchainGroupManager` (disconnecting Web3 `ethRpc` HTTP/WS sockets and cancelling sync/tx loops while keeping the Merkle tree and membership state intact, clearing `ethRpc` on disconnect, cleaning up on `init` failure, and deduplicating `rlnValidatorRegistered` on remount).
5. **Zero-Broker FIFO `Persistency.flush()` & 3-Column WAL Checkpoint (`persistency.nim`, `backend_thread.nim`, `backend_sqlite.nim`, `waku_peer_storage.nim`)**:
   - Carries `(flushSeq, expectedWrites)` in-band on `PersistEvent` behind a per-job `flushLock` (flushing all open jobs in parallel in `Persistency.flush()`), re-emitting the sentinel every `200 ms` up to `5 s` in case a 256-slot MT ring burst dropped the sentinel.
   - Detects any prior fire-and-forget `applyOps` failure *or* 256-slot MT ring overflow drop (`ev.expectedWrites > receivedWrites`), latching sticky `flushWriteFailed`.
   - Verifies all three columns of `PRAGMA wal_checkpoint(PASSIVE)` (`busy == 0 && (logFrames < 0 || checkpointed >= logFrames)`), and checkpoints `peers.db` via `WakuPeerStorage.checkpoint()`.
   - Calls `waitFor PersistEvent.shutdown(arg.ctx)` before `releaseThreadDispatcher()` and `backend.close()` without `clearProviders(ctx)`, reclaiming **~23.8 MB/job** of shared C heap on `closeJob`.

---

### PR 2 (`4a756ea7e78fbb647b79a4d98817516bdcfb16ae`, 38 files, `+1,971 / -460` LOC)
**Title**: `fix(pause): orchestrate full-stack edge pause in LogosDelivery`

Moves `pause` and `resume` ownership up to the `LogosDelivery` concentrator so all three layers (`ReliableChannelManager -> MessagingClient -> Waku`) drain and resume under a single state machine:
1. **Single-Lock Lifecycle State Machine (`logos_delivery.nim`)**:
   - Deletes `logos_delivery/waku/api/edge_pause.nim` and `logos_delivery/messaging/api/pause.nim`.
   - Serializes `start`, `stop`, `pause`, and `resume` under `lifecycleLock` + `LifecycleState` (`Stopped | Starting | Running | Paused | Stopping`), `stopWaiters`, arrival-ordered `pendingPauseOps` (rejecting superseded transitions with `"could not pause/resume: cancelled"`), `pauseDelayFut` / `pauseDelayGen` (replacing pending timers on shorter delays and upgrading to immediate teardown on `pause(0)`), and `pauseFlushed` (retrying `waku.pauseTransport()` on subsequent `pause(0)` calls if a WAL checkpoint previously failed).
   - Preempts in-flight `activeResumeFut` *before* acquiring `lifecycleLock` on `pause(0)` or `stop()`, distinguishing internal preemption (`activeResumeCancelled = true` -> `err("could not resume: cancelled")`) from external caller cancellation (re-raising `CancelledError`) while rolling transport back to paused inside `defer:`.
   - Hides all internal layer pause helpers from `import logos_delivery` (`export waku except beginPause, pauseTransport, resumeTransport, isEdgePaused, isEdge`, etc.).
2. **Strict Top-Down Drain Order in `executePause`**:
   1. `self.waku.beginPause()` — sets `dialsAborted` synchronously before the first `await`.
   2. `self.reliableChannelManager.markPaused()` — rejects new `createReliableChannel`, `channel.send`, `dispatchRepair`, and `onMessageReceived` synchronously before the first `await`.
   3. `await noCancel self.messagingClient.pauseRecv()` — stops `RecvService` pruner + `backfillWorker`, blocks new `MessageReceivedEvent` emissions, and persists `TopicRecordState.Offline` (`backfillLiveChanged(false)`).
   4. `await noCancel self.reliableChannelManager.pause()` — cancels `cleanupFut` and `nim-sds` periodic sweeps (`cancelSdsTask` `race()` loop) across all channels concurrently and awaits `while self.activeOps > 0: await noCancel self.opsDrained.wait()`, ensuring any `onMessageReceived` already past `sdsHandler.handleIncoming` emits its `ChannelMessageReceivedEvent`s before `SendService` drops listeners.
   5. `await noCancel self.messagingClient.pauseSend()` — safely drops `SendService` `MessageReceivedEvent` / `MessageSeenEvent` listeners (resetting handles before `await dropListener`) and stops retry, Store-validation, and `RateLimitManager` loops.
   6. `await noCancel self.waku.pauseTransport()` — stops Waku metrics server/log loop (preserving `configuredMetricsPort` so `Port(0)` rebinds cleanly), DNS retry, ENR reconcile, PX cache, Mix/RLN, `NodeHealthMonitor`, and `WakuNode.stopTransport()`, refreshes health to `NOT_READY ("Node is paused")`, and flushes/checkpoints `Persistency` + `peers.db`.
3. **Paused Subscription Deferral & Edge Guards**:
   - `RecvService` defers `subscribe`/`unsubscribe` SQLite writes into `pendingSubscriptionChanges` while paused so SQLite stays completely quiescent after `pause(0)` checkpoints, flushing them on `resume` or `stopRecvService` (reloading prior DB records first if `not backfill.started`).
   - `SubscriptionManager` separates `pendingFilterOps` (`doUnsubscribe` / `syncFilterDeltas`) from `state.pending` (`subscribeFilterPeer` additions) so final-topic unsubscribes never self-cancel and `HealthyThreshold` peer replenishment never starves.
   - Tightens `Waku.isEdge()` to reject non-relay nodes mounting server Store, Filter, Lightpush, LegacyLightpush, or PeerExchange protocols.
   - Defaults Edge `nat = "none"` uniformly across CLI, structured `LogosDeliveryConf`, and flat JSON configs while honoring explicit `nat` overrides.

---

## 2. Ten-Round Adversarial Audit Defect Ledger (`R1..R10`)

Every round ran two quarantined cold reviewers (First-Principles Coordinate/Physics Auditor + Adversarial Production SRE & Venom Auditor) over the full `233c232a..HEAD` diff:

| Round | Key Defects Uncovered & Eliminated |
| --- | --- |
| **R1–R3** | Consolidated split `Waku`/`MessagingClient` pause state into `LogosDelivery`; stopped `NATService` before `disconnectAllPeers()` (fixing 5.1 s RFC1918 teardown stall and 8.1 s double-`peerInfo.update()` resume stall); propagated `CancelledError` across discovery and protocol RPC loops; reset raced `OptimisticStream` handles in `DeliveryDialer`. |
| **R4–R6** | Replaced Chronos `joined.withTimeout(10.ms)` in `cancelSdsTask` with `race(FutureBase(joined), FutureBase(tick))` (because `withTimeout` cancels the `.join()` wrapper after 10 ms while leaving the `nim-sds` task running); separated internal `activeResumeCancelled` preemption from external caller `CancelledError` (Chronos `internalChild` propagation); added `Persistency.flush()` FIFO sentinel barrier; shielded `WakuNode.start()` `switch.start().join()` and cleared `switch.acceptFuts.setLen(0)`; prevented `AutonatService` duplicate handler registration across restarts; unified Edge `nat = "none"` default across all 3 config frontends. |
| **R7** | Added `LogosDelivery.pauseFlushed` so retrying `pause(0)` after a blocked WAL checkpoint (or rolling back a cancelled `resume()`) re-runs `waku.pauseTransport()` instead of short-circuiting `ok()`; upgraded `KvBackend.checkpoint()` to inspect all 3 columns of `PRAGMA wal_checkpoint(PASSIVE)` (`busy`, `log`, `checkpointed`) and latched `applyOps` errors on `onPersist`; added closed-DB guard to `StoreResume.start()` (eliminating 90 s shutdown stall); guarded `SubscriptionManager.doUnsubscribe` on `dialsAborted()`. |
| **R8** | Reordered `executePause` to `pauseRecv -> reliableChannelManager.pause -> pauseSend` after proving single-thread `EventBroker.dropListener` in `SendService.stopSendService()` cancels *all* in-flight `MessageReceivedEvent` futures across the shared `BrokerContext`, cutting off `ReliableChannel.onMessageReceived` mid-`unwrapReceivedMessage`; ensured committed post-`handleIncoming` channel deliverables always emit before `endOp()`; serialized `SdsHandler.stop()` on `ingressLock`; moved `pluginActive` stop-on-exit onto `ServiceDiscoveryWorker` thread so cancelled slow `PluginStart` calls still stop the C plugin; flushed deferred `pendingSubscriptionChanges` in `stopRecvService` even when `not backfill.started`; tightened `Waku.isEdge()` against non-relay server Store nodes; plugged transitive `SdsHandler.{pause,resume}` and `RlnEvmGroupManager.paused` exports. |
| **R9** | Removed manual `RequestBroker(mt).clearProvider(ctx)` calls before `teardownBrokerThread()` in `Persistency` (`backend_thread.nim`) and `ServiceDiscoveryWorker` after proving `clearProvider` makes `teardownBrokerThread()` see `retired == 0`, skipping `drainBrokerPollers()` and leaking **~23.8 MB/job** and **~7.6 MB/cycle** of `createShared` C heap (verified by new Linux `/proc/self/statm` RSS & `/proc/self/fd` regression tests); replaced `PersistEvent.dropAllListeners` with `waitFor PersistEvent.shutdown(arg.ctx)`; added `expectedWrites > receivedWrites` ring-overflow detection + 200 ms sentinel retry to `Persistency.flush()`; split `SubscriptionManager.pendingFilterOps` out of `state.pending`. |
| **R10 (Final Clearance)** | Both independent cold critics cleared `233c232a..4a756ea7` (`ff32a766` + `4a756ea7`) with **0 Critical, 0 High, 0 Medium**, `98.0%` irreducible domain physics (`0.0%` scar chains, `0` leaked internal exports), and **Venom Resistance `9.4 / 10`**. |
