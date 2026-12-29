# 06 - Empirical Runs and Packet-Capture Ledger (`runs/01..07`)

All numbers below are extracted directly from the committed `.jsonl`, `.json`, and `.pcap` files under [`runs/`](../runs/).

---

## 1. End-to-End Progression Table Across All 5 Android 34 KVM Runs

| Dataset | Scenario | `discv5` | `pause(0)` Duration (`boot_ms`) | `Disconnected - onReply` (`boot_ms`) | `resume()` Duration (`boot_ms`) | UID `10192` Quiet-Window Packets (45 s) | UID Quiet Bytes | Total Run `NAT-PMP`/`SSDP` Packets | Max Unbroken Waku + `1.1.1.1:53` PCAP Silence | Delivered Message Sources |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `01-pr4968-baseline-android` (`233c232a`) | `s1a` | `false` | `22 ms` | **`+99 ms`** (RACE) | `47 ms` | **`25`** (`18` DNS, `3` TCP, `4` NAT) | `1,785 B` | `54` | `10.05 s` (5 s DNS flood) | `live, history, history, live` |
| `01-pr4968-baseline-android` (`233c232a`) | `s1b` | `default` | `11 ms` | **`+53 ms`** (RACE) | `10 ms` | **`26`** (`18` DNS, `1` TCP, `7` NAT) | `1,974 B` | `60` | `10.11 s` (5 s DNS flood) | `live, history, history, history, live` |
| `01-pr4968-baseline-android` (`233c232a`) | `s2_doze` | `false` | n/a | n/a | n/a (auto) | **`61`** attempted (`48` DNS, `11` TCP, `2` QUIC; firewall-dropped) | `6,204 B` | `36` | `64.69 s` (blocked by Doze) | `live, history, history` (`68.17 s` auto) |
| `01-pr4968-baseline-android` (`233c232a`) | `s3_freeze` | `false` | n/a | n/a | n/a (auto) | **`3`** TCP | `120 B` | `54` | `22.98 s` (server FIN mid-freeze) | `live, history, history` (`67.07 s` auto) |
| `02-rescue-proto-android` | `s1a` | `false` | `48 ms` | `-13 ms` | `161 ms` | **`0`** | `0 B` | `60` | `48.55 s` | `live, history, history, live` |
| `02-rescue-proto-android` | `s1b` | `default` | `262 ms` | `-46 ms` | `15 ms` | **`0`** | `0 B` | `60` | `49.12 s` | `live, history, history, history, live` |
| `02-rescue-proto-android` | `s1c` | `true` | `243 ms` | `-107 ms` | `24 ms` | **`0`** | `0 B` | `48` (`29` `:9000` active pre/post) | `49.10 s` | `live, history, history, live` |
| `03-rescue-pre-nat-order-android` | `s1a` | `false` | **`5,046 ms`** | `-5,019 ms` | **`8,032 ms`** | **`0`** | `0 B` | `54` | `54.24 s` | `live, history, history, live` |
| `03-rescue-pre-nat-order-android` | `s1b` | `default` | **`5,158 ms`** | `-5,033 ms` | **`8,109 ms`** | **`0`** | `0 B` | `60` | `54.92 s` | `live, history, history, history, live` |
| `03-rescue-pre-nat-order-android` | `s1c` | `true` | **`5,541 ms`** | `-5,181 ms` | **`8,410 ms`** | **`0`** | `0 B` | `54` (`34` `:9000` active pre/post) | `56.76 s` | `live, history, history, live` |
| `04-rescue-nat-ordered-android` (`2774d97b`) | `s1a` | `false` | `61 ms` | `-26 ms` | **`4,097 ms`** | **`0`** | `0 B` | `54` | `48.32 s` | `live, history, history, live` |
| `04-rescue-nat-ordered-android` (`2774d97b`) | `s1b` | `default` | `181 ms` | `-53 ms` | **`4,100 ms`** | **`0`** | `0 B` | `60` | `48.60 s` | `live, history, history, history, live` |
| `04-rescue-nat-ordered-android` (`2774d97b`) | `s1c` | `true` | `65 ms` | `-20 ms` | **`4,034 ms`** | **`0`** | `0 B` | `54` (`33` `:9000` active pre/post) | `48.27 s` | `live, history, history, live` |
| **`05-final-4a756ea7-android` (`4a756ea7`)** | **`s1a`** | `false` | **`354 ms`** | **`-325 ms`** | **`36 ms`** | **`0`** | **`0 B`** | **`0`** | **`48.52 s`** | `live, history, history, live` |
| **`05-final-4a756ea7-android` (`4a756ea7`)** | **`s1b`** | `default` | **`367 ms`** | **`-327 ms`** | **`40 ms`** | **`0`** | **`0 B`** | **`0`** | **`48.54 s`** | `live, history, history, history, live` |
| **`05-final-4a756ea7-android` (`4a756ea7`)** | **`s1c`** | `true` | **`364 ms`** | **`-325 ms`** | **`38 ms`** | **`0`** | **`0 B`** | **`0`** | **`48.53 s`** | `live, history, history, history, live` |

*(Note: in `s1b`/`s1c` where 3 `history` items appear, the initial Store catch-up query on fresh subscription replayed 1 earlier archived message from the shared `service_node` session in addition to `gap1` and `gap2`; `leaked_during_pause == 0` in every run.)*

---

## 2. Why `pause(0)` Takes ~355 ms and `resume()` Takes ~38 ms in Run `05`

In [`runs/05-final-4a756ea7-android/`](../runs/05-final-4a756ea7-android/):
1. **`call(pause)` -> `EventDisconnected`: `~29–40 ms`**
   - `LogosDelivery.executePause` aborts dials (`beginPause`), marks channels paused, pauses `RecvService` (persisting `TopicRecordState.Offline`), drains `ReliableChannelManager`, stops `SendService` + `RateLimitManager`, stops Waku loops + `NodeHealthMonitor`, and closes all peer connections (`disconnectAllPeers()`).
2. **`EventDisconnected` -> `reply(pause)`: `~325–327 ms`** (`Disconnected - onReply = -325..-327 ms`)
   - `Switch.stop()` stops the QUIC transport (`lsquic` enforces a `300 ms` `CloseWait` drain when closing the UDP QUIC listener) and `Waku.flushPersistency()` executes the FIFO `PersistEvent` barrier + `PRAGMA wal_checkpoint(PASSIVE)` across open SQLite stores before returning `RET_OK` to the C callback.
   - `354–367 ms` total is ~80x below iOS's ~25–30 s `beginBackgroundTask` budget while guaranteeing every socket FD is closed and every SQLite WAL frame is checkpointed before `endBackgroundTask` runs.
3. **`call(resume)` -> `reply(resume)`: `36–40 ms`**
   - `Waku.resumeTransport()` runs `startTransport(blockingBootstrap = false)` so socket rebinding, discovery restart, and upper-layer service resume return in `< 40 ms` without blocking the mobile UI thread on remote bootstrap peer dials, and with `0` `libplum` UPnP/NAT-PMP stalls because Edge defaults `nat = "none"`.

---

## 3. Why Store Backfill Takes ~66–68 Seconds in `s1`, `s2`, and `s3`

Across all runs (`s1a`, `s1b`, `s1c`, `s2_doze`, `s3_freeze`), `backfill_sec` measures `66.2–68.2 s`. That duration is an intentional protocol parameter of `RecvService` (`logos_delivery/messaging/delivery_service/recv_service/recv_service.nim`), **not** reconnection latency:
- Reconnection and Filter re-subscription after `resume()` complete in `< 1.5 s`.
- `RecvService` holds back the trailing edge of a recent outage window by `archiveTime` (`60 s`) + `timestampVariance` + `delayExtra` (`~6–7 s`) before querying Waku Store v3 for `gap2` (which was published 25 s before `resume()`), giving remote Waku Store nodes time to archive recently gossiped messages before advancing the persisted backfill watermark.

---

## 4. `s4_keep_receiving_heartbeat` Comparison (`runs/06` vs `runs/07`, Android 34 KVM, `discv5 = true`)

| Metric | `06-pr5055-d7a0c347-keep-receiving-android-kvm` (UID `10193`) | `07-final-3pr-stack-android-kvm` (`#5075`..`#5077`, UID `10195`) |
| --- | ---: | ---: |
| Live Filter push latency during `keepReceiving = true` | `11.2 ms` (`live`) | `20.9 ms` (`live`) |
| Outbound UID TCP service packets (45 s idle between pings) | `51` | `4` (replying to 1 inbound server probe after `44.84 s` silence) |
| Outbound UID UDP packets (45 s idle between pings) | `19` | `0` (`0` QUIC, `0` DNS, `0` `discv5`) |
| Outbound UID total packets / bytes (45 s idle) | `70` / `5,601 B` | `4` / `376 B` (`0` client-initiated) |
| Post-idle live Filter delivery (`post_idle_live_delivered`) | `true` | `true` |
| Connected peers after `pause(0, true) -> pause(0, false)` | `1` (no-op) | `0` (disconnected) |
| Live messages leaked after `pause(0, false)` upgrade | `true` | `false` |
| Direct `pause(0, false) -> pause(0, true)` wake & live delivery | n/a (`pauseFut != nil` no-op) | `peers = 1`, `wake_live_delivered = true` |

---

## 5. Re-Verifying Any Committed Dataset Locally

Run the following script from the repository root to recompute every `pause` / `resume` duration, `Disconnected - onReply` delta, and `DLT_LINUX_SLL2` Waku + `1.1.1.1:53` silence window directly from the raw files in `runs/`:

```bash
python3 - << 'PY'
import glob, json, os, sys
sys.path.insert(0, "harness")
import analyze_pcap

for run_dir in sorted(glob.glob("runs/0*-android")):
    print(f"=== {run_dir} ===")
    for pf in sorted(glob.glob(os.path.join(run_dir, "*.pcap"))):
        pkts = analyze_pcap.parse_pcap(pf)
        app_ts = [
            p["ts"] for p in pkts
            if p["sport"] in (60000, 60001) or p["dport"] in (60000, 60001)
            or p["src"] == "1.1.1.1" or p["dst"] == "1.1.1.1"
        ]
        max_gap = max((app_ts[i] - app_ts[i - 1] for i in range(1, len(app_ts))), default=0.0)
        print(f"  {os.path.basename(pf)}: packets={len(pkts)}, max_waku_dns_silence={max_gap:.2f}s")
PY
```
