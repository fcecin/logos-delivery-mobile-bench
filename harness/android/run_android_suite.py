#!/usr/bin/env python3
"""End-to-end Android Emulator (KVM) stress suite for logos-delivery mobile pause/resume.

Tests against a real Android APK (real u0_a* app UID, real Android Doze firewall,
real Cached App Freezer / SIGSTOP, real Wi-Fi toggle, and emulator -tcpdump pcap!).

Scenarios:
  S1: PR #4968 pause(0) teardown-race + 45s wire-silence pcap audit + resume Store backfill
  S2: Real Android Deep Doze (dumpsys deviceidle force-idle) WITHOUT calling pause/resume
  S3: Real Android App Freeze (cmd activity freeze / SIGSTOP 45s) + server disconnect WITHOUT pause
  S4: Real Android Wi-Fi drop/restore (svc wifi disable/enable) recovery latency
  S5: Preset-style Edge config (discv5 default check) wire-traffic audit during pause
"""
import argparse
import base64
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import analyze_pcap

PKG = "org.logosdelivery.pausetest"
TOPIC = "/pauseresume/1/test/proto"
SVC_HTTP = "http://127.0.0.1:18645"
ADB = os.path.expanduser("~/Android/Sdk/platform-tools/adb")


def sh(cmd, check=True, capture=True, timeout=60):
    res = subprocess.run(cmd, shell=isinstance(cmd, str), check=False,
                         stdout=subprocess.PIPE if capture else None,
                         stderr=subprocess.STDOUT if capture else None,
                         text=True, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {cmd}\n{res.stdout}")
    return res


def http_json(path, data=None, timeout=15):
    url = SVC_HTTP + path
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"} if body else {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def adb(*args, check=True, timeout=60):
    return sh([ADB, *args], check=check, timeout=timeout)


def send_cmd(op, arg=None, ms=None, keep=None):
    cmd = ["shell", "am", "broadcast", "-n", f"{PKG}/.ControlReceiver", "-a", f"{PKG}.CMD", "--es", "op", op]
    if arg is not None:
        b64 = base64.b64encode(arg.encode("utf-8")).decode("ascii")
        cmd += ["--es", "arg_b64", b64]
    if ms is not None:
        cmd += ["--el", "ms", str(ms)]
    if keep is not None:
        cmd += ["--ei", "keep", "1" if keep else "0"]
    adb(*cmd)


def pull_events(out_path):
    res = adb("shell", "cat", f"/data/user/0/{PKG}/files/events.jsonl", check=False)
    text = res.stdout if res.returncode == 0 else ""
    with open(out_path, "w") as f:
        f.write(text)
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return events


def clear_events():
    adb("shell", "run-as", PKG, "rm", "-f", "files/events.jsonl", check=False)


def wait_for(pred, timeout=60, poll=0.5, desc="condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = pred()
        if last:
            return last
        time.sleep(poll)
    raise TimeoutError(f"Timed out after {timeout}s waiting for {desc} (last={last})")


def extract_received(events):
    out = []
    for ev in events:
        if ev.get("kind") == "event" and ev.get("name") == "onMessageReceived":
            try:
                p = json.loads(ev["payload"])
            except Exception:
                p = {}
            out.append({
                "wall_ms": ev["wall_ms"],
                "boot_ms": ev["boot_ms"],
                "mono_ms": ev["mono_ms"],
                "source": p.get("source"),
                "msgHash": p.get("messageHash"),
                "raw": p,
            })
    return out


def app_pid():
    r = adb("shell", "pidof", PKG, check=False)
    s = r.stdout.strip()
    return int(s.split()[0]) if s else None


def app_uid():
    r = adb("shell", "dumpsys", "package", PKG)
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith("userId=") or line.startswith("appId="):
            return int(line.split("=")[1].split()[0])
    return None


def wait_peer_count(expected, timeout=30):
    return wait_for(lambda: http_json("/peers")["count"] == expected, timeout=timeout,
                    desc=f"service peer count == {expected}")


def wait_event_match(out_events_path, pred, timeout=60, desc="event"):
    def check():
        evs = pull_events(out_events_path)
        for ev in evs:
            if pred(ev):
                return ev
        return None
    return wait_for(check, timeout=timeout, desc=desc)


def reset_app(apk_path):
    adb("shell", "am", "force-stop", PKG, check=False)
    adb("shell", "pm", "clear", PKG, check=False)
    adb("shell", "dumpsys", "deviceidle", "unforce", check=False)
    adb("shell", "dumpsys", "battery", "reset", check=False)
    adb("shell", "svc", "wifi", "enable", check=False)
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP", check=False)
    adb("shell", "wm", "dismiss-keyguard", check=False)
    time.sleep(1.0)
    adb("shell", "am", "start", "-W", "-n", f"{PKG}/.MainActivity", timeout=90)
    wait_for(lambda: app_pid() is not None, timeout=90, desc="app process launch")
    time.sleep(1.5)


def make_edge_config(svc_info, discv5=False, store_backfill=True, config_style="nested", discv5_boot=None):
    peer_id = svc_info["peerId"]
    tcp_port = svc_info["tcpPort"]
    addr = f"/ip4/10.0.2.2/tcp/{tcp_port}/p2p/{peer_id}"
    if config_style == "nested":
        ov = {
            "cluster-id": 3,
            "num-shards-in-network": 1,
            "entry-node": [addr],
            "storenode": addr,
            "backfill-enabled": store_backfill,
            "local-storage-path": ":memory:",
            "log-level": "DEBUG",
        }
        if discv5 is not None:
            ov["discv5-discovery"] = discv5
        if discv5:
            ov["discv5-udp-port"] = 0
            if discv5_boot:
                ov["entry-node"].append(discv5_boot)
        return json.dumps({"mode": "Edge", "messagingOverrides": ov})
    cfg = {
        "mode": "Edge",
        "cluster-id": 3,
        "num-shards-in-network": 1,
        "shard": [0],
        "entry-node": [addr],
        "storenode": addr,
        "filternode": addr,
        "lightpushnode": addr,
        "backfill-enabled": store_backfill,
        "local-storage-path": ":memory:",
        "log-level": "DEBUG",
    }
    if discv5 is not None:
        cfg["discv5-discovery"] = discv5
    if discv5:
        cfg["discv5-udp-port"] = 0
        if discv5_boot:
            cfg["entry-node"].append(discv5_boot)
    return json.dumps(cfg)


def start_guest_tcpdump(remote_pcap):
    adb("shell", "rm", "-f", remote_pcap, check=False)
    return subprocess.Popen(
        [ADB, "shell", "/system/bin/tcpdump", "-U", "-i", "any", "-w", remote_pcap],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )


def stop_guest_tcpdump(proc, remote_pcap, local_pcap):
    adb("shell", "pkill", "-INT", "tcpdump", check=False)
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    adb("pull", remote_pcap, local_pcap, check=False)


def uid_acct_reset(uid):
    # Clean per-UID packet/byte accounting via netfilter owner match (zero Android OS noise).
    adb("shell", f"iptables -D OUTPUT -m owner --uid-owner {uid} -j LOGOS_ACCT 2>/dev/null || true", check=False)
    adb("shell", "iptables -F LOGOS_ACCT 2>/dev/null || true", check=False)
    adb("shell", "iptables -N LOGOS_ACCT 2>/dev/null || true", check=False)
    adb("shell", "iptables -A LOGOS_ACCT -p udp --dport 53 -j RETURN", check=False)
    adb("shell", "iptables -A LOGOS_ACCT -p tcp --dport 60000 -j RETURN", check=False)
    adb("shell", "iptables -A LOGOS_ACCT -p udp --dport 60001 -j RETURN", check=False)
    adb("shell", "iptables -A LOGOS_ACCT -p udp -j RETURN", check=False)
    adb("shell", "iptables -A LOGOS_ACCT -p tcp -j RETURN", check=False)
    adb("shell", "iptables -A LOGOS_ACCT -j RETURN", check=False)
    adb("shell", f"iptables -I OUTPUT 1 -m owner --uid-owner {uid} -j LOGOS_ACCT", check=False)
    adb("shell", "iptables -Z LOGOS_ACCT", check=False)


def uid_acct_read():
    r = adb("shell", "iptables -L LOGOS_ACCT -v -n -x", check=False)
    out = {"dns_udp_pkts": 0, "svc_tcp_pkts": 0, "svc_quic_pkts": 0, "other_udp_pkts": 0,
           "other_tcp_pkts": 0, "other_pkts": 0, "total_pkts": 0, "total_bytes": 0}
    lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
    # Rules appear in the exact order inserted above (skip 2 header lines)
    keys = ["dns_udp_pkts", "svc_tcp_pkts", "svc_quic_pkts", "other_udp_pkts", "other_tcp_pkts", "other_pkts"]
    for idx, line in enumerate(lines[2:2 + len(keys)]):
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            pkts, b = int(parts[0]), int(parts[1])
            out[keys[idx]] = pkts
            out["total_pkts"] += pkts
            out["total_bytes"] += b
    return out


def run_scenario_s1_pause_resume(svc_info, workdir, pcap_path, label="s1_pause_resume", discv5=False, config_style="nested", discv5_boot=None):
    print(f"\n=== [{label}] pause(0) race + 45s wire-silence pcap + resume Store backfill (discv5={discv5}) ===")
    ev_path = os.path.join(workdir, f"{label}_events.jsonl")
    remote_pcap = f"/data/local/tmp/{label}.pcap"
    local_pcap = os.path.join(workdir, f"{label}.pcap")
    reset_app(None)
    uid = app_uid()
    td = start_guest_tcpdump(remote_pcap)
    cfg = make_edge_config(svc_info, discv5=discv5, config_style=config_style, discv5_boot=discv5_boot)
    send_cmd("create", arg=cfg)
    ev = wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "create", timeout=30, desc="create reply")
    assert ev["ret"] == 0, f"create failed: {ev}"
    send_cmd("start")
    ev = wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "start", timeout=30, desc="start reply")
    assert ev["ret"] == 0, f"start failed: {ev}"
    send_cmd("subscribe", arg=TOPIC)
    ev = wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "subscribe", timeout=30, desc="subscribe reply")
    assert ev["ret"] == 0, f"subscribe failed: {ev}"

    # Wait until service node sees connection and edge filter is healthy
    wait_peer_count(1, timeout=30)
    time.sleep(3.0)

    # Send live pre-pause message
    pre = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-pre"})
    wait_for(lambda: any(m["msgHash"] == pre["msgHash"] for m in extract_received(pull_events(ev_path))),
             timeout=20, desc="live pre-pause message")
    print(f"  [OK] Pre-pause live msg delivered: {pre['msgHash']}")

    # Call pause(0) and measure exact race between onReply and actual disconnect!
    t_pause_host = time.time()
    send_cmd("pause", ms=0)
    pause_reply = wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "pause",
                                   timeout=20, desc="pause reply")
    # Wait for server to observe disconnect (or note if it stays connected)
    t_srv_disc = None
    try:
        wait_peer_count(0, timeout=15)
        t_srv_disc = time.time()
    except TimeoutError:
        print("  [WARN] Service node STILL sees peer connected 15s after pause(0)!")

    # Measure teardown race from app-side events
    evs_after_pause = pull_events(ev_path)
    pause_call_ev = next((e for e in evs_after_pause if e["kind"] == "call" and e["name"] == "pause"), None)
    left_evs = [e for e in evs_after_pause if e["kind"] == "event" and e["name"] == "onConnectionChange"
                and ("EventDisconnected" in e.get("payload", "") or "Left" in e.get("payload", ""))
                and e["boot_ms"] >= (pause_call_ev["boot_ms"] if pause_call_ev else 0)]
    race_delta_ms = None
    if left_evs:
        race_delta_ms = left_evs[0]["boot_ms"] - pause_reply["boot_ms"]
        print(f"  [RACE CHECK] pause onReply boot_ms={pause_reply['boot_ms']}, EventDisconnected boot_ms={left_evs[0]['boot_ms']}, "
              f"delta(Disconnected - onReply) = {race_delta_ms} ms ({'RACE: reply before disconnect!' if race_delta_ms > 0 else 'OK'})")

    # Hold paused for 45s (pcap & UID accounting window starts 3s after pause so teardown packets settle)
    time.sleep(3.0)
    uid_acct_reset(uid)
    t_quiet_start = time.time()
    gap1 = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-gap1"})
    time.sleep(20.0)
    gap2 = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-gap2"})
    time.sleep(25.0)
    t_quiet_end = time.time()
    uid_quiet = uid_acct_read()
    print(f"  [UID {uid} QUIET WINDOW {t_quiet_end - t_quiet_start:.1f}s] {json.dumps(uid_quiet)}")

    # Check if any gap message leaked during pause
    rec_during_pause = extract_received(pull_events(ev_path))
    leaked = [m for m in rec_during_pause if m["msgHash"] in (gap1["msgHash"], gap2["msgHash"])]
    print(f"  [PAUSE CHECK] Messages leaked during pause: {len(leaked)}, service peers: {http_json('/peers')['count']}")

    # Resume and wait for Store backfill (note backfill ArchiveTime ~65s!)
    t_resume_host = time.time()
    send_cmd("resume")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "resume", timeout=30, desc="resume reply")

    def got_both_gaps():
        rec = extract_received(pull_events(ev_path))
        hashes = {m["msgHash"]: m for m in rec}
        if gap1["msgHash"] in hashes and gap2["msgHash"] in hashes:
            return hashes
        return None

    recovered = wait_for(got_both_gaps, timeout=110, poll=1.0, desc="Store backfill of both gap messages")
    t_recovered = time.time() - t_resume_host
    print(f"  [RESUME OK] Both gap messages recovered in {t_recovered:.1f}s "
          f"(sources: {recovered[gap1['msgHash']]['source']}, {recovered[gap2['msgHash']]['source']})")

    # Verify post-resume live delivery
    post = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-post"})
    wait_for(lambda: any(m["msgHash"] == post["msgHash"] for m in extract_received(pull_events(ev_path))),
             timeout=25, desc="post-resume live message")
    print(f"  [OK] Post-resume live msg delivered: {post['msgHash']}")

    # Stop cleanly
    send_cmd("stop")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "stop", timeout=20, desc="stop reply")
    send_cmd("destroy")
    stop_guest_tcpdump(td, remote_pcap, local_pcap)

    # Analyze guest wlan0/any pcap for the paused quiet window
    pkts = analyze_pcap.parse_pcap(local_pcap) if os.path.exists(local_pcap) else []
    pcap_summary = analyze_pcap.summarize(pkts, start_ts=t_quiet_start, end_ts=t_quiet_end,
                                          service_ports=(svc_info["tcpPort"], svc_info["quicPort"]))
    print(f"  [PCAP QUIET WINDOW {t_quiet_end - t_quiet_start:.1f}s] {json.dumps(pcap_summary['counts'])}")
    if pcap_summary["dns_targets"]:
        print(f"    DNS targets: {json.dumps(pcap_summary['dns_targets'])}")
    if pcap_summary["udp_other_top"]:
        print(f"    Other UDP:   {json.dumps(pcap_summary['udp_other_top'])}")

    return {
        "scenario": label,
        "uid": uid,
        "discv5": discv5,
        "pause_reply_ret": pause_reply["ret"],
        "race_disconnected_minus_reply_ms": race_delta_ms,
        "srv_disc_sec": round(t_srv_disc - t_pause_host, 3) if t_srv_disc else None,
        "leaked_during_pause": len(leaked),
        "backfill_sec": round(t_recovered, 2),
        "gap1_source": recovered[gap1["msgHash"]]["source"],
        "gap2_source": recovered[gap2["msgHash"]]["source"],
        "uid_quiet_packets": uid_quiet,
        "pcap_quiet": pcap_summary,
    }


def run_scenario_s2_real_doze_no_pause(svc_info, workdir, pcap_path, config_style="nested"):
    print("\n=== [s2_doze_no_pause] Real Android Deep Doze (dumpsys deviceidle force-idle) WITHOUT pause/resume ===")
    ev_path = os.path.join(workdir, "s2_doze_events.jsonl")
    reset_app(None)
    uid = app_uid()
    print(f"  App UID: {uid} (real non-shell Android app UID)")

    cfg = make_edge_config(svc_info, discv5=False, config_style=config_style)
    send_cmd("create", arg=cfg)
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "create", timeout=30, desc="create")
    send_cmd("start")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "start", timeout=30, desc="start")
    send_cmd("subscribe", arg=TOPIC)
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "subscribe", timeout=30, desc="subscribe")
    wait_peer_count(1, timeout=30)
    time.sleep(3.0)

    pre = http_json("/publish", {"contentTopic": TOPIC, "payload": "s2-pre"})
    wait_for(lambda: any(m["msgHash"] == pre["msgHash"] for m in extract_received(pull_events(ev_path))),
             timeout=20, desc="s2 pre-doze live msg")

    # Send app to background (Home button), unplug battery, force REAL Deep Doze!
    remote_pcap = "/data/local/tmp/s2_doze.pcap"
    local_pcap = os.path.join(workdir, "s2_doze.pcap")
    td = start_guest_tcpdump(remote_pcap)
    adb("shell", "input", "keyevent", "KEYCODE_HOME")
    time.sleep(1.5)
    adb("shell", "dumpsys", "batterystats", "--reset")
    adb("shell", "dumpsys", "battery", "unplug")
    doze_out = adb("shell", "dumpsys", "deviceidle", "force-idle").stdout.strip()
    print(f"  Entered Deep Doze: {doze_out}")

    time.sleep(2.0)
    uid_acct_reset(uid)
    t_doze_start = time.time()
    # Publish gap messages while app is in Deep Doze (and also drop server conn to simulate NAT expiry!)
    gap1 = http_json("/publish", {"contentTopic": TOPIC, "payload": "s2-doze-gap1"})
    time.sleep(25.0)
    http_json("/disconnect_all", {})
    time.sleep(5.0)
    gap2 = http_json("/publish", {"contentTopic": TOPIC, "payload": "s2-doze-gap2"})
    time.sleep(30.0)
    t_doze_end = time.time()
    uid_doze = uid_acct_read()
    print(f"  [UID {uid} DURING DOZE {t_doze_end - t_doze_start:.1f}s] {json.dumps(uid_doze)}")

    rec_in_doze = extract_received(pull_events(ev_path))
    got_in_doze = [m["msgHash"] for m in rec_in_doze if m["msgHash"] in (gap1["msgHash"], gap2["msgHash"])]

    # Exit Doze — DO NOT CALL resume()! Test automatic recovery!
    t_wake = time.time()
    adb("shell", "dumpsys", "deviceidle", "unforce")
    adb("shell", "dumpsys", "battery", "reset")
    adb("shell", "am", "start", "-n", f"{PKG}/.MainActivity")

    recovered_all = False
    rec_sec = None
    sources = {}
    try:
        def check_rec():
            rec = extract_received(pull_events(ev_path))
            hm = {m["msgHash"]: m for m in rec}
            if gap1["msgHash"] in hm and gap2["msgHash"] in hm:
                return hm
            return None
        hm = wait_for(check_rec, timeout=120, poll=1.0, desc="auto recovery after Doze without resume()")
        recovered_all = True
        rec_sec = round(time.time() - t_wake, 2)
        sources = {k: hm[k]["source"] for k in (gap1["msgHash"], gap2["msgHash"])}
        print(f"  [DOZE AUTO-RECOVERY OK] Recovered both msgs in {rec_sec}s without calling resume()! sources={sources}")
    except TimeoutError as e:
        print(f"  [DOZE AUTO-RECOVERY FAILED] {e}")

    stop_guest_tcpdump(td, remote_pcap, local_pcap)
    pkts = analyze_pcap.parse_pcap(local_pcap) if os.path.exists(local_pcap) else []
    pcap_doze = analyze_pcap.summarize(pkts, start_ts=t_doze_start, end_ts=t_doze_end,
                                       service_ports=(svc_info["tcpPort"], svc_info["quicPort"]))
    print(f"  [PCAP DURING DOZE {t_doze_end - t_doze_start:.1f}s] {json.dumps(pcap_doze['counts'])}")

    send_cmd("stop")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "stop", timeout=20, desc="stop")
    send_cmd("destroy")

    return {
        "scenario": "s2_doze_no_pause",
        "uid": uid,
        "delivered_during_doze": len(got_in_doze),
        "auto_recovered_without_resume": recovered_all,
        "auto_recovery_sec": rec_sec,
        "sources": sources,
        "uid_doze_packets": uid_doze,
        "pcap_doze": pcap_doze,
    }


def run_scenario_s3_sigstop_freeze_no_pause(svc_info, workdir, pcap_path, config_style="nested"):
    print("\n=== [s3_freeze_no_pause] Process SIGSTOP freeze (45s) + server drop WITHOUT pause/resume ===")
    ev_path = os.path.join(workdir, "s3_freeze_events.jsonl")
    remote_pcap = "/data/local/tmp/s3_freeze.pcap"
    local_pcap = os.path.join(workdir, "s3_freeze.pcap")
    reset_app(None)
    pid = app_pid()
    uid = app_uid()
    cfg = make_edge_config(svc_info, discv5=False, config_style=config_style)
    send_cmd("create", arg=cfg)
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "create", timeout=30, desc="create")
    send_cmd("start")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "start", timeout=30, desc="start")
    send_cmd("subscribe", arg=TOPIC)
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "subscribe", timeout=30, desc="subscribe")
    wait_peer_count(1, timeout=30)
    time.sleep(3.0)

    pre = http_json("/publish", {"contentTopic": TOPIC, "payload": "s3-pre"})
    wait_for(lambda: any(m["msgHash"] == pre["msgHash"] for m in extract_received(pull_events(ev_path))),
             timeout=20, desc="s3 pre live msg")

    # Freeze app PID via SIGSTOP (simulating Android Cached App Freezer / iOS suspension)
    td = start_guest_tcpdump(remote_pcap)
    adb("shell", "kill", "-STOP", str(pid), check=False)
    time.sleep(1.5)
    uid_acct_reset(uid)
    t_freeze_start = time.time()
    gap1 = http_json("/publish", {"contentTopic": TOPIC, "payload": "s3-freeze-gap1"})
    time.sleep(20.0)
    http_json("/disconnect_all", {})
    gap2 = http_json("/publish", {"contentTopic": TOPIC, "payload": "s3-freeze-gap2"})
    time.sleep(23.0)
    t_freeze_end = time.time()
    uid_freeze = uid_acct_read()
    print(f"  [UID {uid} DURING FREEZE {t_freeze_end - t_freeze_start:.1f}s] {json.dumps(uid_freeze)}")

    # Unfreeze WITHOUT calling resume()
    t_unfreeze = time.time()
    adb("shell", "kill", "-CONT", str(pid), check=False)

    recovered_all = False
    rec_sec = None
    sources = {}
    try:
        def check_rec():
            rec = extract_received(pull_events(ev_path))
            hm = {m["msgHash"]: m for m in rec}
            if gap1["msgHash"] in hm and gap2["msgHash"] in hm:
                return hm
            return None
        hm = wait_for(check_rec, timeout=120, poll=1.0, desc="auto recovery after SIGSTOP without resume()")
        recovered_all = True
        rec_sec = round(time.time() - t_unfreeze, 2)
        sources = {k: hm[k]["source"] for k in (gap1["msgHash"], gap2["msgHash"])}
        print(f"  [FREEZE AUTO-RECOVERY OK] Recovered both msgs in {rec_sec}s! sources={sources}")
    except TimeoutError as e:
        print(f"  [FREEZE AUTO-RECOVERY FAILED] {e}")

    stop_guest_tcpdump(td, remote_pcap, local_pcap)
    pkts = analyze_pcap.parse_pcap(local_pcap) if os.path.exists(local_pcap) else []
    pcap_freeze = analyze_pcap.summarize(pkts, start_ts=t_freeze_start, end_ts=t_freeze_end,
                                         service_ports=(svc_info["tcpPort"], svc_info["quicPort"]))
    print(f"  [PCAP DURING FREEZE {t_freeze_end - t_freeze_start:.1f}s] {json.dumps(pcap_freeze['counts'])}")

    send_cmd("stop")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "stop", timeout=20, desc="stop")
    send_cmd("destroy")

    return {
        "scenario": "s3_freeze_no_pause",
        "uid": uid,
        "auto_recovered_without_resume": recovered_all,
        "auto_recovery_sec": rec_sec,
        "sources": sources,
        "uid_freeze_packets": uid_freeze,
        "pcap_freeze": pcap_freeze,
    }


def run_scenario_s4_keep_receiving_heartbeat(svc_info, workdir, pcap_path, label="s4_keep_receiving_heartbeat",
                                             discv5=True, config_style="nested", discv5_boot=None):
    print(f"\n=== [{label}] pause(0, keepReceiving=true) live rx + 45s idle UID wire-silence + heartbeat + silent upgrade ===")
    ev_path = os.path.join(workdir, f"{label}_events.jsonl")
    remote_pcap = f"/data/local/tmp/{label}.pcap"
    local_pcap = os.path.join(workdir, f"{label}.pcap")
    reset_app(None)
    uid = app_uid()
    td = start_guest_tcpdump(remote_pcap)
    cfg = make_edge_config(svc_info, discv5=discv5, config_style=config_style, discv5_boot=discv5_boot)
    send_cmd("create", arg=cfg)
    ev = wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "create", timeout=30, desc="create reply")
    assert ev["ret"] == 0, f"create failed: {ev}"
    send_cmd("start")
    ev = wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "start", timeout=30, desc="start reply")
    assert ev["ret"] == 0, f"start failed: {ev}"
    send_cmd("subscribe", arg=TOPIC)
    ev = wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "subscribe", timeout=30, desc="subscribe reply")
    assert ev["ret"] == 0, f"subscribe failed: {ev}"

    wait_peer_count(1, timeout=30)
    time.sleep(3.0)

    # 1. Enter pause(0, keepReceiving=True)
    pause_count_before = len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"])
    send_cmd("pause", ms=0, keep=True)
    pause_keep_reply = wait_for(
        lambda: ([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"][pause_count_before]
                 if len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"]) > pause_count_before
                 else None),
        timeout=20, desc="pause(keepReceiving=true) reply"
    )
    peers_during_keep = http_json("/peers")["count"]
    print(f"  [KEEP_RECEIVING] pause ret={pause_keep_reply['ret']}, service peers={peers_during_keep}")

    # 2. Verify live Filter push message arrives immediately while paused with keepReceiving=true
    live_keep = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-live-during-keep"})
    t_pub = time.time()
    live_rec = wait_for(
        lambda: next((m for m in extract_received(pull_events(ev_path)) if m["msgHash"] == live_keep["msgHash"]), None),
        timeout=15, desc="live message while paused with keepReceiving=true"
    )
    live_latency_ms = round((time.time() - t_pub) * 1000.0, 1)
    print(f"  [LIVE RX OK] Delivered in {live_latency_ms} ms (source={live_rec['source']})")

    # 3. 45s idle quiet window between heartbeats (no messages published!)
    time.sleep(3.0)
    uid_acct_reset(uid)
    t_idle_start = time.time()
    time.sleep(45.0)
    t_idle_end = time.time()
    uid_idle = uid_acct_read()
    print(f"  [UID {uid} 45s IDLE BETWEEN HEARTBEATS] {json.dumps(uid_idle)}")

    # 4. Check live delivery after 45s idle window (and optional legacy heartbeat API if compiled)
    hb_before = len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "heartbeat"])
    t_hb0 = time.time()
    send_cmd("heartbeat")
    hb_alive_reply = wait_for(
        lambda: ([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "heartbeat"][hb_before]
                 if len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "heartbeat"]) > hb_before
                 else None),
        timeout=25, desc="heartbeat probe reply"
    )
    has_heartbeat_api = not str(hb_alive_reply.get("payload", "")).startswith("not_compiled")
    hb_alive_ms = round((time.time() - t_hb0) * 1000.0, 1) if has_heartbeat_api else None
    hb_recover_ret = None
    hb_recover_ms = None
    if has_heartbeat_api:
        print(f"  [HEARTBEAT ALIVE] ret={hb_alive_reply['ret']} in {hb_alive_ms} ms")
        http_json("/evict_filter_subs", {})
        hb_before2 = len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "heartbeat"])
        t_hb1 = time.time()
        send_cmd("heartbeat")
        hb_recover_reply = wait_for(
            lambda: ([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "heartbeat"][hb_before2]
                     if len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "heartbeat"]) > hb_before2
                     else None),
            timeout=30, desc="heartbeat 404 resubscribe reply"
        )
        hb_recover_ret = hb_recover_reply["ret"]
        hb_recover_ms = round((time.time() - t_hb1) * 1000.0, 1)
    peers_after_idle = http_json("/peers")["count"]

    post_idle_live_delivered = False
    if peers_after_idle > 0:
        post_idle = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-post-idle"})
        try:
            wait_for(
                lambda: any(m["msgHash"] == post_idle["msgHash"] for m in extract_received(pull_events(ev_path))),
                timeout=15, desc="live message after 45s idle window"
            )
            post_idle_live_delivered = True
        except TimeoutError:
            post_idle_live_delivered = False
    print(f"  [POST-IDLE LIVE RX] peers={peers_after_idle}, delivered={post_idle_live_delivered}")

    # 5. Upgrade pause(0, keepReceiving=true) -> pause(0, keepReceiving=false)
    pause_count_before2 = len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"])
    send_cmd("pause", ms=0, keep=False)
    pause_silent_reply = wait_for(
        lambda: ([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"][pause_count_before2]
                 if len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"]) > pause_count_before2
                 else None),
        timeout=20, desc="pause(keepReceiving=false) upgrade reply"
    )
    time.sleep(1.5)
    peers_after_silent_upgrade = http_json("/peers")["count"]
    silent_gap = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-silent-gap"})
    time.sleep(3.0)
    leaked_after_silent_upgrade = any(
        m["msgHash"] == silent_gap["msgHash"] for m in extract_received(pull_events(ev_path))
    )
    print(f"  [SILENT UPGRADE] pause ret={pause_silent_reply['ret']}, service peers={peers_after_silent_upgrade}, "
          f"leaked={leaked_after_silent_upgrade}")

    # 6. Switch pause(0, keepReceiving=false) -> pause(0, keepReceiving=true) directly
    pause_count_before3 = len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"])
    send_cmd("pause", ms=0, keep=True)
    pause_wake_keep_reply = wait_for(
        lambda: ([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"][pause_count_before3]
                 if len([e for e in pull_events(ev_path) if e["kind"] == "reply" and e["name"] == "pause"]) > pause_count_before3
                 else None),
        timeout=25, desc="pause(keepReceiving=true) wake reply"
    )
    peers_after_wake_to_keep = http_json("/peers")["count"]
    wake_live_delivered = False
    if peers_after_wake_to_keep > 0:
        wake_live = http_json("/publish", {"contentTopic": TOPIC, "payload": f"{label}-after-wake-keep"})
        try:
            wait_for(
                lambda: any(m["msgHash"] == wake_live["msgHash"] for m in extract_received(pull_events(ev_path))),
                timeout=15, desc="live message after silent->keepReceiving wake"
            )
            wake_live_delivered = True
        except TimeoutError:
            wake_live_delivered = False
    print(f"  [SILENT -> KEEP WAKE] pause ret={pause_wake_keep_reply['ret']}, peers={peers_after_wake_to_keep}, "
          f"wake_live_delivered={wake_live_delivered}")

    # 7. Resume and confirm Store backfill of silent_gap
    send_cmd("resume")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "resume", timeout=30, desc="resume reply")
    wait_for(
        lambda: any(m["msgHash"] == silent_gap["msgHash"] for m in extract_received(pull_events(ev_path))),
        timeout=100, poll=1.0, desc="recovery of silent-upgrade gap message"
    )

    send_cmd("stop")
    wait_event_match(ev_path, lambda e: e["kind"] == "reply" and e["name"] == "stop", timeout=20, desc="stop")
    send_cmd("destroy")
    stop_guest_tcpdump(td, remote_pcap, local_pcap)

    return {
        "scenario": label,
        "uid": uid,
        "discv5": discv5,
        "has_heartbeat_api": has_heartbeat_api,
        "pause_keep_ret": pause_keep_reply["ret"],
        "peers_during_keep": peers_during_keep,
        "live_rx_during_keep_ms": live_latency_ms,
        "live_rx_source": live_rec["source"],
        "uid_idle_45s_packets": uid_idle,
        "heartbeat_alive_ret": hb_alive_reply["ret"] if has_heartbeat_api else None,
        "heartbeat_alive_ms": hb_alive_ms,
        "heartbeat_failover_ret": hb_recover_ret,
        "heartbeat_failover_ms": hb_recover_ms,
        "peers_after_idle": peers_after_idle,
        "post_idle_live_delivered": post_idle_live_delivered,
        "silent_upgrade_pause_ret": pause_silent_reply["ret"],
        "peers_after_silent_upgrade": peers_after_silent_upgrade,
        "leaked_after_silent_upgrade": leaked_after_silent_upgrade,
        "wake_to_keep_pause_ret": pause_wake_keep_reply["ret"],
        "peers_after_wake_to_keep": peers_after_wake_to_keep,
        "wake_live_delivered": wake_live_delivered,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", required=True)
    ap.add_argument("--service-bin", required=True)
    ap.add_argument("--pcap", required=True)
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--config-style", choices=["nested", "flat"], default="flat")
    ap.add_argument("--only", default="s1a,s1b,s2,s3", help="Comma-separated scenarios: s1a,s1b,s1c,s2,s3")
    ap.add_argument("--discv5-boot", default=None, help="Optional ENR URI for s1c discv5=True")
    args = ap.parse_args()
    wanted = [x.strip() for x in args.only.split(",") if x.strip()]

    os.makedirs(args.workdir, exist_ok=True)

    # Start local Core service node
    svc_log = open(os.path.join(args.workdir, "service_node.log"), "w")
    svc_proc = subprocess.Popen([args.service_bin, "60000", "60001", "18645", "3"],
                                stdout=svc_log, stderr=subprocess.STDOUT)
    try:
        svc_info = wait_for(lambda: _try_info(), timeout=30, poll=0.5, desc="service node /info")
        print(f"Service node ready: {svc_info}")

        # Install APK (needs root for SIGSTOP, check adb root)
        adb("root", check=False)
        time.sleep(1.0)
        adb("wait-for-device")
        adb("uninstall", PKG, check=False)
        adb("install", "-r", "-g", args.apk)

        results = []
        if "s1a" in wanted:
            results.append(run_scenario_s1_pause_resume(svc_info, args.workdir, args.pcap,
                                                        label="s1a_pause_no_discv5", discv5=False,
                                                        config_style=args.config_style))
        if "s1b" in wanted:
            results.append(run_scenario_s1_pause_resume(svc_info, args.workdir, args.pcap,
                                                        label="s1b_pause_default_discv5", discv5=None,
                                                        config_style=args.config_style))
        if "s1c" in wanted:
            results.append(run_scenario_s1_pause_resume(svc_info, args.workdir, args.pcap,
                                                        label="s1c_pause_discv5_on", discv5=True,
                                                        config_style=args.config_style,
                                                        discv5_boot=args.discv5_boot))
        if "s2" in wanted:
            results.append(run_scenario_s2_real_doze_no_pause(svc_info, args.workdir, args.pcap,
                                                              config_style=args.config_style))
        if "s3" in wanted:
            results.append(run_scenario_s3_sigstop_freeze_no_pause(svc_info, args.workdir, args.pcap,
                                                                   config_style=args.config_style))
        if "s4" in wanted:
            results.append(run_scenario_s4_keep_receiving_heartbeat(svc_info, args.workdir, args.pcap,
                                                                    config_style=args.config_style,
                                                                    discv5_boot=args.discv5_boot))

        report_name = "android_report.json" if args.only == "s1a,s1b,s2,s3" else f"android_report_{'_'.join(wanted)}.json"
        report_path = os.path.join(args.workdir, report_name)
        with open(report_path, "w") as f:
            json.dump(results, f, indent=2)
        print(f"\n=== FINAL ANDROID REPORT written to {report_path} ===")
        print(json.dumps(results, indent=2))
    finally:
        try:
            http_json("/quit", {})
        except Exception:
            pass
        svc_proc.terminate()
        try:
            svc_proc.wait(timeout=5)
        except Exception:
            svc_proc.kill()
        svc_log.close()


def _try_info():
    try:
        return http_json("/info", timeout=2)
    except Exception:
        return None


if __name__ == "__main__":
    main()
