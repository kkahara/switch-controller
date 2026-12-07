#!/usr/bin/env python3
"""S2: fail-closed v1 bind, token file secrecy, Unix socket group mode."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from procon import SOCKET_MODE, ControlServer
from protocol_v1 import parse_bind, parse_listen, read_token_file


class V1BindTests(unittest.TestCase):
    def test_loopback_bind_is_allowed(self) -> None:
        self.assertEqual(parse_bind("127.0.0.1:47800"), ("127.0.0.1", 47800))

    def test_network_bind_requires_opt_in(self) -> None:
        for value in ("0.0.0.0:47800", "192.168.0.252:47800"):
            with self.assertRaisesRegex(ValueError, "v1-allow-network"):
                parse_bind(value)
        self.assertEqual(parse_bind("0.0.0.0:47800", True), ("0.0.0.0", 47800))

    def test_bind_requires_explicit_ipv4_and_port(self) -> None:
        for value in ("47800", ":47800", "localhost:47800", "127.0.0.1", "127.0.0.1:0"):
            with self.assertRaises(ValueError):
                parse_bind(value)

    def test_client_parse_listen_still_accepts_remote_targets(self) -> None:
        self.assertEqual(parse_listen("192.168.0.252:47800"), ("192.168.0.252", 47800))


class TokenFileTests(unittest.TestCase):
    def test_owner_only_token_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("fixture-token-0123456789\n", encoding="utf-8")
            os.chmod(path, 0o600)
            self.assertEqual(read_token_file(str(path)), "fixture-token-0123456789")

    def test_group_or_world_readable_token_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("fixture-token-0123456789\n", encoding="utf-8")
            for mode in (0o640, 0o604, 0o644):
                os.chmod(path, mode)
                with self.assertRaisesRegex(ValueError, "group- or world-accessible"):
                    read_token_file(str(path))

    def test_symlink_token_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            link = Path(tmp) / "link"
            real.write_text("fixture-token-0123456789\n", encoding="utf-8")
            os.chmod(real, 0o600)
            os.symlink(real, link)
            with self.assertRaisesRegex(ValueError, "symlink"):
                read_token_file(str(link))


class SocketModeTests(unittest.TestCase):
    def test_default_socket_mode_is_group_restricted(self) -> None:
        self.assertEqual(SOCKET_MODE, 0o660)

    def test_control_socket_chmod_and_optional_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "procon.sock")
            server = ControlServer(mock.Mock(), path, group="")
            server.start()
            try:
                mode = stat.S_IMODE(os.stat(path).st_mode)
                self.assertEqual(mode, 0o660)
            finally:
                server.stop()

    def test_missing_socket_group_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "procon.sock")
            server = ControlServer(mock.Mock(), path, group="procon-missing-group-for-s2")
            with self.assertRaisesRegex(RuntimeError, "does not exist"):
                server.start()


if __name__ == "__main__":
    unittest.main()
