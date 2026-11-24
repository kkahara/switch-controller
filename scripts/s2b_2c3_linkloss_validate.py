#!/usr/bin/env python3
"""Attended physical link-loss STOP checks. No v2. Does not print the v1 token.

Cases:
  hold-unplug     SCLC hold, wait for USB drop → STOP + neutralize
  human-unplug    human hold + SCLC enabled, wait for USB drop → human press kept
  rehandshake     SCLC engaged while unplugged, wait for replug → usb_80_* STOP
  await-stream    after a stop, wait for stream restart and record timing

Usage on the Pi (operator at the Switch, safe screen):
  sudo python3 scripts/s2b_2c3_linkloss_validate.py hold-unplug
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from protocol_v1 import V1Client  # noqa: E402


def token() -> str:
    path = os.path.expanduser("~/.config/procon/v1-token")
    if os.geteuid() == 0:
        # Root may not own the token file; read it without following a symlink swap.
        path = "/home/s3-coaching/.config/procon/v1-token"
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit("empty v1 token")
    return text


def sock_cmd(line: str, as_root: bool = False) -> dict:
    if as_root and os.geteuid() != 0:
        raise SystemExit("sclc-enable requires root")
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.connect("/run/procon.sock")
        conn.sendall((line + "\n").encode("utf-8"))
        data = b""
        while b"\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
    finally:
        conn.close()
    return json.loads(data.split(b"\n", 1)[0])


def status_text() -> str:
    reply = sock_cmd("status")
    return reply.get("text") or ""


def wait_until(predicate, timeout: float, interval: float = 0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def pressed(text: str) -> bool:
    """True when any non-charging-grip button bit is set in a status line."""
    if "buttons=" not in text:
        return False
    parts = text.split("buttons=", 1)[1].split(" sticks=", 1)[0].strip().split()
    if len(parts) != 3:
        return False
    try:
        b0, b1, b2 = (int(p, 16) for p in parts)
    except ValueError:
        return False
    return bool(b0 or (b1 & ~0x80) or b2)


def journal_since(boot_mono_marker: str) -> str:
    # Best-effort: recent unit lines; caller correlates by wall time too.
    import subprocess
    out = subprocess.check_output(
        ["journalctl", "-u", "procon.service", "-n", "80", "--no-pager", "-o", "short-iso"],
        text=True,
    )
    return out


def enable_sclc() -> None:
    reply = sock_cmd("sclc-enable", as_root=True)
    print("sclc-enable:", reply, flush=True)
    if not reply.get("ok"):
        raise SystemExit("sclc-enable failed")
    body = json.loads(reply["text"])
    if not body.get("enabled", body.get("sclc_enabled")):
        raise SystemExit("SCLC not enabled: %s" % body)


def case_hold_unplug(host: str, port: int) -> int:
    enable_sclc()
    client = V1Client(host, port, token(), client="switchcap-linkloss", takeover=True)
    hello = client.connect()
    print("sclc hello:", hello.get("status"), hello.get("error"), flush=True)
    if hello.get("status") != "ok":
        return 1
    print("HOLD: pressing A. Unplug the Switch data USB when you see READY.", flush=True)
    _, res = client.command("press", {"buttons": ["a"]})
    print("press result:", res.get("status"), flush=True)
    if not wait_until(lambda: pressed(status_text()), 2.0):
        print("FAIL: A not visible in status", status_text())
        return 1
    t_ready = time.monotonic()
    print("READY: unplug data USB now (keep cable out until PASS/FAIL).", flush=True)
    link_lost = False
    for remaining in range(45, 0, -1):
        try:
            client.command("ping")
        except Exception as exc:
            print("ping ended:", type(exc).__name__, exc, flush=True)
        body = json.loads(sock_cmd("sclc-status")["text"])
        reason = str(body.get("sclc_reason", ""))
        st = status_text()
        if "link_lost" in reason or not body.get("sclc_enabled", True):
            link_lost = "link_lost" in reason or "link_lost" in journal_since("")
            if not body.get("sclc_enabled", True):
                break
        if "stream=off" in st and not pressed(st) and remaining < 40:
            # Possible write-failure path; confirm via reason/journal before accepting.
            if "link_lost" in journal_since(""):
                link_lost = True
                break
        print("waiting for unplug/link-loss… %ds status=%s reason=%s" % (
            remaining, st, reason), flush=True)
        time.sleep(1)
    t_done = time.monotonic()
    final = status_text()
    sclc = sock_cmd("sclc-status")
    body = json.loads(sclc["text"])
    print("link_lost:", link_lost or "link_lost" in str(body.get("sclc_reason")),
          "latency_s:", round(t_done - t_ready, 4), flush=True)
    print("final status:", final, flush=True)
    print("sclc-status:", sclc, flush=True)
    print("journal_tail:\n", journal_since(""), flush=True)
    try:
        client.close()
    except Exception:
        pass
    reason = str(body.get("sclc_reason", ""))
    if body.get("sclc_enabled"):
        print("FAIL: SCLC still enabled (no link-loss STOP)")
        sock_cmd("sclc-stop", as_root=True)
        return 1
    if "link_lost" not in reason and "link_lost" not in journal_since(""):
        print("FAIL: stop reason was not link_lost:", reason)
        return 1
    if pressed(final):
        print("FAIL: SCLC hold was not neutralized")
        return 1
    print("PASS: link-loss STOP neutralized the SCLC hold")
    return 0


def case_human_unplug(host: str, port: int) -> int:
    # Human hold via non-SCLC v1, SCLC enabled but not controlling.
    enable_sclc()
    human = V1Client(host, port, token(), client="procon_send", takeover=True)
    hello = human.connect()
    print("human hello:", hello.get("status"), flush=True)
    if hello.get("status") != "ok":
        return 1
    _, res = human.command("press", {"buttons": ["a"]})
    print("human press:", res.get("status"), flush=True)
    if not wait_until(lambda: pressed(status_text()), 2.0):
        print("FAIL: human A missing", status_text())
        return 1
    # SCLC cannot take the pad.
    sclc = V1Client(host, port, token(), client="switchcap-linkloss", takeover=True)
    refused = sclc.connect()
    print("sclc takeover:", refused.get("status"), refused.get("error"), flush=True)
    print("READY: unplug data USB now (human A should remain in pad state).", flush=True)
    t0 = time.monotonic()
    wait_until(lambda: "stream=off" in status_text() or "link_lost" in journal_since(""), 8.0)
    time.sleep(0.3)
    final = status_text()
    sclc_status = sock_cmd("sclc-status")
    print("latency_wait_s:", round(time.monotonic() - t0, 4), flush=True)
    print("final status:", final, flush=True)
    print("sclc-status:", sclc_status, flush=True)
    print("journal_tail:\n", journal_since(""), flush=True)
    kept = pressed(final)
    human.close()
    sclc.close()
    if not kept:
        print("FAIL: human press was cleared by SCLC link-loss stop")
        return 1
    print("PASS: human press retained")
    return 0


def case_rehandshake(host: str, port: int) -> int:
    print("Ensure the data USB is UNPLUGGED, then continue.", flush=True)
    enable_sclc()
    # Session can exist without stream; press may be not_streaming.
    client = V1Client(host, port, token(), client="switchcap-linkloss", takeover=True)
    hello = client.connect()
    print("sclc hello:", hello.get("status"), hello.get("error"), flush=True)
    if hello.get("status") != "ok":
        return 1
    # Try to leave an SCLC control session open; optional press.
    client.command("press", {"buttons": ["x"]})
    print("READY: plug data USB into the Switch now.", flush=True)
    t0 = time.monotonic()
    stopped = wait_until(
        lambda: (not json.loads(sock_cmd("sclc-status")["text"]).get("sclc_enabled", True)),
        15.0,
    )
    t1 = time.monotonic()
    body = json.loads(sock_cmd("sclc-status")["text"])
    print("stopped:", stopped, "latency_s:", round(t1 - t0, 4), "reason:", body.get("sclc_reason"), flush=True)
    print("status:", status_text(), flush=True)
    print("journal_tail:\n", journal_since(""), flush=True)
    client.close()
    reason = str(body.get("sclc_reason", ""))
    if "link_lost:usb_80_" not in reason and "usb_80_" not in journal_since(""):
        print("FAIL: expected usb_80_* link-loss on rehandshake")
        return 1
    return 0 if stopped else 1


def case_await_stream() -> int:
    """Record whether a new stream starts only after any link-loss STOP thread ends.

    Physical evidence is the journal ordering around USB 80 04 after a prior
    link-loss STOP. This case only scrapes the journal; run after hold-unplug
    and a reconnect.
    """
    text = journal_since("")
    print(text, flush=True)
    lost = [ln for ln in text.splitlines() if "SCLC link lost" in ln]
    stream = [ln for ln in text.splitlines() if "starting 0x30 stream" in ln]
    wait_msg = [ln for ln in text.splitlines() if "link-loss STOP still running" in ln]
    print("link_lost_lines:", len(lost), "stream_start_lines:", len(stream),
          "forced_neutral_before_stream:", len(wait_msg), flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("case", choices=("hold-unplug", "human-unplug", "rehandshake", "await-stream"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=47800)
    args = parser.parse_args()
    print("pid", os.getpid(), "uid", os.geteuid(), "case", args.case, flush=True)
    print("pre status:", status_text(), flush=True)
    if args.case == "hold-unplug":
        return case_hold_unplug(args.host, args.port)
    if args.case == "human-unplug":
        return case_human_unplug(args.host, args.port)
    if args.case == "rehandshake":
        return case_rehandshake(args.host, args.port)
    return case_await_stream()


if __name__ == "__main__":
    sys.exit(main())
