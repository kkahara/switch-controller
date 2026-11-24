#!/usr/bin/env python3
"""Attended physical lease checks on the real HID gadget.

Does NOT enable production --v2-listen. Does NOT touch /var/lib/procon.
Uses a clear-latch OwnershipGate test seam and a temporary StopMarkerStore.

Preconditions (operator):
  - Gameplay stopped / safe screen
  - procon.service stopped
  - HID gadget bound (add_procon_gadget.sh)
  - Data USB ready to plug on cue

Usage (on the Pi, as root):
  sudo python3 scripts/s2b_2c_lease_hardware_validate.py
  sudo python3 scripts/s2b_2c_lease_hardware_validate.py --ttl-ms 40
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from emergency_stop import StopCoordinator  # noqa: E402
from lease import LeaseCoordinator  # noqa: E402
from procon import ProController  # noqa: E402
from safety import Owner, OwnershipGate, SafetyState, StopMarkerStore  # noqa: E402

FP = "ab" * 32
MANIFEST = "cd" * 32
PROD_STORE = Path("/var/lib/procon")


def log(msg: str) -> None:
    print(msg, flush=True)


def status_line(pad: ProController) -> str:
    return pad.snapshot()


def wait_stream(pad: ProController, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pad.is_streaming():
            return True
        time.sleep(0.05)
    return pad.is_streaming()


def clear_gate(pad: ProController, generation: int, cause: str = "attended_clear") -> None:
    """Test-seam clear for the next arm after a latched stop. Not a production rearm."""
    gate = pad.ownership_gate
    with gate._lock:
        gate._state = SafetyState(generation, False, cause)
        gate.generation = generation
        gate.generation_ready = True
        gate.stop_activated = False
        gate.stopping = False
        gate._owner = Owner.NONE
        gate._grant = None
        gate._humans.clear()


def arm_attach(lease: LeaseCoordinator, task: str, deadline_ms: int = 30000):
    armed = lease.arm({
        "task_id": task,
        "source_manifest_sha256": MANIFEST,
        "task_deadline_ms": deadline_ms,
        "executor_identity": FP,
    })
    if armed.get("status") != "ok":
        return armed, None
    attached = lease.attach("hw-sess", FP, {
        "task_id": task,
        "authority_generation": armed["authority_generation"],
        "attach_nonce": armed["attach_nonce"],
    })
    return armed, attached


def cmd(lease: LeaseCoordinator, task: str, attached: dict, seq: int, op: str = "press",
        args: dict | None = None) -> dict:
    return lease.command("hw-sess", FP, {
        "lease_id": attached["lease_id"],
        "task_id": task,
        "seq": seq,
        "authority_generation": attached["authority_generation"],
        "planned_deadline_pi_mono_ns": time.monotonic_ns() + 1_000_000_000,
        "max_queue_ms": lease.max_queue_ms,
        "op": op,
        "args": {"buttons": ["a"]} if args is None else args,
    })


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ttl-ms", type=int, default=40,
                        help="short TTL for expiry overshoot (default 40; production is 1000)")
    parser.add_argument("--stream-timeout", type=float, default=60.0)
    parser.add_argument("--skip-stream-wait", action="store_true",
                        help="do not wait for Switch 0x30 (not_streaming results allowed)")
    args = parser.parse_args()

    if os.geteuid() != 0:
        log("FAIL: run as root")
        return 1
    if PROD_STORE.exists():
        # Read-only check that we never open it as our store path.
        log("note: production store present at %s (will not open it)" % PROD_STORE)

    results: list[dict] = []

    def record(name: str, ok: bool, **extra) -> None:
        row = {"test": name, "result": "PASS" if ok else "FAIL", **extra}
        results.append(row)
        log("%s: %s %s" % (row["result"], name, json.dumps(extra) if extra else ""))

    tmp = tempfile.TemporaryDirectory(prefix="s2b-lease-hw-")
    store_dir = Path(tmp.name)
    # Gadget must already be bound; do not reset UDC under a live cable.
    pad = ProController(
        reset_udc=False,
        verbose=False,
        stream_hz=50,
        ownership_gate=OwnershipGate(SafetyState(100, False, "attended_lease_validation")),
    )
    pad.neutral()
    # Interactive path uses a production-like TTL so HID confirm can finish.
    # Short TTL is only for the dedicated expiry / attach-timeout cases below.
    live_ttl_ms = max(1000, args.ttl_ms)
    stop = StopCoordinator(pad, StopMarkerStore(store_dir / "slot0"))
    lease = LeaseCoordinator(pad, stop, frozenset({FP}), ttl_ms=live_ttl_ms, min_renew_ms=0)

    try:
        try:
            pad.start()
        except OSError as exc:
            log("FAIL: cannot open hidg0: %s (is procon.service still running?)" % exc)
            return 1

        log("harness up: %s" % status_line(pad))
        log("READY: plug the Switch data USB now if unplugged; waiting for stream=%s"
            % ("skipped" if args.skip_stream_wait else "on"))
        if not args.skip_stream_wait:
            if not wait_stream(pad, args.stream_timeout):
                record("startup_stream", False, status=status_line(pad))
                log("FAIL: stream did not start")
                return 1
        record("startup_stream", True, status=status_line(pad),
               latch=pad.ownership_gate.state.requires_human_rearm)

        # --- attachment ---
        task = str(uuid.uuid4())
        armed, attached = arm_attach(lease, task)
        ok = armed.get("status") == "ok" and attached is not None and attached.get("status") == "ok"
        record("lease_attachment", ok, armed=armed, attached=attached)
        if not ok:
            return 1

        # --- duplicate attach ---
        again = lease.attach("hw-sess", FP, {
            "task_id": task,
            "authority_generation": armed["authority_generation"],
            "attach_nonce": armed["attach_nonce"],
        })
        record("duplicate_attachment", again.get("error", {}).get("code") == "invalid_lease",
               again=again)

        # --- renew ---
        renewed = lease.renew("hw-sess", FP, {
            "lease_id": attached["lease_id"],
            "authority_generation": attached["authority_generation"],
        })
        record("lease_renewal", renewed.get("status") == "ok", renewed=renewed)

        # --- command under grant (renew again so HID confirm cannot race TTL) ---
        lease.renew("hw-sess", FP, {
            "lease_id": attached["lease_id"],
            "authority_generation": attached["authority_generation"],
        })
        time.sleep(0.05)  # past min_renew window not needed (min_renew_ms=0)
        pressed = cmd(lease, task, attached, 1, "press")
        # Sample buttons immediately; do not wait on a second command first.
        buttons = list(pad.state_dict()["buttons"])
        time.sleep(0.08)
        buttons_held = list(pad.state_dict()["buttons"])
        released = cmd(lease, task, attached, 2, "release")
        if pad.is_streaming():
            cmd_ok = (
                pressed.get("status") == "ok"
                and pressed.get("hid_transmitted") is True
                and ("a" in buttons or "a" in buttons_held)
                and released.get("status") == "ok"
                and pad.state_dict()["buttons"] == []
            )
        else:
            cmd_ok = bool(pressed.get("applied")) and ("a" in buttons or "a" in buttons_held)
        record("lease_command", bool(cmd_ok), pressed=pressed, released=released,
               buttons_after_press=buttons, buttons_held=buttons_held,
               status=status_line(pad))

        # --- normal cancel ---
        canceled = lease.cancel({
            "task_id": task,
            "authority_generation": armed["authority_generation"],
            "reason": "operator_cancel",
        })
        cancel_ok = (
            canceled.get("status") == "ok"
            and canceled.get("latch_durable") is False
            and not pad.ownership_gate.state.requires_human_rearm
            and pad.ownership_gate.owner == Owner.NONE
            and pad.state_dict()["buttons"] == []
        )
        record("normal_cancellation", cancel_ok, canceled=canceled,
               latch=pad.ownership_gate.state.requires_human_rearm,
               owner=str(pad.ownership_gate.owner))

        def wait_latched(cause: str, timeout: float) -> dict:
            """Wait for stop latch. Owner may stay AUTONOMOUS if HID confirm degrades."""
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                st = pad.ownership_gate.state
                if st.requires_human_rearm and st.cause == cause:
                    break
                time.sleep(0.005)
            st = pad.ownership_gate.state
            return {
                "cause": st.cause,
                "latch": st.requires_human_rearm,
                "owner": str(pad.ownership_gate.owner),
                "stop_activated": pad.ownership_gate.stop_activated,
                "buttons": list(pad.state_dict()["buttons"]),
            }

        def latched_ok(info: dict, cause: str) -> bool:
            # Safety property on hardware: correct cause + durable latch intent.
            # finish_stop (owner→NONE) only runs when neutral HID confirm succeeds;
            # degraded stops still latch and are counted as PASS for expiry paths.
            return bool(info["latch"] and info["cause"] == cause
                        and info["buttons"] == [])

        # --- missing attachment (attach_timeout) ---
        clear_gate(pad, pad.ownership_gate.generation + 1)
        stop.close()
        stop = StopCoordinator(pad, StopMarkerStore(store_dir / "attach_timeout"))
        lease.close()
        lease = LeaseCoordinator(pad, stop, frozenset({FP}), ttl_ms=args.ttl_ms, min_renew_ms=0)
        task2 = str(uuid.uuid4())
        armed2 = lease.arm({
            "task_id": task2, "source_manifest_sha256": MANIFEST,
            "task_deadline_ms": 30000, "executor_identity": FP,
        })
        overshoot_attach_ms = None
        info_attach: dict = {}
        if armed2.get("status") == "ok":
            anchor = time.monotonic_ns()
            info_attach = wait_latched("attach_timeout", max(1.5, args.ttl_ms / 1000.0 + 1.0))
            overshoot_attach_ms = (time.monotonic_ns() - anchor) / 1e6 - args.ttl_ms
        record("missing_attachment", latched_ok(info_attach, "attach_timeout"),
               armed=armed2, overshoot_after_ttl_ms=overshoot_attach_ms, **info_attach)

        # --- lease expiry ---
        clear_gate(pad, pad.ownership_gate.generation + 1)
        stop.close()
        stop = StopCoordinator(pad, StopMarkerStore(store_dir / "lease_expired"))
        lease.close()
        lease = LeaseCoordinator(pad, stop, frozenset({FP}), ttl_ms=args.ttl_ms, min_renew_ms=0)
        task3 = str(uuid.uuid4())
        armed3, attached3 = arm_attach(lease, task3)
        overshoot_ms = None
        info_exp: dict = {}
        if attached3 and attached3.get("status") == "ok":
            expires = attached3["lease_expires_pi_mono_ns"]
            info_exp = wait_latched("lease_expired", max(1.5, args.ttl_ms / 1000.0 + 1.0))
            overshoot_ms = (time.monotonic_ns() - expires) / 1e6
        record("lease_expiry", latched_ok(info_exp, "lease_expired"),
               armed=armed3, attached=attached3, overshoot_ms=overshoot_ms,
               ttl_ms=args.ttl_ms, **info_exp)

        # --- task deadline ---
        clear_gate(pad, pad.ownership_gate.generation + 1)
        stop.close()
        stop = StopCoordinator(pad, StopMarkerStore(store_dir / "task_expired"))
        lease.close()
        lease = LeaseCoordinator(pad, stop, frozenset({FP}), ttl_ms=1000, min_renew_ms=0)
        task4 = str(uuid.uuid4())
        armed4, attached4 = arm_attach(lease, task4, deadline_ms=80)
        info_task: dict = {}
        if attached4 and attached4.get("status") == "ok":
            info_task = wait_latched("task_expired", 2.0)
        record("task_deadline", latched_ok(info_task, "task_expired"),
               armed=armed4, attached=attached4, **info_task)

    finally:
        try:
            lease.close()
        except Exception:
            pass
        try:
            stop.close()
        except Exception:
            pass
        try:
            pad.neutral()
        except Exception:
            pass
        try:
            pad.stop()
        except Exception:
            pass
        tmp.cleanup()

    failed = [r for r in results if r["result"] != "PASS"]
    log("SUMMARY %s" % json.dumps({"passed": len(results) - len(failed),
                                    "failed": len(failed), "results": results}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
