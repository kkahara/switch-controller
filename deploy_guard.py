#!/usr/bin/env python3
"""Refuse a deploy that would drop a protection present on the Pi.

deploy.sh runs this before upload. It does not connect to the Pi, restart a
service, or call initialize_store.
"""

from __future__ import annotations

import sys
from pathlib import Path


REQUIRED_SNIPPETS = {
    "procon.py": (
        "LINK_STALL_S = 0.5",
        "def _link_lost(",
        "ROOT_ONLY_COMMANDS = (\"sclc-enable\",)",
        "pad.sclc_control = v1_server",
        "--init-safety-store",
        "lease_coordinator = LeaseCoordinator(",
        "load_with_continuity()",
    ),
    "protocol_v1.py": (
        "SclcGate",
        "is_sclc_client",
        "def sclc_stop(",
        "sclc_disabled",
        "human_takeover",
    ),
    "safety.py": (
        "def load_with_continuity(",
        "def grant_is_current(",
        "def cancel_transition(",
        "class SclcGate:",
    ),
}


def successor_errors(root: Path) -> list[str]:
    errors: list[str] = []
    for name, snippets in REQUIRED_SNIPPETS.items():
        path = root / name
        if not path.is_file():
            errors.append("%s is missing" % name)
            continue
        text = path.read_text(encoding="utf-8")
        for snippet in snippets:
            if snippet not in text:
                errors.append("%s is missing %r" % (name, snippet))
    service = root / "procon.service"
    if not service.is_file():
        errors.append("procon.service is missing")
    else:
        unit = service.read_text(encoding="utf-8")
        if "/home/s3-coaching/switch-controller" in unit or "WorkingDirectory=/opt/procon/current\n" not in unit:
            errors.append("service must run from the protected release, not the deploy checkout")
        exec_lines = [line.strip() for line in unit.splitlines()
                      if line.strip().startswith("ExecStart=")]
        if len(exec_lines) != 1:
            errors.append("procon.service must contain exactly one ExecStart")
        else:
            start = exec_lines[0]
            if "--v1-listen 127.0.0.1:47800" not in start:
                errors.append("ExecStart must bind protocol v1 to loopback only")
            if "--v1-allow-network" in start:
                errors.append("base unit must not set --v1-allow-network")
            if "--v2-listen" in start or "--init-safety-store" in start or "--enable-rearm" in start:
                errors.append(
                    "ExecStart must not enable protocol v2, rearm, or initialize the store")
    deploy = root / "deploy.sh"
    if not deploy.is_file():
        errors.append("deploy.sh is missing")
    else:
        script = deploy.read_text(encoding="utf-8")
        if "initialize_store" in script or "--init-safety-store" in script:
            errors.append("deploy.sh must not initialize the live store")
        guard = script.find("deploy_guard.py")
        copy = script.find("\nssh ")
        approval = script.find('S2B_GATE_B_APPROVED:-}" != "yes"')
        if approval < 0 or copy < 0 or approval > copy:
            errors.append("deploy.sh must require S2B_GATE_B_APPROVED before upload")
        if guard < 0 or copy < 0 or guard > copy:
            errors.append("deploy.sh must run deploy_guard.py before upload")
    return errors


def main() -> int:
    errors = successor_errors(Path(__file__).resolve().parent)
    if errors:
        print("refusing deploy; this tree is not a successor of the Pi daemon:", file=sys.stderr)
        for error in errors:
            print(" - %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
