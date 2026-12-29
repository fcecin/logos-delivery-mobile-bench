# 03 — iOS Simulator GitHub Actions Harness (`harness/ios/` & `.github/workflows/`)

Because Apple's iOS Simulator runtime (`CoreSimulator`, `UIKit`, `xcrun simctl`, and Mach timebase syscalls) requires macOS + Xcode and cannot run natively on a Linux KVM workstation, all iOS validation was built to execute headlessly on **GitHub Actions hosted macOS runners** via [`.github/workflows/ios-sim-pauseresume.yml`](../.github/workflows/ios-sim-pauseresume.yml).

---

## 1. Architecture on GitHub Actions macOS Runners

A single macOS runner hosts both sides of the test network:
1. **Host Core Service Node (`build/service_node`)**: Compiled natively for macOS (`--mm:orc --threads:on -d:disable_rln`) from [`harness/service_node.nim`](../harness/service_node.nim), listening on `127.0.0.1:60000` (TCP), `127.0.0.1:60001` (QUIC), and `127.0.0.1:18645` (HTTP control API). Because iOS Simulator shares the macOS host kernel network namespace (`lo0` and `en0`), the simulated iPhone dials `127.0.0.1:60000` directly and leaks external DNS probes (`1.1.1.1:53`) over `en0`.
2. **Static `liblogosdelivery.a` + `libtinycbor.a` + `libleopard.a`**:
   - Built for `IOS_SDK=iphonesimulator` matching the runner's native CPU architecture (`SIM_ARCH=$(uname -m)` -> `x86_64` on `macos-15-intel`, `arm64` on `macos-15`).
   - Linked with `-Wl,-force_load,liblogosdelivery.a` into `PauseTest.app/PauseTest` so Nim's `{.exportc.}` C FFI entry points and `NimMain` initializers are retained.
   - Ad-hoc code-signed (`codesign -s - --force PauseTest.app`) and installed into a booted iPhone iOS 18 Simulator via `xcrun simctl install <UDID> PauseTest.app`.
3. **UIKit Application ([`harness/ios/PauseTestApp/main.m`](../harness/ios/PauseTestApp/main.m))**:
   - Runs a real `UIApplicationMain` event loop (`AppDelegate : UIResponder <UIApplicationDelegate>`) with a visible `UIWindow`.
   - Spawns a lightweight POSIX TCP JSON control listener on `127.0.0.1:19191` (`ping`, `clock`, `set_auto_bg`, `create`, `start`, `subscribe`, `pause`, `resume`, `send`, `stop`, `destroy`).
   - Logs every call, callback reply, FFI event, and `UIApplication` lifecycle transition (`didFinishLaunching`, `applicationDidEnterBackground`, `beginBackgroundTask_started`, `endBackgroundTask_called`, `beginBackgroundTask_expired`, `applicationWillEnterForeground`) to `SIMCTL_CHILD_LOGOS_IOS_LOG_PATH` with three clocks:
     - `wall_ms`: `clock_gettime(CLOCK_REALTIME)`
     - `mono_ms`: `mach_absolute_time()` scaled by `mach_timebase_info`
     - `boot_ms`: `mach_continuous_time()` scaled by `mach_timebase_info`
4. **Dual Interface Packet Capture (`lo0` + `en0`)**:
   - [`harness/ios/run_ios_suite.py`](../harness/ios/run_ios_suite.py) runs two `sudo tcpdump -U` processes concurrently on `lo0` (capturing `127.0.0.1:60000` TCP, `:60001` QUIC, and `:9000` `discv5` traffic) and `en0` (capturing external `1.1.1.1:53` `OnlineMonitor` UDP DNS probes and NAT-PMP/SSDP traffic), merging and classifying packets in [`harness/analyze_pcap.py`](../harness/analyze_pcap.py).

---

## 2. Reproducing Real iOS Suspension (`ios_s2_bg_task_suspend`)

Unlike a real physical iPhone — which freezes an app's Mach task shortly after `endBackgroundTask:` — iOS Simulator leaves backgrounded app processes running indefinitely unless frozen explicitly. If a test merely backgrounds an app in Simulator without freezing it after `endBackgroundTask:`, an asynchronous `pauseAfter(0)` bug still finishes 50–100 ms later and produces a **false-green test**.

`run_s2_ios_begin_bg_task_race` in [`harness/ios/run_ios_suite.py`](../harness/ios/run_ios_suite.py) eliminates that false green by enforcing physical iOS suspension semantics:
1. Configures `PauseTest.app` with `set_auto_bg(pause=1, ms=0, resume=1)`, instructing `applicationDidEnterBackground:` to follow `logos-delivery`'s `library/README.md` recipe verbatim:
   ```objc
   bctx->bgTask = [application beginBackgroundTaskWithName:@"LogosPause" expirationHandler:...];
   logosdelivery_ctx_pause(ctx, 0, on_bg_pause_reply, bctx);
   // Inside on_bg_pause_reply:
   dispatch_async(dispatch_get_main_queue(), ^{
       log_record("lifecycle", "endBackgroundTask_called", ret, txt, strlen(txt));
       [bctx->app endBackgroundTask:bctx->bgTask];
   });
   ```
2. Launches Apple's system Settings app (`xcrun simctl launch <UDID> com.apple.Preferences`) to foreground another app and trigger a real UIKit `applicationDidEnterBackground:` transition in `PauseTest.app`.
3. Polls `ios_s2_events.jsonl` at `20 ms` intervals for `endBackgroundTask_called` and **immediately sends `SIGSTOP` (`os.kill(pid, signal.SIGSTOP)`)** to `PauseTest.app`'s host PID.
4. Queries `service_node` `GET /peers` 500 ms later while `PauseTest.app` is frozen in `SIGSTOP`:
   - **On baseline `233c232a`**: `pause(0)` fired `on_bg_pause_reply` before `Waku.pause()` disconnected, so `SIGSTOP` freezes the app with `peers_still_open_when_endBackgroundTask_fired == 1` (live open socket left hanging!).
   - **On fixed `4a756ea7`**: `pause(0)` awaits top-down channel/service drain, socket teardown, and SQLite WAL checkpoint before firing `on_bg_pause_reply`, so `peers_still_open_when_endBackgroundTask_fired == 0`.
5. Publishes `ios-s2-gap1` while frozen, sends `SIGCONT`, re-launches `org.logosdelivery.pausetest` to the foreground (triggering `applicationWillEnterForeground:` -> `logosdelivery_ctx_resume`), and verifies Store backfill delivers `ios-s2-gap1` (`source == "history"`).

---

## 3. GitHub Actions Runner Note: `macos-15` (arm64) vs `macos-15-intel` (x86_64)

During initial CI runs on `fcecin/logos-delivery` (`52358121575` on `2026-12-28T18:27Z` and `52410665990` on `2026-12-28T23:43Z`), targeting `runs-on: macos-15` (Apple Silicon M1 `arm64`) resulted in GitHub Actions aborting the jobs unacquired with:

> `Notice: Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times.`
> `Failure: The job was not acquired by Runner of type hosted even after multiple attempts`

To avoid Apple Silicon hosted queue starvation, [`.github/workflows/ios-sim-pauseresume.yml`](../.github/workflows/ios-sim-pauseresume.yml) defaults to `macos-15-intel` (4-core Intel `x86_64`, macOS 15 Sequoia, Xcode + iOS 18 Simulator SDK preinstalled) while remaining compatible with `macos-15` (`arm64`):
- Auto-detects `SIM_ARCH="$(uname -m)"` (`x86_64` or `arm64`).
- Overrides `IOS_ARCH="$SIM_ARCH"` and `IOS_SIM_DIR="build/ios/iphonesimulator-$SIM_ARCH"`.
- Appends `-DCMAKE_CXX_FLAGS=-mssse3` to `LeopardCmakeFlags` when `SIM_ARCH == "x86_64"` (required because `Leopard-RS` includes `<tmmintrin.h>` `_mm_shuffle_epi8` unconditionally, and `logos-delivery/Makefile`'s `IOS_NIM_PARAMS` omits `-mssse3` because its default `liblogosdelivery-ios-simulator` target assumed `arm64`).

Trigger via GitHub CLI:

```bash
gh workflow run ios-sim-pauseresume.yml \
  -R fcecin/logos-delivery-mobile-bench \
  -f target=fixed \
  -f runner=macos-15-intel
```
