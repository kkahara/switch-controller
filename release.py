#!/usr/bin/python3 -I
"""S1 release utility. Build on a trusted workstation; stage/select as a Pi admin.

The admin installs this utility separately, not from an upload. Only published,
tested directories have digest names. Never run candidate code as root to test it.
"""
import argparse
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import tempfile


BASE = Path("/opt/procon")
MAX_BYTES = 16 * 1024 * 1024
MANIFEST = "release-files.txt"


def safe_name(name):
    return all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", p) for p in name.split("/"))


def build(root, output):
    """Regular files only, deterministic metadata; no git or host tools needed."""
    names = (root / MANIFEST).read_text().splitlines()
    if len(set(names)) != len(names) or MANIFEST not in names:
        raise ValueError("invalid release manifest")
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name in sorted(names):
            path = root / name
            if not safe_name(name) or path.resolve() != path or not path.is_file():
                raise ValueError(f"invalid manifest member: {name}")
            data = path.read_bytes()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_candidate(path):
    for args in (["deploy_guard.py"], ["procon.py", "--self-test"],
                 ["-m", "unittest", "discover", "-s", "tests"]):
        subprocess.run(["/usr/sbin/runuser", "-u", "nobody", "--", "/usr/bin/env", "-i",
                        "PATH=/usr/bin:/bin", "HOME=/nonexistent",
                        "/usr/bin/python3", "-EsB", *args], cwd=path, check=True)


def valid_digest(digest):
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("expected the SHA-256 from the trusted build workstation")


def protected_tree(directory):
    for path in (directory, *directory.rglob("*")):
        st = path.lstat()
        if (not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode))
                or st.st_uid != os.geteuid() or st.st_mode & 0o022):
            raise ValueError(f"unprotected release member: {path}")


def stage(releases, digest, stream, check):
    valid_digest(digest)
    # Snapshot before checking: an uploader cannot change the approved bytes
    # between verification, testing and publication. Never extract user-owned tar.
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("bundle too large or does not match approved SHA-256")
    final = releases / digest
    if final.is_dir() and not final.is_symlink():
        protected_tree(final)
        return final
    with tempfile.TemporaryDirectory(dir=releases, prefix=".stage-") as tmp:
        work = Path(tmp)
        work.chmod(0o755)
        candidate = work / "candidate"
        candidate.mkdir(mode=0o755)
        seen = set()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for entry in archive:
                if (not entry.isreg() or not safe_name(entry.name) or entry.name in seen
                        or not 0 <= entry.size <= len(data)):
                    raise ValueError("invalid release archive member")
                seen.add(entry.name)
                target = candidate / entry.name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as out, archive.extractfile(entry) as src:
                    out.write(src.read())
                    os.fchmod(out.fileno(), 0o755 if entry.name.endswith(".sh") else 0o644)
                    out.flush()
                    os.fsync(out.fileno())
        if MANIFEST not in seen or seen != set((candidate / MANIFEST).read_text().splitlines()):
            raise ValueError("archive does not match its release manifest")
        for directory in [candidate, *(p for p in candidate.rglob("*") if p.is_dir())]:
            directory.chmod(0o755)
            sync_dir(directory)
        check(candidate)
        candidate.rename(final)
        sync_dir(releases)
    return final


def select(base, digest, service_state):
    valid_digest(digest)
    if service_state != "inactive":
        raise ValueError("stop procon.service before changing release (including rollback)")
    relative = Path("releases") / digest
    if not (base / relative).is_dir() or (base / relative).is_symlink():
        raise ValueError("release has not passed staging")
    protected_tree(base / relative)
    # The old pointer stays intact until replace; neither release is removed.
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        link = Path(tmp) / "next"
        link.symlink_to(relative)
        os.replace(link, base / "current")
        sync_dir(base)


def secure_layout():
    # Check every ancestor before creating anything below it. In particular,
    # never follow a pre-existing symlink to a deploy-user-controlled tree.
    releases = BASE / "releases"
    for path in [*reversed(releases.parents), releases]:
        if path in (BASE, releases):
            path.mkdir(mode=0o755, exist_ok=True)
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError(f"not a protected root-owned directory: {path}")
    return releases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("build").add_argument("output", type=Path)
    for action in ("stage", "select"):
        commands.add_parser(action).add_argument("sha256")
    args = parser.parse_args()
    if args.action == "build":
        with args.output.open("xb") as out:
            build(Path(__file__).resolve().parent, out)
        print(hashlib.sha256(args.output.read_bytes()).hexdigest())
        return
    if os.geteuid() != 0:
        raise ValueError("stage/select require the separately provisioned administrator utility")
    os.umask(0o022)
    releases = secure_layout()
    if args.action == "stage":
        print(stage(releases, args.sha256, sys.stdin.buffer, check_candidate))
    else:
        state = subprocess.check_output(
            ["/usr/bin/systemctl", "show", "procon.service", "-p", "ActiveState", "--value"],
            text=True).strip()
        select(BASE, args.sha256, state)
        print(f"selected {args.sha256}; service not started")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        sys.exit(f"release refused: {exc}")
