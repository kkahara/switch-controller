"""Local lease, ordinary cancellation, and expiry. No HID gadget or rearm."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import uuid

from emergency_stop import StopCoordinator
from lease import LeaseCoordinator
from procon import ProController, initialize_safety_state
from safety import (MutationSource, Owner, OwnershipDenied, OwnershipGate,
                    SafetyState, StopMarkerStore)


def _neutral_pad(latched: bool = False) -> ProController:
    pad = ProController(verbose=False, reset_udc=False, stream_hz=50,
                        ownership_gate=OwnershipGate(
                            SafetyState(3, latched, "test_only" if not latched else "stop")))
    pad.neutral()
    return pad


class LeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.pad = _neutral_pad()
        self.fp = "ab" * 32
        self.task = str(uuid.uuid4())
        self.manifest = "cd" * 32
        self.stop = StopCoordinator(self.pad, StopMarkerStore(self.tmp.name))
        self.lease = LeaseCoordinator(
            self.pad, self.stop, frozenset({self.fp}), min_renew_ms=0)

    def tearDown(self) -> None:
        self.lease.close()
        self.stop.close()
        self.pad.stop()
        self.tmp.cleanup()

    def arm_message(self, deadline: int = 30000) -> dict:
        return {"task_id": self.task, "source_manifest_sha256": self.manifest,
                "task_deadline_ms": deadline, "executor_identity": self.fp}

    def session(self, deadline: int = 30000):
        armed = self.lease.arm(self.arm_message(deadline))
        self.assertEqual(armed["status"], "ok", armed)
        attached = self.lease.attach("sess", self.fp, {
            "task_id": self.task, "authority_generation": armed["authority_generation"],
            "attach_nonce": armed["attach_nonce"]})
        self.assertEqual(attached["status"], "ok", attached)
        return armed, attached

    def command(self, attached: dict, seq: int, op: str = "press", args: dict | None = None,
                planned: int | None = None) -> dict:
        return self.lease.command("sess", self.fp, {
            "lease_id": attached["lease_id"], "task_id": self.task, "seq": seq,
            "authority_generation": attached["authority_generation"],
            "planned_deadline_pi_mono_ns": planned if planned is not None else time.monotonic_ns() + 1_000_000_000,
            "max_queue_ms": self.lease.max_queue_ms, "op": op,
            "args": {"buttons": ["a"]} if args is None else args})

    def test_daemon_startup_cannot_arm(self) -> None:
        pad = ProController(verbose=False, reset_udc=False)
        initialize_safety_state(pad, StopMarkerStore(self.tmp.name))
        lease = LeaseCoordinator(pad, self.stop, frozenset({self.fp}))
        try:
            result = lease.arm(self.arm_message())
            self.assertEqual(result["error"]["code"], "rearm_required")
            self.assertEqual(pad.ownership_gate.owner, Owner.NONE)
        finally:
            lease.close()

    def test_arm_requires_clear_latch_neutral_and_no_human(self) -> None:
        self.pad.ownership_gate._state = SafetyState(3, True, "stop")
        self.assertEqual(self.lease.arm(self.arm_message())["error"]["code"], "rearm_required")
        self.pad.ownership_gate._state = SafetyState(3, False, "test_only")
        self.pad.press("a")
        self.assertEqual(self.lease.arm(self.arm_message())["error"]["code"], "bad_args")
        self.pad.neutral()
        self.assertTrue(self.pad.ownership_gate.claim_human("v1"))
        self.assertEqual(self.lease.arm(self.arm_message())["error"]["code"], "busy")
        self.pad.ownership_gate.release_human("v1")
        self.assertEqual(self.lease.arm({"task_id": "nope"})["error"]["code"], "bad_args")

    def test_attach_is_single_use_and_blocks_other_sources(self) -> None:
        armed, attached = self.session()
        again = self.lease.attach("sess", self.fp, {
            "task_id": self.task, "authority_generation": armed["authority_generation"],
            "attach_nonce": armed["attach_nonce"]})
        self.assertEqual(again["error"]["code"], "invalid_lease")
        wrong = self.lease.renew("other", "ff" * 32, {
            "lease_id": attached["lease_id"], "authority_generation": armed["authority_generation"]})
        self.assertEqual(wrong["error"]["code"], "invalid_lease")
        with self.pad.ownership_gate.source(MutationSource.V1):
            with self.assertRaises(OwnershipDenied):
                self.pad.press("a")
        self.assertEqual(self.lease.arm(self.arm_message())["error"]["code"], "busy")

    def test_command_applies_under_grant_and_rejects_tap_and_long_motion(self) -> None:
        self.pad._write_device = lambda report, trace=False: True
        self.pad._start_threads()
        self.pad._stream.set()
        _armed, attached = self.session()
        pressed = self.command(attached, 1)
        self.assertEqual(pressed["status"], "ok", pressed)
        self.assertIn("a", self.pad.state_dict()["buttons"])
        released = self.command(attached, 2, "release")
        self.assertEqual(released["status"], "ok", released)
        self.assertEqual(self.pad.state_dict()["buttons"], [])
        rejected = self.command(attached, 3, "tap", {"button": "a", "hold_ms": 80})
        self.assertEqual(rejected["error"]["code"], "unknown_op")
        long_motion = self.command(attached, 3, "rotate_pitch", {"delta_deg": 10, "duration_ms": 300})
        self.assertEqual(long_motion["error"]["code"], "bad_args")
        self.assertEqual(self.command(attached, 3, "press")["status"], "ok")

    def test_cancel_neutralizes_without_latch_and_restores_human_control(self) -> None:
        self.pad._write_device = lambda report, trace=False: True
        self.pad._start_threads()
        self.pad._stream.set()
        armed, attached = self.session()
        self.assertEqual(self.command(attached, 1)["status"], "ok")
        result = self.lease.cancel({
            "task_id": self.task, "authority_generation": armed["authority_generation"],
            "reason": "operator_cancel"})
        self.assertEqual(result["status"], "ok", result)
        self.assertFalse(result["latch_durable"])
        self.assertFalse(self.pad.ownership_gate.state.requires_human_rearm)
        self.assertEqual(self.pad.ownership_gate.owner, Owner.NONE)
        self.assertEqual(self.pad.state_dict()["buttons"], [])
        self.assertEqual(self.pad.state_dict()["imu_pitch_deg"], 0)
        self.pad.press("b")
        self.assertIn("b", self.pad.state_dict()["buttons"])
        stale = self.command(attached, 2)
        self.assertEqual(stale["error"]["code"], "invalid_lease")

    def test_queued_command_does_not_run_after_cancel_or_expiry(self) -> None:
        _armed, attached = self.session()
        self.lease.hold_before_run.clear()
        outcome: dict = {}

        def run() -> None:
            outcome.update(self.command(attached, 1))

        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(self.lease.command_entered.wait(1))
        self.lease._fail_closed("lease_expired")
        self.lease.hold_before_run.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertNotEqual(outcome.get("status"), "ok")
        self.assertEqual(self.pad.state_dict()["buttons"], [])
        self.assertTrue(self.pad.ownership_gate.state.requires_human_rearm)
        self.assertEqual(self.lease.arm(self.arm_message())["error"]["code"], "rearm_required")

    def test_queue_deadline_drops_the_command(self) -> None:
        _armed, attached = self.session()
        self.lease.hold_before_run.clear()
        outcome: dict = {}
        worker = threading.Thread(target=lambda: outcome.update(self.command(attached, 1)))
        worker.start()
        self.assertTrue(self.lease.command_entered.wait(1))
        time.sleep(0.12)
        self.lease.hold_before_run.set()
        worker.join(2)
        self.assertEqual(outcome["error"]["code"], "queue_deadline")
        self.assertEqual(self.pad.state_dict()["buttons"], [])
        self.assertFalse(self.pad.ownership_gate.state.requires_human_rearm)

    def test_renew_stops_at_task_deadline_and_is_rate_limited(self) -> None:
        pad = _neutral_pad()
        stop = StopCoordinator(pad, StopMarkerStore(self.tmp.name))
        lease = LeaseCoordinator(pad, stop, frozenset({self.fp}), ttl_ms=1000, min_renew_ms=200)
        try:
            started = time.monotonic_ns()
            armed = lease.arm(self.arm_message(300))
            self.assertEqual(armed["status"], "ok", armed)
            attached = lease.attach("sess", self.fp, {
                "task_id": self.task, "authority_generation": armed["authority_generation"],
                "attach_nonce": armed["attach_nonce"]})
            self.assertEqual(attached["status"], "ok", attached)
            self.assertEqual(attached["lease_expires_pi_mono_ns"], lease._active.task_deadline_ns)
            self.assertLess(attached["lease_expires_pi_mono_ns"] - started, 500_000_000)
            renewed = lease.renew("sess", self.fp, {
                "lease_id": attached["lease_id"], "authority_generation": armed["authority_generation"]})
            self.assertEqual(renewed["status"], "ok", renewed)
            self.assertLessEqual(renewed["lease_expires_pi_mono_ns"], lease._active.task_deadline_ns)
            limited = lease.renew("sess", self.fp, {
                "lease_id": attached["lease_id"], "authority_generation": armed["authority_generation"]})
            self.assertEqual(limited["error"]["code"], "bad_args")
        finally:
            lease.close()
            stop.close()
            pad.stop()

    def test_expiry_and_attach_timeout_latch(self) -> None:
        samples = []
        for cause, attach in (("lease_expired", True), ("attach_timeout", False)):
            pad = _neutral_pad()
            pad._write_device = lambda report, trace=False: True
            pad._start_threads()
            pad._stream.set()
            directory = tempfile.TemporaryDirectory()
            stop = StopCoordinator(pad, StopMarkerStore(directory.name))
            lease = LeaseCoordinator(pad, stop, frozenset({self.fp}), ttl_ms=40, min_renew_ms=0)
            try:
                armed = lease.arm(self.arm_message())
                self.assertEqual(armed["status"], "ok", armed)
                anchor = time.monotonic_ns()
                if attach:
                    attached = lease.attach("sess", self.fp, {
                        "task_id": self.task, "authority_generation": armed["authority_generation"],
                        "attach_nonce": armed["attach_nonce"]})
                    self.assertEqual(attached["status"], "ok", attached)
                    anchor = attached["lease_expires_pi_mono_ns"] - 40_000_000
                deadline = time.monotonic() + 1
                while (time.monotonic() < deadline and
                       (not pad.ownership_gate.stop_activated or
                        pad.ownership_gate.owner is Owner.AUTONOMOUS)):
                    time.sleep(0.005)
                self.assertTrue(pad.ownership_gate.state.requires_human_rearm, cause)
                self.assertEqual(pad.ownership_gate.state.cause, cause)
                self.assertEqual(pad.ownership_gate.owner, Owner.NONE, cause)
                self.assertEqual(pad.state_dict()["buttons"], [])
                store = StopMarkerStore(directory.name)
                self.assertTrue(store.load().requires_human_rearm)
                written = [store._read(path) for path in store.paths]
                self.assertTrue(any(state is not None and state.cause == cause for state in written), written)
                samples.append((time.monotonic_ns() - anchor) / 1e6)
            finally:
                lease.close()
                stop.close()
                pad.stop()
                directory.cleanup()
        self.assertLessEqual(max(samples), 340)

    def test_lease_expiry_overshoot_100(self) -> None:
        samples = []
        for _ in range(100):
            pad = _neutral_pad()
            directory = tempfile.TemporaryDirectory()
            stop = StopCoordinator(pad, StopMarkerStore(directory.name))
            lease = LeaseCoordinator(pad, stop, frozenset({self.fp}), ttl_ms=30, min_renew_ms=0)
            try:
                armed = lease.arm(self.arm_message())
                attached = lease.attach("sess", self.fp, {
                    "task_id": self.task, "authority_generation": armed["authority_generation"],
                    "attach_nonce": armed["attach_nonce"]})
                self.assertEqual(attached["status"], "ok", attached)
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and not pad.ownership_gate.stop_activated:
                    time.sleep(0.002)
                self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
                self.assertFalse(pad.ownership_gate.allows_legacy_control())
                samples.append((time.monotonic_ns() - attached["lease_expires_pi_mono_ns"]) / 1e6)
            finally:
                lease.close()
                stop.close()
                pad.stop()
                directory.cleanup()
        import math
        ordered = sorted(samples)
        p99 = ordered[math.ceil(len(ordered) * 0.99) - 1]
        print("LEASE_EXPIRY " + json.dumps({
            "repetitions": len(samples), "ttl_ms": 30, "p99_overshoot_ms": p99,
            "max_overshoot_ms": max(samples), "clock": "host_monotonic_fake_pi"}))
        self.assertGreaterEqual(min(samples), -5)
        self.assertLessEqual(p99, 200)
        self.assertLessEqual(max(samples), 300)

    def test_cancel_versus_command_100(self) -> None:
        for _ in range(100):
            pad = _neutral_pad()
            directory = tempfile.TemporaryDirectory()
            stop = StopCoordinator(pad, StopMarkerStore(directory.name))
            lease = LeaseCoordinator(pad, stop, frozenset({self.fp}), min_renew_ms=0)
            try:
                armed = lease.arm(self.arm_message())
                attached = lease.attach("sess", self.fp, {
                    "task_id": self.task, "authority_generation": armed["authority_generation"],
                    "attach_nonce": armed["attach_nonce"]})
                self.assertEqual(attached["status"], "ok", attached)

                def press() -> None:
                    lease.command("sess", self.fp, {
                        "lease_id": attached["lease_id"], "task_id": self.task, "seq": 1,
                        "authority_generation": attached["authority_generation"],
                        "planned_deadline_pi_mono_ns": time.monotonic_ns() + 1_000_000_000,
                        "max_queue_ms": 100, "op": "rotate_pitch",
                        "args": {"delta_deg": 20, "duration_ms": 200}})

                left = threading.Thread(target=press)
                right = threading.Thread(target=lambda: lease.cancel({
                    "task_id": self.task, "authority_generation": armed["authority_generation"],
                    "reason": "operator_cancel"}))
                left.start(); right.start()
                left.join(2); right.join(2)
                self.assertFalse(left.is_alive() or right.is_alive())
                self.assertEqual(pad.state_dict()["buttons"], [])
                self.assertEqual(pad.state_dict()["imu_pitch_deg"], 0)
                self.assertFalse(pad.ownership_gate.state.requires_human_rearm)
                self.assertEqual(pad.ownership_gate.owner, Owner.NONE)
            finally:
                lease.close()
                stop.close()
                pad.stop()
                directory.cleanup()


if __name__ == "__main__":
    unittest.main()
