"""Focused S2B-3 rearm safety review tests. Gate V2 stays closed.

Covers the eight pre-Gate-V2 properties, with failure injection on the
prepare_rearm → persist_cleared → commit_rearm window.
"""

from __future__ import annotations

import hashlib
import json
import socket
import ssl
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from emergency_stop import StopCoordinator
from lease import LeaseCoordinator
from procon import ProController, initialize_safety_state
from protocol_v2 import V2Server, server_context
from safety import Owner, OwnershipDenied, OwnershipGate, SafetyState, StopMarkerStore
from tests.test_safety import observed_pi_store


def _openssl(root: Path, *args: str) -> None:
    subprocess.run(["openssl", *args], cwd=root, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _material(root: Path) -> tuple[dict[str, str], str, str]:
    _openssl(root, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=test-ca", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-keyout", "ca.key", "-out", "ca.crt")
    # Second CA for unauthorized certs.
    _openssl(root, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=other-ca", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-keyout", "other-ca.key", "-out", "other-ca.crt")
    for name in ("server", "human", "executor", "stop", "intruder"):
        ca, key = ("ca", "ca") if name != "intruder" else ("other-ca", "other-ca")
        _openssl(root, "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + name,
                 "-keyout", name + ".key", "-out", name + ".csr")
        _openssl(root, "x509", "-req", "-in", name + ".csr", "-CA", ca + ".crt", "-CAkey",
                 key + ".key", "-CAcreateserial", "-days", "1", "-out", name + ".crt")
    roles = {}
    fps = {}
    for name, role in (("human", "human"), ("executor", "executor"), ("stop", "stop")):
        der = ssl.PEM_cert_to_DER_cert((root / (name + ".crt")).read_text())
        fp = hashlib.sha256(der).hexdigest()
        roles[fp] = role
        fps[name] = fp
    return roles, fps["human"], fps["executor"]


def _connect(server: V2Server, root: Path, name: str, role: str, ca: str = "ca.crt"):
    context = ssl.create_default_context(cafile=str(root / ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(root / (name + ".crt"), root / (name + ".key"))
    conn = context.wrap_socket(socket.create_connection(server.address), server_hostname="server")
    stream = conn.makefile("rwb")
    stream.write(json.dumps({
        "v": 2, "type": "hello", "role": role, "session_id": name + "-sess",
    }).encode() + b"\n")
    stream.flush()
    return conn, stream


class RearmSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.roles, self.human_fp, self.executor_fp = _material(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _pad_store(self):
        store = observed_pi_store(self.tmp.name)
        pad = ProController(reset_udc=False, verbose=False, stream_hz=50)
        initialize_safety_state(pad, store)
        return pad, store

    def _server(self, pad, store, *, rearm_enabled=True, lease=None, stop=None):
        server = V2Server(
            pad, "127.0.0.1", 0,
            server_context(str(self.root / "server.crt"), str(self.root / "server.key"),
                           str(self.root / "ca.crt")),
            self.roles, stop_coordinator=stop, lease_coordinator=lease,
            rearm_enabled=rearm_enabled, safety_store=store)
        server.start()
        return server

    def _rearm(self, stream):
        stream.write(b'{"v":2,"type":"rearm","id":"r1"}\n')
        stream.flush()
        first = json.loads(stream.readline())
        if first.get("type") == "ack":
            return first, json.loads(stream.readline())
        return None, first

    def test_1_only_authenticated_human_can_rearm(self) -> None:
        pad, store = self._pad_store()
        stop = StopCoordinator(pad, store)
        lease = LeaseCoordinator(pad, stop, frozenset({self.executor_fp}), min_renew_ms=0)
        server = self._server(pad, store, lease=lease, stop=stop)
        try:
            # Executor is authenticated but not authorized for rearm.
            conn, stream = _connect(server, self.root, "executor", "executor")
            try:
                hello = json.loads(stream.readline())
                self.assertEqual(hello["status"], "ok")
                stream.write(b'{"v":2,"type":"rearm","id":"x"}\n')
                stream.flush()
                result = json.loads(stream.readline())
                self.assertEqual(result["status"], "rejected")
                self.assertEqual(result["error"]["code"], "role_forbidden")
                self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
            finally:
                stream.close()
                conn.close()
            # Human succeeds.
            conn, stream = _connect(server, self.root, "human", "human")
            try:
                self.assertEqual(json.loads(stream.readline())["status"], "ok")
                _ack, result = self._rearm(stream)
                self.assertEqual(result["status"], "ok", result)
                self.assertFalse(pad.ownership_gate.state.requires_human_rearm)
            finally:
                stream.close()
                conn.close()
        finally:
            server.stop()
            lease.close()
            stop.close()
            pad.stop()

    def test_2_invalid_certificates_cannot_rearm(self) -> None:
        pad, store = self._pad_store()
        server = self._server(pad, store)
        before = pad.ownership_gate.state
        try:
            # Wrong CA / unregistered fingerprint: TLS or silent drop before hello.
            context = ssl.create_default_context(cafile=str(self.root / "ca.crt"))
            context.minimum_version = ssl.TLSVersion.TLSv1_3
            context.load_cert_chain(self.root / "intruder.crt", self.root / "intruder.key")
            with self.assertRaises((ssl.SSLError, ConnectionError, OSError, BrokenPipeError)):
                conn = context.wrap_socket(
                    socket.create_connection(server.address, timeout=2),
                    server_hostname="server")
                try:
                    stream = conn.makefile("rwb")
                    stream.write(
                        b'{"v":2,"type":"hello","role":"human","session_id":"intruder"}\n')
                    stream.flush()
                    line = stream.readline()
                    # If the handshake somehow completed, rearm must still be impossible.
                    if line:
                        hello = json.loads(line)
                        self.assertNotEqual(hello.get("status"), "ok")
                finally:
                    conn.close()
            self.assertEqual(pad.ownership_gate.state, before)
            self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
        finally:
            server.stop()
            pad.stop()

    def test_3_rearm_blocked_while_lease_owns_controller(self) -> None:
        pad = ProController(
            reset_udc=False, verbose=False, stream_hz=50,
            ownership_gate=OwnershipGate(SafetyState(10, False, "human_rearmed")))
        pad.neutral()
        store = StopMarkerStore(self.root / "lease-store")
        stop = StopCoordinator(pad, store)
        lease = LeaseCoordinator(pad, stop, frozenset({self.executor_fp}), min_renew_ms=0)
        armed = lease.arm({
            "task_id": str(uuid.uuid4()), "source_manifest_sha256": "cd" * 32,
            "task_deadline_ms": 30000, "executor_identity": self.executor_fp,
        })
        self.assertEqual(armed["status"], "ok", armed)
        self.assertEqual(pad.ownership_gate.owner, Owner.AUTONOMOUS)
        server = self._server(pad, store, lease=lease, stop=stop)
        try:
            conn, stream = _connect(server, self.root, "human", "human")
            try:
                self.assertEqual(json.loads(stream.readline())["stop_latch"], "clear")
                _ack, result = self._rearm(stream)
                self.assertEqual(result["status"], "rejected", result)
                self.assertEqual(result["error"]["code"], "busy")
                self.assertEqual(pad.ownership_gate.owner, Owner.AUTONOMOUS)
            finally:
                stream.close()
                conn.close()
        finally:
            server.stop()
            lease.close()
            stop.close()
            pad.stop()

    def test_4_rearm_blocked_during_emergency_stop_transition(self) -> None:
        pad, store = self._pad_store()
        gate = pad.ownership_gate
        with gate._lock:
            gate.stopping = True
            gate.stop_activated = False
        server = self._server(pad, store)
        try:
            conn, stream = _connect(server, self.root, "human", "human")
            try:
                json.loads(stream.readline())
                _ack, result = self._rearm(stream)
                self.assertEqual(result["status"], "rejected", result)
                self.assertEqual(result["error"]["code"], "busy")
                self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
            finally:
                stream.close()
                conn.close()
        finally:
            server.stop()
            pad.stop()

    def test_5_persist_cleared_is_atomic_slot_write(self) -> None:
        store = observed_pi_store(self.tmp.name)
        pad = ProController(reset_udc=False, verbose=False)
        initialize_safety_state(pad, store)
        gen = pad.ownership_gate.generation + 1
        before = [path.read_bytes() if path.exists() else b"" for path in store.paths]
        store.persist_cleared(gen, "human_rearmed")
        after = [path.read_bytes() if path.exists() else b"" for path in store.paths]
        # Exactly one slot advances; the other remains the previous record.
        changed = sum(1 for left, right in zip(before, after) if left != right)
        self.assertEqual(changed, 1)
        loaded = store.load_with_continuity()
        self.assertTrue(loaded.generation_continuity)
        self.assertFalse(loaded.state.requires_human_rearm)
        self.assertEqual(loaded.state.generation, gen)
        self.assertEqual(loaded.state.cause, "human_rearmed")
        # Newest slot read-back matches the loaded clear state.
        newest_states = [store._read(path) for path in store.paths]
        self.assertTrue(any(state == loaded.state for state in newest_states))
        pad.stop()

    def test_6_crash_between_persist_and_commit_does_not_arm(self) -> None:
        pad, store = self._pad_store()
        latched_gen = pad.ownership_gate.generation
        clear_gen = latched_gen + 1
        # Simulate durable clear without commit (crash after persist_cleared).
        store.persist_cleared(clear_gen, "human_rearmed")
        self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
        self.assertEqual(pad.ownership_gate.generation, latched_gen)
        # Live process must not be armable from the in-memory latch alone.
        with self.assertRaises(OwnershipDenied):
            pad.ownership_gate.reserve_autonomy()
        # Retry rearm must recover the durable clear and commit, not fail-open arm.
        server = self._server(pad, store)
        try:
            conn, stream = _connect(server, self.root, "human", "human")
            try:
                json.loads(stream.readline())
                _ack, result = self._rearm(stream)
                self.assertEqual(result["status"], "ok", result)
                self.assertFalse(pad.ownership_gate.state.requires_human_rearm)
                self.assertEqual(pad.ownership_gate.generation, clear_gen)
            finally:
                stream.close()
                conn.close()
        finally:
            server.stop()
            pad.stop()

    def test_6b_crash_before_persist_leaves_latch(self) -> None:
        pad, store = self._pad_store()
        before_files = [p.read_text(encoding="utf-8") for p in store.paths]
        before_state = pad.ownership_gate.state
        server = self._server(pad, store)

        def boom(generation, cause="human_rearmed"):
            raise OSError("injected crash before durable clear")

        try:
            with mock.patch.object(store, "persist_cleared", side_effect=boom):
                conn, stream = _connect(server, self.root, "human", "human")
                try:
                    json.loads(stream.readline())
                    stream.write(b'{"v":2,"type":"rearm","id":"r1"}\n')
                    stream.flush()
                    self.assertEqual(json.loads(stream.readline())["type"], "ack")
                    # OSError is absorbed by the v2 client handler; no ok result.
                    line = stream.readline()
                    if line:
                        self.assertNotEqual(json.loads(line).get("status"), "ok")
                finally:
                    stream.close()
                    conn.close()
            self.assertEqual(pad.ownership_gate.state, before_state)
            self.assertEqual([p.read_text(encoding="utf-8") for p in store.paths], before_files)
            with self.assertRaises(OwnershipDenied):
                pad.ownership_gate.reserve_autonomy()
        finally:
            server.stop()
            pad.stop()

    def test_6c_commit_failure_after_persist_still_refuses_arm_until_retry(self) -> None:
        pad, store = self._pad_store()
        server = self._server(pad, store)

        def fail_once(generation, cause="human_rearmed"):
            raise OwnershipDenied("injected commit failure")

        try:
            with mock.patch.object(pad.ownership_gate, "commit_rearm", side_effect=fail_once):
                conn, stream = _connect(server, self.root, "human", "human")
                try:
                    json.loads(stream.readline())
                    _ack, result = self._rearm(stream)
                    self.assertEqual(result["status"], "rejected", result)
                finally:
                    stream.close()
                    conn.close()
            self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
            with self.assertRaises(OwnershipDenied):
                pad.ownership_gate.reserve_autonomy()
            loaded = store.load_with_continuity()
            self.assertFalse(loaded.state.requires_human_rearm)
            conn, stream = _connect(server, self.root, "human", "human")
            try:
                json.loads(stream.readline())
                _ack, result = self._rearm(stream)
                self.assertEqual(result["status"], "ok", result)
                self.assertFalse(pad.ownership_gate.state.requires_human_rearm)
            finally:
                stream.close()
                conn.close()
        finally:
            server.stop()
            pad.stop()

    def test_7_daemon_restart_does_not_keep_a_cleared_latch(self) -> None:
        store = observed_pi_store(self.tmp.name)
        pad = ProController(reset_udc=False, verbose=False)
        initialize_safety_state(pad, store)
        clear_gen = pad.ownership_gate.generation + 1
        store.persist_cleared(clear_gen, "human_rearmed")
        pad.ownership_gate.commit_rearm(clear_gen, "human_rearmed")
        self.assertFalse(pad.ownership_gate.state.requires_human_rearm)
        pad.stop()
        # New process/startup path.
        pad2 = ProController(reset_udc=False, verbose=False)
        initialize_safety_state(pad2, store)
        try:
            self.assertTrue(pad2.ownership_gate.state.requires_human_rearm)
            self.assertEqual(pad2.ownership_gate.state.cause, "daemon_restart")
            self.assertGreater(pad2.ownership_gate.state.generation, clear_gen)
            with self.assertRaises(OwnershipDenied):
                pad2.ownership_gate.reserve_autonomy()
        finally:
            pad2.stop()

    def test_8_default_configuration_cannot_enable_rearm(self) -> None:
        pad, store = self._pad_store()
        # Default V2Server(rearm_enabled=False).
        server = V2Server(
            pad, "127.0.0.1", 0,
            server_context(str(self.root / "server.crt"), str(self.root / "server.key"),
                           str(self.root / "ca.crt")),
            self.roles, safety_store=store)
        self.assertFalse(server.rearm_enabled)
        server.start()
        try:
            conn, stream = _connect(server, self.root, "human", "human")
            try:
                hello = json.loads(stream.readline())
                self.assertIn("rearm_disabled_v1", hello["capabilities"])
                self.assertNotIn("rearm_v1", hello["capabilities"])
                _ack, result = self._rearm(stream)
                # Disabled path replies with a single rejected result (no ack).
                body = result if _ack is None else result
                self.assertEqual(body["status"], "rejected")
                self.assertEqual(body["error"]["code"], "rearm_disabled")
                self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
            finally:
                stream.close()
                conn.close()
        finally:
            server.stop()
            pad.stop()
        unit = Path(__file__).resolve().parents[1] / "procon.service"
        text = unit.read_text(encoding="utf-8")
        self.assertNotIn("--enable-rearm", text)
        self.assertNotIn("--v2-listen", text)


if __name__ == "__main__":
    unittest.main()
