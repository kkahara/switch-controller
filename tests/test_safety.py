"""S2B-1A safety-kernel tests. No HID gadget, Pi, or controller input required."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from procon import ControlServer, ProController, ProconClient, initialize_safety_state, run_cli_command
from protocol_v1 import V1Client, V1Server
from safety import (
    CONTINUITY_LOST,
    CONTINUITY_VERIFIED,
    MARKER_SCHEMA,
    MARKER_SCHEMA_V1,
    MutationSource,
    OwnershipDenied,
    OwnershipGate,
    SafetyState,
    SafetyStateError,
    StopMarkerStore,
    _checksum,
    _payload,
)


class MarkerStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StopMarkerStore(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_missing_marker_fails_closed(self) -> None:
        state = self.store.load()
        self.assertTrue(state.requires_human_rearm)
        self.assertEqual(state.cause, "missing_or_corrupt")

    def test_startup_is_neutral_and_disarmed_when_marker_is_missing(self) -> None:
        pad = ProController(reset_udc=False, verbose=False)
        pad.press("a")
        pad.set_stick("l", 0, 0)
        gate = initialize_safety_state(pad, self.store)
        self.assertTrue(gate.state.requires_human_rearm)
        self.assertEqual(gate.owner.value, "none")
        self.assertEqual(pad.state_dict()["buttons"], [])
        self.assertEqual(pad.state_dict()["sticks_raw"]["l"], [2048, 2048])

    def test_atomic_slots_and_stale_generation(self) -> None:
        first = self.store.persist_latched(1, "stop")
        second = self.store.persist_latched(2, "lease_loss")
        self.assertEqual(first.generation, 1)
        self.assertEqual(self.store.load(), second)
        with self.assertRaises(SafetyStateError):
            self.store.persist_latched(2, "stale")

    def test_partial_corrupt_and_conflicting_records_fail_closed(self) -> None:
        self.store.persist_latched(1, "stop")
        self.store.persist_latched(2, "lease_loss")
        first, second = self.store.paths
        first.write_text("{not-json", encoding="utf-8")
        state = self.store.load()
        self.assertTrue(state.requires_human_rearm)
        self.assertIn(state.cause, {"incomplete_redundancy", "missing_or_corrupt"})

        self.store._write_atomic(first, SafetyState(5, True, "stop"))
        self.store._write_atomic(second, SafetyState(5, False, "invalid_clear"))
        state = self.store.load()
        self.assertTrue(state.requires_human_rearm)
        self.assertEqual(state.cause, "conflicting_records")

        (self.store.directory / "stop-latch.a.tmp").write_text("partial", encoding="utf-8")
        self.assertEqual(self.store.load().cause, "partial_write")


class OwnershipGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = OwnershipGate(SafetyState(7, False, "human_rearmed"))
        self.pad = ProController(reset_udc=False, verbose=False, ownership_gate=self.gate)

    def test_concurrent_reservation_has_one_winner(self) -> None:
        outcomes: list[str] = []
        lock = threading.Lock()

        def reserve() -> None:
            try:
                self.gate.reserve_autonomy()
                outcome = "won"
            except OwnershipDenied:
                outcome = "denied"
            with lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=reserve) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("won"), 1)
        self.assertEqual(outcomes.count("denied"), 7)

    def test_direct_stdin_and_unix_mutations_cannot_bypass_autonomy(self) -> None:
        self.pad.press("a")
        self.gate.reserve_autonomy()
        with self.assertRaises(OwnershipDenied):
            self.pad.release("a")
        with self.assertRaisesRegex(Exception, "autonomous ownership"):
            run_cli_command(self.pad, "press b", MutationSource.STDIN)
        self.pad.neutral()
        self.assertEqual(self.pad.state_dict()["buttons"], [])

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "procon.sock")
            server = ControlServer(self.pad, path, group="")
            server.start()
            try:
                with ProconClient(path, timeout=2) as client:
                    with self.assertRaisesRegex(RuntimeError, "autonomous ownership"):
                        client.press("x")
                    with self.assertRaisesRegex(RuntimeError, "external neutral"):
                        client.neutral()
            finally:
                server.stop()

    def test_every_public_non_neutral_mutator_obeys_the_gate(self) -> None:
        self.gate.reserve_autonomy()
        operations = (
            lambda: self.pad.press("a"),
            lambda: self.pad.release("a"),
            lambda: self.pad.release_all(),
            lambda: self.pad.tap("a", 0),
            lambda: self.pad.set_dpad("left"),
            lambda: self.pad.set_stick("l", 0, 0),
            lambda: self.pad.center_sticks(),
            lambda: self.pad.start_pitch_rotation(1, 50),
            lambda: self.pad.finish_pitch_rotation(),
        )
        for operation in operations:
            with self.subTest(operation=operation):
                with self.assertRaises(OwnershipDenied):
                    operation()

    def test_v1_control_is_busy_while_autonomy_is_reserved(self) -> None:
        self.gate.reserve_autonomy()
        server = V1Server(self.pad, "127.0.0.1", 0, "fixture-token-0123456789")
        server.start()
        try:
            client = V1Client(*server.address, "fixture-token-0123456789")
            try:
                reply = client.connect()
                self.assertEqual(reply["status"], "rejected")
                self.assertEqual(reply["error"]["code"], "busy")
            finally:
                client.close()
        finally:
            server.stop()

    def test_neutral_never_requires_autonomous_authority(self) -> None:
        self.pad.press("a")
        self.gate.reserve_autonomy()
        self.pad.neutral()
        self.assertEqual(self.pad.state_dict()["buttons"], [])
        self.assertEqual(self.gate.owner.value, "autonomous")
        self.assertEqual(self.gate.state, SafetyState(7, False, "human_rearmed"))

    def test_external_neutral_denied_while_autonomous_and_allowed_otherwise(self) -> None:
        self.pad.press("a")
        self.gate.reserve_autonomy()
        for source in (MutationSource.STDIN, MutationSource.UNIX_SOCKET, MutationSource.V1):
            with self.subTest(source=source):
                with self.gate.source(source), self.assertRaises(OwnershipDenied):
                    self.pad.neutral()
                self.assertEqual(self.pad.state_dict()["buttons"], ["a"])
                self.assertEqual(self.gate.owner.value, "autonomous")
        self.gate.release_autonomy()
        with self.gate.source(MutationSource.UNIX_SOCKET):
            self.pad.neutral()
        self.assertEqual(self.pad.state_dict()["buttons"], [])

    def test_trusted_neutral_preserves_latched_state(self) -> None:
        state = SafetyState(9, True, "emergency_stop")
        gate = OwnershipGate(state)
        pad = ProController(reset_udc=False, verbose=False, ownership_gate=gate)
        pad.press("a")
        pad.neutral()
        self.assertEqual(gate.state, state)
        self.assertEqual(gate.owner.value, "none")
        self.assertEqual(pad.state_dict()["buttons"], [])


def verified_store(directory: str) -> StopMarkerStore:
    root = Path(directory)
    store = StopMarkerStore(root / "state", root / "state.initialized")
    store.initialize_store()
    return store


class SafetyV2ContinuityTests(unittest.TestCase):
    def test_v1_records_load_but_do_not_grant_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = StopMarkerStore(root / "state", root / "state.initialized")
            store._ensure_directory()
            payload = _payload(SafetyState(4, True, "legacy_stop"), None)
            encoded = (json.dumps(dict(payload, checksum=_checksum(payload)),
                                  sort_keys=True, separators=(",", ":")) + "\n")
            for path in store.paths:
                path.write_text(encoded, encoding="utf-8")
            loaded = store.load_with_continuity()
            self.assertEqual(loaded.state, SafetyState(4, True, "legacy_stop"))
            self.assertFalse(loaded.generation_continuity)
            self.assertEqual(payload["schema"], MARKER_SCHEMA_V1)
            gate = initialize_safety_state(
                ProController(reset_udc=False, verbose=False), store)
            self.assertEqual(gate.generation, 4)
            self.assertFalse(gate.generation_ready)
            self.assertTrue(gate.state.requires_human_rearm)

    def test_verified_startup_advances_high_water_and_keeps_the_latch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = verified_store(directory)
            self.assertTrue(store.load_with_continuity().generation_continuity)
            gate = initialize_safety_state(
                ProController(reset_udc=False, verbose=False), store)
            self.assertEqual(gate.generation, 1)
            self.assertEqual(gate.state, SafetyState(1, True, "store_initialized"))
            self.assertTrue(gate.generation_ready)
            self.assertEqual(store.load_with_continuity().state.generation, 1)
            records = [store._read_record(path) for path in store.paths]
            self.assertTrue(any(record is not None and record.state.generation == 1
                                and record.continuity == CONTINUITY_VERIFIED
                                for record in records))
            with self.assertRaises(OwnershipDenied):
                gate.reserve_autonomy()

    def test_unmarked_clear_history_does_not_advance_or_arm(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = StopMarkerStore(root / "state", root / "state.initialized")
            store._ensure_directory()
            for path in store.paths:
                store._write_atomic(path, SafetyState(20, False, "old_clear"))
            gate = initialize_safety_state(
                ProController(reset_udc=False, verbose=False), store)
            self.assertEqual(gate.generation, 20)
            self.assertEqual(gate.state.cause, "generation_continuity_unavailable")
            self.assertTrue(gate.state.requires_human_rearm)
            self.assertFalse(gate.generation_ready)

    def test_stop_on_a_verified_store_keeps_verified_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = verified_store(directory)
            gate = initialize_safety_state(
                ProController(reset_udc=False, verbose=False), store)
            # The latch is set, so this persists the same way an emergency stop
            # does after a tested clear-latch gate: write a newer verified slot.
            state = store.persist_latched(gate.generation + 1, "lease_expired")
            loaded = store.load_with_continuity()
            self.assertTrue(loaded.generation_continuity)
            self.assertEqual(loaded.state, state)
            self.assertEqual(loaded.state.cause, "lease_expired")
            newest = [store._read_record(path) for path in store.paths]
            self.assertTrue(any(record is not None and record.state == state
                                and record.continuity == CONTINUITY_VERIFIED
                                for record in newest))
            self.assertEqual(MARKER_SCHEMA, "procon-safety-v2")

    def test_stop_without_a_high_water_is_marked_lost(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = StopMarkerStore(directory)
            store.persist_latched(1, "emergency_stop")
            record = store._read_record(store.paths[0])
            self.assertIsNotNone(record)
            self.assertEqual(record.continuity, CONTINUITY_LOST)
            self.assertFalse(store.load_with_continuity().generation_continuity)

    def test_initialize_store_refuses_existing_pi_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = verified_store(directory)
            with self.assertRaises(SafetyStateError):
                store.initialize_store()

    def test_cancel_does_not_rewrite_a_verified_latch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = verified_store(directory)
            before = store.load_with_continuity()
            gate = OwnershipGate(SafetyState(before.state.generation, False, "test_only"))
            gate.reserve_autonomy()
            with gate.cancel_transition() as enforce:
                self.assertTrue(enforce)
            self.assertTrue(gate.finish_cancel(gate.generation))
            self.assertFalse(gate.state.requires_human_rearm)
            self.assertEqual(store.load_with_continuity().state, before.state)
            self.assertTrue(store.load_with_continuity().generation_continuity)


def _write_record(path: Path, state: SafetyState, continuity: str) -> None:
    payload = _payload(state, continuity)
    encoded = json.dumps(dict(payload, checksum=_checksum(payload)),
                         sort_keys=True, separators=(",", ":")) + "\n"
    path.write_text(encoded, encoding="utf-8")


def observed_pi_store(directory: str, marker: str = "valid") -> StopMarkerStore:
    """Disposable copy of the slot generations observed on the Pi, not the live files."""
    root = Path(directory)
    state = root / "procon"
    store = StopMarkerStore(state, root / "procon.initialized")
    store._ensure_directory()
    _write_record(store.paths[0], SafetyState(13, True, "store_initialized"), CONTINUITY_VERIFIED)
    _write_record(store.paths[1], SafetyState(12, True, "store_initialized"), CONTINUITY_VERIFIED)
    if marker == "valid":
        store._publish_marker_locked()
    elif marker == "bad-checksum":
        store._publish_marker_locked()
        record = json.loads(store.marker_path.read_text(encoding="utf-8"))
        digest = record["checksum"]
        record["checksum"] = ("1" if digest[0] == "0" else "0") + digest[1:]
        store.marker_path.write_text(json.dumps(record), encoding="utf-8")
    elif marker == "wrong-directory":
        other = StopMarkerStore(root / "other", store.marker_path)
        other._publish_marker_locked()
    elif marker != "absent":
        raise AssertionError(marker)
    return store


class InitializationMarkerTests(unittest.TestCase):
    def test_marker_must_match_schema_directory_and_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            valid = observed_pi_store(directory)
            self.assertTrue(valid._marker_valid())
            loaded = valid.load_with_continuity()
            self.assertTrue(loaded.generation_continuity)
            self.assertEqual(loaded.state, SafetyState(13, True, "store_initialized"))

        cases = ("absent", "bad-checksum", "wrong-directory")
        for marker in cases:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                store = observed_pi_store(directory, marker)
                self.assertFalse(store._marker_valid())
                loaded = store.load_with_continuity()
                self.assertFalse(loaded.generation_continuity)
                self.assertEqual(loaded.continuity_cause, "continuity_lost")
                self.assertEqual(loaded.state.generation, 13)

    def test_generation_14_only_when_the_initialization_marker_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = observed_pi_store(directory, "valid")
            gate = initialize_safety_state(
                ProController(reset_udc=False, verbose=False), store)
            self.assertEqual(gate.generation, 14)
            self.assertEqual(gate.state, SafetyState(14, True, "store_initialized"))
            self.assertTrue(gate.generation_ready)
            self.assertEqual(gate.continuity_cause, "")
            durable = store.load_with_continuity()
            self.assertTrue(durable.generation_continuity)
            self.assertEqual(durable.state.generation, 14)
            generations = sorted(record.state.generation
                                 for record in (store._read_record(path) for path in store.paths)
                                 if record is not None)
            self.assertEqual(generations, [13, 14])
            with self.assertRaises(OwnershipDenied):
                gate.reserve_autonomy()

        for marker in ("absent", "bad-checksum", "wrong-directory"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                store = observed_pi_store(directory, marker)
                before = sorted(path.read_text(encoding="utf-8") for path in store.paths)
                gate = initialize_safety_state(
                    ProController(reset_udc=False, verbose=False), store)
                after = sorted(path.read_text(encoding="utf-8") for path in store.paths)
                self.assertEqual(after, before)
                self.assertEqual(gate.generation, 13)
                self.assertFalse(gate.generation_ready)
                self.assertTrue(gate.state.requires_human_rearm)
                self.assertNotEqual(gate.generation, 14)


if __name__ == "__main__":
    unittest.main()
