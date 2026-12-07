"""Regression tests for the Pi-only daemon behavior restored in S2B-2C1A.

No Switch, no /dev/hidg0, and no use of /var/lib/procon. The initialization
flag is pointed at a temporary directory.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import procon  # noqa: E402
from deploy_guard import successor_errors  # noqa: E402
from procon import ControlServer, MutationSource, ProController, run_cli_command  # noqa: E402
from protocol_v1 import V1Client, V1Server  # noqa: E402
from tests.test_protocol_v1 import TOKEN, RecordingPad  # noqa: E402


class SclcCase(unittest.TestCase):
    def setUp(self) -> None:
        self.pad = RecordingPad()
        self.pad._start_threads()
        self.pad._handle_usb_cmd(bytes.fromhex("8004"))
        self.server = V1Server(
            self.pad, "127.0.0.1", 0, TOKEN, idle_neutral_s=30,
            log=lambda *args, **kwargs: None,
        )
        self.pad.sclc_control = self.server
        self.server.start()
        self.host, self.port = self.server.address
        self.clients: list[V1Client] = []

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()
        self.server.stop()
        self.pad.stop()

    def connect(self, **kwargs) -> V1Client:
        client = V1Client(self.host, self.port, TOKEN, **kwargs)
        self.clients.append(client)
        return client

    def wait_until(self, predicate, timeout: float = 2.0) -> bool:
        end = procon.time.monotonic() + timeout
        while procon.time.monotonic() < end:
            if predicate():
                return True
            procon.time.sleep(0.01)
        return bool(predicate())


class LinkLossStopTests(SclcCase):
    def test_report_stall_stops_sclc(self) -> None:
        self.assertTrue(self.server.sclc_enable()["enabled"])
        client = self.connect(client="switchcap-task")
        self.assertEqual(client.connect()["status"], "ok")
        self.pad.link_stall_s = 0
        self.pad._last_report_ok = 0
        self.pad.writes_fail = True
        self.assertTrue(self.wait_until(
            lambda: self.server.sclc.status()["sclc_reason"] == "link_lost:report_stall"))
        self.assertFalse(self.server.sclc.status()["sclc_enabled"])

    def test_usb_drop_neutralizes_sclc_and_leaves_a_human_press(self) -> None:
        self.assertTrue(self.server.sclc_enable()["enabled"])
        human = self.connect(client="procon_send")
        self.assertEqual(human.connect()["status"], "ok")
        _, held = human.command("press", {"buttons": ["a"]})
        self.assertEqual(held["status"], "ok")
        sclc = self.connect(client="switchcap-task", takeover=True)
        refused = sclc.connect()
        self.assertEqual(refused["status"], "rejected")
        self.assertEqual(refused["error"]["code"], "busy")

        def through_device(report: bytes, trace: bool = False) -> bool:
            return ProController._write_device(self.pad, report, trace)

        self.pad._fd = os.open("/dev/null", os.O_RDWR)
        self.pad._write_device = through_device
        with mock.patch.object(procon.os, "write", side_effect=OSError(19, "nodev")):
            self.assertTrue(self.wait_until(
                lambda: self.server.sclc.status()["sclc_reason"] == "link_lost:write_errno_19"))
        self.assertIn("a", self.pad.state_dict()["buttons"])
        self.assertFalse(self.server.sclc.status()["sclc_enabled"])

    def test_usb_rehandshake_neutralizes_an_sclc_hold(self) -> None:
        self.assertTrue(self.server.sclc_enable()["enabled"])
        sclc = self.connect(client="switchcap-task")
        self.assertEqual(sclc.connect()["status"], "ok")
        _, held = sclc.command("press", {"buttons": ["x"]})
        self.assertEqual(held["status"], "ok")
        self.pad._handle_usb_cmd(bytes.fromhex("8001"))
        self.assertTrue(self.wait_until(
            lambda: "x" not in self.pad.state_dict()["buttons"]))
        self.assertEqual(self.server.sclc.status()["sclc_reason"], "link_lost:usb_80_01")

    def test_new_stream_waits_for_the_link_loss_stop(self) -> None:
        started = threading.Event()
        release = threading.Event()
        original = self.server.sclc_stop

        def slow_stop(reason: str = "manual_stop") -> dict:
            started.set()
            release.wait(2.0)
            return original(reason)

        self.server.sclc_stop = slow_stop
        self.server.sclc.enable()
        self.pad._link_lost("report_stall")
        self.assertTrue(started.wait(1.0))
        self.pad._stream.clear()
        begun = procon.time.monotonic()
        thread = threading.Thread(target=self.pad._start_stream)
        thread.start()
        procon.time.sleep(0.05)
        self.assertTrue(thread.is_alive())
        self.assertFalse(self.pad.is_streaming())
        release.set()
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(procon.time.monotonic() - begun, 0.05)
        self.assertTrue(self.pad.is_streaming())


class SclcGateTests(SclcCase):
    def test_switchcap_client_is_rejected_until_enable_and_stop_interrupts_a_hold(self) -> None:
        self.pad.ownership_gate.generation_ready = False
        refused = self.server.sclc_enable()
        self.assertFalse(refused["enabled"])
        self.assertIn("continuity", refused["refused"])
        blocked = self.connect(client="switchcap-task")
        refused = blocked.connect()
        self.assertEqual(refused["status"], "rejected")
        self.assertEqual(refused["error"]["code"], "sclc_disabled")
        ui = self.connect(client="switchcap-controller-ui")
        self.assertEqual(ui.connect()["status"], "ok")
        ui.close()
        self.assertTrue(self.wait_until(lambda: self.server._control is None))

        self.pad.ownership_gate.generation_ready = True
        self.assertTrue(self.server.sclc_enable()["enabled"])
        sclc = self.connect(client="switchcap-task")
        self.assertEqual(sclc.connect()["status"], "ok")
        box: dict = {}

        def tap() -> None:
            began = procon.time.monotonic()
            try:
                _, result = sclc.command("tap", {"button": "a", "hold_ms": 1500})
                box["result"] = result
            except ConnectionError:
                # sclc_stop closes the session; whether the interrupted
                # command's reply is flushed first is a scheduling race.
                box["closed"] = True
            box["elapsed_ms"] = (procon.time.monotonic() - began) * 1000

        worker = threading.Thread(target=tap)
        worker.start()
        self.assertTrue(self.wait_until(lambda: "a" in self.pad.state_dict()["buttons"]))
        status = self.server.sclc_stop("manual_stop")
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(status["neutralized"])
        self.assertTrue("result" in box or box.get("closed"))
        self.assertLess(box["elapsed_ms"], 800)
        if "result" in box:
            self.assertLess(box["result"]["held_ms"], 800)
        self.assertEqual(self.pad.state_dict()["buttons"], [])

    def test_human_takeover_stops_sclc_and_sclc_cannot_displace_a_human(self) -> None:
        self.assertTrue(self.server.sclc_enable()["enabled"])
        sclc = self.connect(client="switchcap-task")
        self.assertEqual(sclc.connect()["status"], "ok")
        _, held = sclc.command("press", {"buttons": ["b"]})
        self.assertEqual(held["status"], "ok")
        human = self.connect(client="procon_send", takeover=True)
        self.assertEqual(human.connect()["status"], "ok")
        self.assertEqual(self.server.sclc.status()["sclc_reason"], "human_takeover")
        self.assertEqual(self.pad.state_dict()["buttons"], [])
        self.assertFalse(self.server.sclc.status()["sclc_enabled"])

        self.server.sclc.enable()
        _, again = human.command("press", {"buttons": ["a"]})
        self.assertEqual(again["status"], "ok")
        challenger = self.connect(client="switchcap-task", takeover=True)
        refused = challenger.connect()
        self.assertEqual(refused["status"], "rejected")
        self.assertEqual(refused["error"]["code"], "busy")
        self.assertIn("a", self.pad.state_dict()["buttons"])
        self.assertTrue(self.server.sclc.status()["sclc_enabled"])


class RootSocketTests(SclcCase):
    def socket_reply(self, path: str, line: str) -> dict:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.connect(path)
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

    def test_sclc_enable_on_the_socket_requires_root_and_stdin_does_not(self) -> None:
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "procon.sock")
        server = ControlServer(self.pad, path, group="", peer_uid=lambda conn: 1000)
        server.start()
        try:
            refused = self.socket_reply(path, "sclc-enable")
            self.assertFalse(refused["ok"])
            self.assertIn("requires root", refused["text"])
            self.assertFalse(self.server.sclc.status()["sclc_enabled"])
            status = self.socket_reply(path, "sclc-status")
            self.assertTrue(status["ok"])
            self.assertFalse(json.loads(status["text"])["sclc_enabled"])
            enabled = json.loads(run_cli_command(self.pad, "sclc-enable", MutationSource.STDIN))
            self.assertTrue(enabled["enabled"])
            server.peer_uid = lambda conn: 0
            stopped = self.socket_reply(path, "sclc-stop")
            self.assertTrue(stopped["ok"])
            self.assertFalse(self.server.sclc.status()["sclc_enabled"])
            root = self.socket_reply(path, "sclc-enable")
            self.assertTrue(root["ok"])
            self.assertTrue(json.loads(root["text"])["enabled"])
        finally:
            server.stop()


class InitStoreAndServiceTests(unittest.TestCase):
    def test_init_flag_refuses_existing_data_and_never_uses_the_live_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = os.path.join(directory, "procon")
            marker = os.path.join(directory, "procon.initialized")
            os.makedirs(state)
            with open(os.path.join(state, "stop-latch.a"), "w", encoding="utf-8") as handle:
                handle.write("existing\n")
            with mock.patch.object(procon, "SAFETY_STATE_DIR", state), \
                    mock.patch.object(procon, "SAFETY_MARKER_PATH", marker):
                self.assertEqual(procon.main(["--init-safety-store"]), 1)
                self.assertFalse(os.path.exists(marker))
                os.remove(os.path.join(state, "stop-latch.a"))
                os.rmdir(state)
                self.assertEqual(procon.main(["--init-safety-store"]), 0)
            self.assertTrue(os.path.isfile(marker))
            record = json.loads(Path(marker).read_text(encoding="utf-8"))
            self.assertEqual(record["state_dir"], state)
            self.assertNotEqual(record["state_dir"], "/var/lib/procon")

    def test_service_starts_protocol_v1_only(self) -> None:
        text = Path(ROOT, "procon.service").read_text(encoding="utf-8")
        starts = [line.strip() for line in text.splitlines() if line.strip().startswith("ExecStart=")]
        self.assertEqual(len(starts), 1)
        self.assertIn("--v1-listen 127.0.0.1:47800", starts[0])
        self.assertNotIn("--v1-allow-network", starts[0])
        self.assertNotIn("--v2-listen", starts[0])
        self.assertNotIn("--init-safety-store", text)

    def test_deploy_guard_rejects_a_tree_that_drops_a_protection(self) -> None:
        self.assertEqual(successor_errors(Path(ROOT)), [])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("procon.py", "protocol_v1.py", "safety.py", "procon.service", "deploy.sh"):
                (root / name).write_text(Path(ROOT, name).read_text(encoding="utf-8"), encoding="utf-8")
            script = (root / "deploy.sh").read_text(encoding="utf-8").replace(
                "python3 \"$ROOT/deploy_guard.py\"\n\n", "")
            (root / "deploy.sh").write_text(script, encoding="utf-8")
            self.assertIn("deploy.sh must run deploy_guard.py before upload", successor_errors(root))
            (root / "procon.py").write_text("lease_coordinator = LeaseCoordinator(\n", encoding="utf-8")
            self.assertTrue(any("procon.py is missing" in error for error in successor_errors(root)))


class ContinuityPreservedTests(unittest.TestCase):
    def test_startup_still_refuses_generation_14_without_a_valid_marker(self) -> None:
        from tests.test_safety import initialize_safety_state, observed_pi_store

        with tempfile.TemporaryDirectory() as directory:
            store = observed_pi_store(directory, "absent")
            gate = initialize_safety_state(ProController(reset_udc=False, verbose=False), store)
            self.assertEqual(gate.generation, 13)
            self.assertFalse(gate.generation_ready)
            self.assertTrue(gate.state.requires_human_rearm)
