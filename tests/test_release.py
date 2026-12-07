"""S1: exercise release publication and rollback in an unprivileged temp tree."""

import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import release


ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.releases = self.base / "releases"
        self.releases.mkdir()
        self.blob = io.BytesIO()
        release.build(ROOT, self.blob)
        self.sha = hashlib.sha256(self.blob.getvalue()).hexdigest()

    def stage(self, check=lambda path: None):
        self.blob.seek(0)
        return release.stage(self.releases, self.sha, self.blob, check)

    def test_artifact_contains_runtime_and_all_regressions_but_no_checkout_extras(self):
        self.blob.seek(0)
        with tarfile.open(fileobj=self.blob) as archive:
            names = set(archive.getnames())
        self.assertIn("add_procon_gadget.sh", names)
        self.assertIn("protocol_v2.py", names)
        self.assertIn("tests/test_release.py", names)
        self.assertEqual({name for name in names if name.startswith("tests/")},
                         {p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").glob("test_*.py")})
        self.assertTrue(all(not name.startswith((".git", ".vscode", "legacy/", "scripts/"))
                            for name in names))
        self.assertNotIn("Kenji.md", names)

    def test_wrong_digest_or_failing_tests_never_publish_or_select(self):
        checks = []
        with self.assertRaises(ValueError):
            release.stage(self.releases, self.sha, io.BytesIO(b"changed"), checks.append)
        self.assertEqual(checks, [])
        def fail(path):
            self.assertTrue((path / "procon.py").is_file())
            raise RuntimeError("failed regression")
        with self.assertRaises(RuntimeError):
            self.stage(fail)
        self.assertEqual(list(self.releases.iterdir()), [])
        self.assertFalse((self.base / "current").exists())

    def test_verified_bundle_cannot_install_a_link(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            member = tarfile.TarInfo("procon.py")
            member.type = tarfile.SYMTYPE
            member.linkname = "/outside"
            archive.addfile(member)
        digest = hashlib.sha256(stream.getvalue()).hexdigest()
        stream.seek(0)
        with self.assertRaises(ValueError):
            release.stage(self.releases, digest, stream, lambda _: self.fail("ran tests"))
        self.assertEqual(list(self.releases.iterdir()), [])

    def test_select_requires_stopped_service_and_tested_release_and_rolls_back(self):
        first = self.stage()
        self.assertEqual(first, self.stage(lambda _: self.fail("retested published release")))
        for path in [first, *first.rglob("*")]:
            self.assertEqual(path.stat().st_mode & 0o022, 0)
        link = self.base / "current"
        for state in ("active", "activating", "deactivating", "reloading", ""):
            with self.assertRaises(ValueError):
                release.select(self.base, self.sha, state)
        self.assertFalse(link.exists())
        release.select(self.base, self.sha, "inactive")
        self.assertEqual(link.resolve(), first)
        # A second reviewed byte stream (tar padding is part of the digest).
        self.blob.write(b"\0" * 512)
        old, self.sha = self.sha, hashlib.sha256(self.blob.getvalue()).hexdigest()
        second = self.stage()
        self.assertNotEqual(second, first)
        self.assertEqual(link.resolve(), first)
        release.select(self.base, self.sha, "inactive")
        self.assertEqual(link.resolve(), second)
        with self.assertRaises(ValueError):
            release.select(self.base, "../current", "inactive")
        with self.assertRaises(ValueError):
            release.select(self.base, "0" * 64, "inactive")
        self.assertEqual(link.resolve(), second)
        release.select(self.base, old, "inactive")
        self.assertEqual(link.resolve(), first)

    def test_unit_executes_only_installed_code_and_keeps_v1_flags(self):
        unit = (ROOT / "procon.service").read_text()
        self.assertNotIn("/home/s3-coaching/switch-controller", unit)
        self.assertIn("WorkingDirectory=/opt/procon/current", unit)
        self.assertEqual(unit.count("/opt/procon/current/add_procon_gadget.sh"), 2)
        self.assertIn("/opt/procon/current/procon.py", unit)
        start = [line for line in unit.splitlines() if line.startswith("ExecStart=")][0]
        self.assertIn("--v1-listen 127.0.0.1:47800", start)
        self.assertNotIn("--v1-allow-network", start)

    def test_select_and_restage_refuse_a_writable_published_module(self):
        first = self.stage()
        (first / "protocol_v1.py").chmod(0o666)
        with self.assertRaisesRegex(ValueError, "unprotected"):
            release.select(self.base, self.sha, "inactive")
        with self.assertRaisesRegex(ValueError, "unprotected"):
            self.stage()
        self.assertFalse((self.base / "current").exists())

    def test_upload_cannot_install_or_contact_pi_without_existing_gate(self):
        # Exercise the actual shell entry point; never connect to a real target.
        capture = self.base / "upload.tar"
        stub = self.base / "ssh"
        stub.write_text('#!/bin/sh\ncat > "$CAPTURE"\nprintf "%s\\n" "$@"\n')
        stub.chmod(0o755)
        env = dict(os.environ, PATH=str(self.base) + ":" + os.environ["PATH"], CAPTURE=str(capture))
        for approval, args in (("no", []), ("yes", ["--install-service"])):
            env["S2B_GATE_B_APPROVED"] = approval
            p = subprocess.run(["bash", str(ROOT / "deploy.sh"), *args],
                               env=env, capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertFalse(capture.exists())
        env["S2B_GATE_B_APPROVED"] = "yes"
        p = subprocess.run(["bash", str(ROOT / "deploy.sh")], env=env, check=True,
                           capture_output=True, text=True)
        self.assertEqual(hashlib.sha256(capture.read_bytes()).hexdigest(), self.sha)
        self.assertIn(f"expected={self.sha};", p.stdout)
        self.assertNotIn("systemctl", p.stdout)
        self.assertNotIn("sudo", p.stdout)

    def test_release_regressions_run_as_unprivileged_user(self):
        with patch("release.subprocess.run") as run:
            release.check_candidate(ROOT)
        self.assertTrue(all("-u" in c.args[0] and "nobody" in c.args[0]
                            for c in run.call_args_list))
        self.assertGreaterEqual(run.call_count, 2)
