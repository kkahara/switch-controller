"""S2B-3 authenticated human rearm. Opt-in; default remains disabled."""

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

from emergency_stop import StopCoordinator
from lease import LeaseCoordinator
from procon import ProController, initialize_safety_state
from protocol_v2 import V2Server, server_context
from safety import Owner, OwnershipGate, SafetyState, StopMarkerStore
from tests.test_safety import observed_pi_store


def _openssl(root: Path, *args: str) -> None:
    subprocess.run(["openssl", *args], cwd=root, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _certs(root: Path) -> tuple[dict[str, str], str]:
    _openssl(root, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=test-ca", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-keyout", "ca.key", "-out", "ca.crt")
    for name in ("server", "human", "executor"):
        _openssl(root, "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + name,
                 "-keyout", name + ".key", "-out", name + ".csr")
        _openssl(root, "x509", "-req", "-in", name + ".csr", "-CA", "ca.crt", "-CAkey",
                 "ca.key", "-CAcreateserial", "-days", "1", "-out", name + ".crt")
    roles = {}
    for name, role in (("human", "human"), ("executor", "executor")):
        der = ssl.PEM_cert_to_DER_cert((root / (name + ".crt")).read_text())
        roles[hashlib.sha256(der).hexdigest()] = role
    return roles, next(fp for fp, role in roles.items() if role == "executor")


def _human_session(server: V2Server, root: Path):
    context = ssl.create_default_context(cafile=str(root / "ca.crt"))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(root / "human.crt", root / "human.key")
    conn = context.wrap_socket(socket.create_connection(server.address), server_hostname="server")
    stream = conn.makefile("rwb")
    stream.write(b'{"v":2,"type":"hello","role":"human","session_id":"human-rearm"}\n')
    stream.flush()
    hello = json.loads(stream.readline())
    return conn, stream, hello


class RearmTests(unittest.TestCase):
    def test_enabled_rearm_clears_startup_latch_and_allows_arm(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            roles, executor_fp = _certs(root)
            store = observed_pi_store(directory)
            pad = ProController(reset_udc=False, verbose=False, stream_hz=50)
            initialize_safety_state(pad, store)
            self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
            before_gen = pad.ownership_gate.state.generation
            stop = StopCoordinator(pad, store)
            lease = LeaseCoordinator(pad, stop, frozenset({executor_fp}), min_renew_ms=0)
            server = V2Server(
                pad, "127.0.0.1", 0,
                server_context(str(root / "server.crt"), str(root / "server.key"), str(root / "ca.crt")),
                roles, stop_coordinator=stop, lease_coordinator=lease,
                rearm_enabled=True, safety_store=store)
            server.start()
            try:
                conn, stream, hello = _human_session(server, root)
                try:
                    self.assertEqual(hello["stop_latch"], "requires_human_rearm")
                    self.assertIn("rearm_v1", hello["capabilities"])
                    self.assertNotIn("rearm_disabled_v1", hello["capabilities"])
                    stream.write(b'{"v":2,"type":"rearm","id":"r1"}\n')
                    stream.flush()
                    self.assertEqual(json.loads(stream.readline())["type"], "ack")
                    result = json.loads(stream.readline())
                    self.assertEqual(result["status"], "ok", result)
                    self.assertEqual(result["stop_latch"], "clear")
                    self.assertEqual(result["cause"], "human_rearmed")
                    self.assertGreater(result["authority_generation"], before_gen)
                    self.assertFalse(pad.ownership_gate.state.requires_human_rearm)
                    self.assertEqual(pad.ownership_gate.state.cause, "human_rearmed")
                    loaded = store.load()
                    self.assertFalse(loaded.requires_human_rearm)
                    self.assertEqual(loaded.cause, "human_rearmed")
                    armed = lease.arm({
                        "task_id": str(uuid.uuid4()),
                        "source_manifest_sha256": "cd" * 32,
                        "task_deadline_ms": 30000,
                        "executor_identity": executor_fp,
                    })
                    self.assertEqual(armed["status"], "ok", armed)
                    self.assertEqual(pad.ownership_gate.owner, Owner.AUTONOMOUS)
                finally:
                    stream.close()
                    conn.close()
            finally:
                server.stop()
                lease.close()
                stop.close()
                pad.stop()

    def test_rearm_refuses_when_not_neutral(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            roles, _fp = _certs(root)
            store = StopMarkerStore(Path(directory) / "store")
            pad = ProController(
                reset_udc=False, verbose=False,
                ownership_gate=OwnershipGate(SafetyState(5, True, "stop")))
            pad.press("a")
            server = V2Server(
                pad, "127.0.0.1", 0,
                server_context(str(root / "server.crt"), str(root / "server.key"), str(root / "ca.crt")),
                roles, rearm_enabled=True, safety_store=store)
            server.start()
            try:
                conn, stream, hello = _human_session(server, root)
                try:
                    self.assertIn("rearm_v1", hello["capabilities"])
                    stream.write(b'{"v":2,"type":"rearm","id":"r2"}\n')
                    stream.flush()
                    self.assertEqual(json.loads(stream.readline())["type"], "ack")
                    result = json.loads(stream.readline())
                    self.assertEqual(result["status"], "rejected", result)
                    self.assertEqual(result["error"]["code"], "bad_args")
                    self.assertTrue(pad.ownership_gate.state.requires_human_rearm)
                finally:
                    stream.close()
                    conn.close()
            finally:
                server.stop()
                pad.stop()


if __name__ == "__main__":
    unittest.main()
