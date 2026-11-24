"""Ownership and latch interactions on a fake pad. No Pi, gadget, or rearm path.

The clear latch used while a lease is armed is a test seam. Daemon startup
does not produce it.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from emergency_stop import StopCoordinator
from lease import LeaseCoordinator
from procon import ProController, initialize_safety_state
from protocol_v1 import V1Client, V1Server
from protocol_v2 import V2Server, server_context
from safety import MutationSource, Owner, OwnershipDenied, OwnershipGate, SafetyState, StopMarkerStore
from tests.test_safety import observed_pi_store

TOKEN = "ownership-latch-token"


def _stream(pad: ProController) -> None:
    pad._write_device = lambda report, trace=False: True
    pad._start_threads()
    pad._handle_usb_cmd(bytes.fromhex("8004"))


def _files(store: StopMarkerStore) -> list[str]:
    paths = [store.marker_path, *store.paths]
    return [path.read_text(encoding="utf-8") if path.exists() else "" for path in paths]


class OwnershipLatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clients: list[V1Client] = []

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()
        for attr in ("server", "lease", "stop", "pad"):
            obj = getattr(self, attr, None)
            if obj is None:
                continue
            if attr in ("lease", "stop"):
                obj.close()
            else:
                obj.stop()
        self.tmp.cleanup()

    def connect(self, **kwargs) -> V1Client:
        client = V1Client(self.host, self.port, TOKEN, **kwargs)
        self.clients.append(client)
        return client

    def started_pad(self) -> tuple[ProController, StopMarkerStore]:
        store = observed_pi_store(self.tmp.name)
        pad = ProController(reset_udc=False, verbose=False, stream_hz=50)
        initialize_safety_state(pad, store)
        _stream(pad)
        self.pad = pad
        self.stop = StopCoordinator(pad, store)
        self.lease = LeaseCoordinator(pad, self.stop, frozenset({"ab" * 32}))
        self.server = V1Server(pad, "127.0.0.1", 0, TOKEN, idle_neutral_s=30,
                               log=lambda *args, **kwargs: None)
        pad.sclc_control = self.server
        self.server.start()
        self.host, self.port = self.server.address
        return pad, store

    def test_startup_latch_blocks_arm_and_sclc_cannot_clear_it(self) -> None:
        pad, store = self.started_pad()
        before = _files(store)
        self.assertEqual(pad.ownership_gate.state, SafetyState(14, True, "store_initialized"))
        self.assertTrue(pad.ownership_gate.generation_ready)
        self.assertEqual(self.server.sclc_enable()["enabled"], True)
        sclc = self.connect(client="switchcap-task")
        self.assertEqual(sclc.connect()["status"], "ok")
        _, pressed = sclc.command("press", {"buttons": ["a"]})
        self.assertEqual(pressed["status"], "ok", pressed)
        self.assertIn("a", pad.state_dict()["buttons"])
        armed = self.lease.arm({
            "task_id": str(uuid.uuid4()), "source_manifest_sha256": "cd" * 32,
            "task_deadline_ms": 30000, "executor_identity": "ab" * 32,
        })
        self.assertEqual(armed["error"]["code"], "rearm_required")
        with self.assertRaises(OwnershipDenied):
            pad.ownership_gate.reserve_autonomy()
        self.assertEqual(pad.ownership_gate.owner, Owner.NONE)
        self.assertEqual(_files(store), before)

    def test_human_takeover_stops_sclc_without_changing_the_latch(self) -> None:
        pad, store = self.started_pad()
        self.server.sclc_enable()
        sclc = self.connect(client="switchcap-task")
        self.assertEqual(sclc.connect()["status"], "ok")
        _, pressed = sclc.command("press", {"buttons": ["b"]})
        self.assertEqual(pressed["status"], "ok", pressed)
        before = _files(store)
        human = self.connect(client="procon_send", takeover=True)
        self.assertEqual(human.connect()["status"], "ok")
        self.assertEqual(pad.ownership_gate.state, SafetyState(14, True, "store_initialized"))
        self.assertEqual(pad.state_dict()["buttons"], [])
        self.assertEqual(self.server.sclc.status()["sclc_reason"], "human_takeover")
        stopped = self.connect(client="switchcap-task", takeover=True).connect()
        self.assertEqual(stopped["error"]["code"], "sclc_disabled")
        self.assertEqual(self.server.sclc_enable()["enabled"], True)
        refused = self.connect(client="switchcap-task", takeover=True).connect()
        self.assertEqual(refused["error"]["code"], "busy")
        self.assertEqual(pad.ownership_gate.state, SafetyState(14, True, "store_initialized"))
        self.assertEqual(_files(store), before)

    def test_autonomous_lease_blocks_sclc_and_human_claims(self) -> None:
        pad = ProController(reset_udc=False, verbose=False, stream_hz=50,
                            ownership_gate=OwnershipGate(SafetyState(4, False, "test_only")))
        pad.neutral()
        _stream(pad)
        self.pad = pad
        store = StopMarkerStore(Path(self.tmp.name) / "lease")
        self.stop = StopCoordinator(pad, store)
        fingerprint = "ab" * 32
        self.lease = LeaseCoordinator(pad, self.stop, frozenset({fingerprint}), min_renew_ms=0)
        self.server = V1Server(pad, "127.0.0.1", 0, TOKEN, idle_neutral_s=30,
                               log=lambda *args, **kwargs: None)
        pad.sclc_control = self.server
        self.server.start()
        self.host, self.port = self.server.address
        self.assertEqual(self.server.sclc_enable()["enabled"], True)
        task = str(uuid.uuid4())
        armed = self.lease.arm({
            "task_id": task, "source_manifest_sha256": "cd" * 32,
            "task_deadline_ms": 30000, "executor_identity": fingerprint,
        })
        self.assertEqual(armed["status"], "ok", armed)
        self.assertEqual(pad.ownership_gate.owner, Owner.AUTONOMOUS)
        for client_name in ("switchcap-task", "procon_send"):
            refused = self.connect(client=client_name, takeover=True).connect()
            self.assertEqual(refused["status"], "rejected", client_name)
            self.assertEqual(refused["error"]["code"], "busy", client_name)
        with pad.ownership_gate.source(MutationSource.V1):
            with self.assertRaises(OwnershipDenied):
                pad.press("a")
        self.assertEqual(pad.state_dict()["buttons"], [])
        self.assertFalse(pad.ownership_gate.state.requires_human_rearm)

    def test_expiry_latches_through_the_shared_stop_and_cancel_does_not(self) -> None:
        pad = ProController(reset_udc=False, verbose=False, stream_hz=50,
                            ownership_gate=OwnershipGate(SafetyState(4, False, "test_only")))
        pad.neutral()
        _stream(pad)
        self.pad = pad
        store = StopMarkerStore(Path(self.tmp.name) / "expiry")
        self.stop = StopCoordinator(pad, store)
        causes: list[str] = []
        submit = self.stop.submit

        def record(cause: str = "emergency_stop"):
            causes.append(cause)
            return submit(cause)

        self.stop.submit = record
        fingerprint = "ab" * 32
        task = str(uuid.uuid4())
        self.lease = LeaseCoordinator(
            pad, self.stop, frozenset({fingerprint}), ttl_ms=40, min_renew_ms=0)
        armed = self.lease.arm({
            "task_id": task, "source_manifest_sha256": "cd" * 32,
            "task_deadline_ms": 30000, "executor_identity": fingerprint,
        })
        attached = self.lease.attach("sess", fingerprint, {
            "task_id": task, "authority_generation": armed["authority_generation"],
            "attach_nonce": armed["attach_nonce"],
        })
        self.assertEqual(attached["status"], "ok", attached)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and pad.ownership_gate.owner is Owner.AUTONOMOUS:
            time.sleep(0.005)
        self.assertEqual(causes, ["lease_expired"])
        self.assertEqual(pad.ownership_gate.state.cause, "lease_expired")
        self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
        self.assertEqual(pad.ownership_gate.owner, Owner.NONE)
        written = [store._read(path) for path in store.paths]
        self.assertTrue(any(state is not None and state == pad.ownership_gate.state for state in written))

        self.lease.close()
        self.stop.close()
        pad.ownership_gate = OwnershipGate(SafetyState(4, False, "test_only"))
        pad.neutral()
        cancel_store = StopMarkerStore(Path(self.tmp.name) / "cancel")
        self.stop = StopCoordinator(pad, cancel_store)
        cancel_calls: list[str] = []
        cancel_submit = self.stop.submit
        self.stop.submit = lambda cause="emergency_stop": cancel_calls.append(cause) or cancel_submit(cause)
        self.lease = LeaseCoordinator(pad, self.stop, frozenset({fingerprint}), min_renew_ms=0)
        task = str(uuid.uuid4())
        armed = self.lease.arm({
            "task_id": task, "source_manifest_sha256": "cd" * 32,
            "task_deadline_ms": 30000, "executor_identity": fingerprint,
        })
        before = list(cancel_store.directory.glob("*")) if cancel_store.directory.exists() else []
        canceled = self.lease.cancel({
            "task_id": task, "authority_generation": armed["authority_generation"],
            "reason": "operator_cancel",
        })
        self.assertEqual(canceled["status"], "ok", canceled)
        self.assertFalse(canceled["latch_durable"])
        self.assertEqual(cancel_calls, [])
        self.assertFalse(pad.ownership_gate.state.requires_human_rearm)
        self.assertEqual(pad.ownership_gate.owner, Owner.NONE)
        after = list(cancel_store.directory.glob("*")) if cancel_store.directory.exists() else []
        self.assertEqual(after, before)


class RearmRejectionTests(unittest.TestCase):
    def test_v2_rearm_does_not_clear_a_startup_latch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def openssl(*args: str) -> None:
                subprocess.run(["openssl", *args], cwd=root, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=test-ca", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                    "-keyout", "ca.key", "-out", "ca.crt")
            for name in ("server", "human"):
                openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + name,
                        "-keyout", name + ".key", "-out", name + ".csr")
                openssl("x509", "-req", "-in", name + ".csr", "-CA", "ca.crt", "-CAkey",
                        "ca.key", "-CAcreateserial", "-days", "1", "-out", name + ".crt")
            der = ssl.PEM_cert_to_DER_cert((root / "human.crt").read_text())
            roles = {hashlib.sha256(der).hexdigest(): "human"}
            store = observed_pi_store(directory)
            pad = ProController(reset_udc=False, verbose=False)
            gate = initialize_safety_state(pad, store)
            before = _files(store)
            server = V2Server(
                pad, "127.0.0.1", 0,
                server_context(str(root / "server.crt"), str(root / "server.key"), str(root / "ca.crt")),
                roles)
            server.start()
            try:
                context = ssl.create_default_context(cafile=str(root / "ca.crt"))
                context.minimum_version = ssl.TLSVersion.TLSv1_3
                context.load_cert_chain(root / "human.crt", root / "human.key")
                conn = context.wrap_socket(
                    socket.create_connection(server.address), server_hostname="server")
                stream = conn.makefile("rwb")
                try:
                    stream.write(b'{"v":2,"type":"hello","role":"human","session_id":"human"}\n')
                    stream.flush()
                    hello = json.loads(stream.readline())
                    self.assertEqual(hello["stop_latch"], "requires_human_rearm")
                    self.assertIn("rearm_disabled_v1", hello["capabilities"])
                    stream.write(b'{"v":2,"type":"rearm","id":"r1"}\n')
                    stream.flush()
                    result = json.loads(stream.readline())
                    self.assertEqual(result["error"]["code"], "rearm_disabled")
                finally:
                    stream.close()
                    conn.close()
            finally:
                server.stop()
                pad.stop()
            self.assertEqual(gate.state, SafetyState(14, True, "store_initialized"))
            self.assertEqual(_files(store), before)
            self.assertEqual(str(store.directory), str(root / "procon"))
            self.assertNotEqual(str(store.directory), "/var/lib/procon")
