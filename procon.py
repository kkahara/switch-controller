#!/usr/bin/env python3
"""USB HID Nintendo Switch Pro Controller emulator for a Pi Zero W gadget.

Verified on a real Switch since the `baseline-working` tag (2026-10-14).

Talks Nintendo's vendor protocol on /dev/hidg0 (64-byte reports), not a generic
HID gamepad. Handshake, subcommand stubs, SPI cal blobs, and the 203-byte
descriptor live in public dumps:

  - mzyy94 gist (gadget + simulate_procon.py + wired bypass log)
    https://gist.github.com/mzyy94/60ae253a45e2759451789a117c59acf9
  - dekuNukem USB-HID-Notes / bluetooth HID / IMU / SPI notes
    https://github.com/dekuNukem/Nintendo_Switch_Reverse_Engineering

No physical IMU: 0x30 reports pack a synthetic IMU state (persistent pitch
orientation as a 1 g gravity vector, plus gyro rate during a rotation). Default boot gadget on this Pi is still g_cdc; run this only after
add_procon_gadget.sh has bound the HID-only composite.

CLI:
    sudo python3 procon.py              # HID daemon + stdin (TTY) + Unix socket
    sudo python3 procon.py --tap a
    python3 procon.py --send 'tap a'    # client; does not open /dev/hidg0
    python3 procon_send.py tap a

Only one process may open /dev/hidg0. systemd runs this as a daemon (stdin is
EOF); button/stick commands then arrive on the Unix socket, default
/run/procon.sock (mode 0660, group procon).

API (same process, owns the gadget):
    from procon import ProController
    pad = ProController()
    pad.start()
    pad.press("A")
    pad.set_stick("left", 2048, 4095)
    pad.tap("B", 0.15)
    pad.release("A")

API (second process, talks to the daemon socket):
    from procon import ProconClient
    ProconClient().tap("a")
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import select
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
from typing import Dict, Iterable, Optional, Tuple

from safety import (
    MAX_AUTHORITY_GENERATION,
    MutationSource,
    OwnershipDenied,
    OwnershipGate,
    SafetyState,
    SafetyStateError,
    StopMarkerStore,
)

HIDG_DEFAULT = "/dev/hidg0"
SOCKET_DEFAULT = "/run/procon.sock"
# Group-restricted control channel (see docs/S2_NETWORK.md). Create group
# `procon` and add accounts that may drive the pad before activation.
SOCKET_MODE = 0o660
SOCKET_GROUP = "procon"
SAFETY_STATE_DIR = "/var/lib/procon"
SAFETY_MARKER_PATH = "/var/lib/procon.initialized"
REPORT_SIZE = 64
STICK_CENTER = 0x800  # 2048; 12-bit neutral
STICK_MAX = 0xFFF
ACCEL_1G = 4096  # uncalibrated counts per g (hid-nintendo / dekuNukem)
USB_INTERVAL_S = 0.008  # HID bInterval 8 on full-speed → ~125 Hz
# SCLC link-loss STOP: no 0x30 report delivered for this long while streaming.
LINK_STALL_S = 0.5
# A new stream waits this long for a link-loss STOP before neutralizing directly.
LINK_STOP_WAIT_S = 2.0
# Unix-socket commands only a root peer (SO_PEERCRED uid 0) may run.
ROOT_ONLY_COMMANDS = ("sclc-enable",)

# Public wired Pro dump (mzyy94 bypass_procon_log): Nintendo OUI 04:03:D6.
MAC_BE = bytes.fromhex("0403d61d861f")
MAC_LE = MAC_BE[::-1]

# Battery full + USB-powered Pro (protocol plan). Charging Grip bit is separate.
BATTERY_USB_PRO = 0x81

# Gist idle sticks + vibration byte (near-center 12-bit pack).
IDLE_LEFT = bytes.fromhex("f8d77a")
IDLE_RIGHT = bytes.fromhex("22c87b")
VIBRATION_IDLE = 0x0C

# Firmware 3.72 / type Pro / unknown 0x02 from the wired dump device-info reply.
FW_VERSION = bytes.fromhex("0348")

# ---------------------------------------------------------------------------
# SPI flash stubs (sparse 0xFF image). Addresses from dekuNukem spi_flash_notes
# and hid-nintendo; payloads from mzyy94 simulate_procon.py / bypass log, plus
# dekuNukem's published factory IMU sample at 0x6020.
# ---------------------------------------------------------------------------

SPI_FLASH_SIZE = 0x10000


def _le_s16_xyz(*values: int) -> bytes:
    return struct.pack("<%dh" % len(values), *values)


def build_spi_flash() -> bytearray:
    flash = bytearray(b"\xff" * SPI_FLASH_SIZE)

    def put(addr: int, data: bytes) -> None:
        flash[addr : addr + len(data)] = data

    # 0x6000 serial: unset (first byte >= 0x80 / all 0xFF)
    put(0x6000, b"\xff" * 16)
    put(0x6012, b"\x03")  # Pro Controller
    put(0x6013, b"\xa0")
    put(0x601B, b"\x01")  # use SPI colors

    # 0x6020 factory IMU (24 bytes). dekuNukem sample, stored little-endian:
    # acc origin FFB0 FEB9 00E0, acc coeff 4000, gyro origin 000E FFDF FFD0,
    # gyro coeff 343B (±2000 dps uncalibrated).
    put(
        0x6020,
        _le_s16_xyz(
            -80,
            -327,
            224,
            0x4000,
            0x4000,
            0x4000,
            14,
            -33,
            -48,
            0x343B,
            0x343B,
            0x343B,
        ),
    )

    # 0x603D factory stick cal (mzyy94). Left 9 + right 9.
    put(0x603D, bytes.fromhex("ba156211b87f29065b"))
    put(0x6046, bytes.fromhex("ffe77e0e36569e8560"))
    put(0x604F, b"\xff")
    # Body/button colors from the real wired dump (grey / white), not invented.
    put(0x6050, bytes.fromhex("323232"))
    put(0x6053, bytes.fromhex("ffffff"))
    put(0x6056, bytes.fromhex("ffffff"))
    put(0x6059, bytes.fromhex("ffffff"))

    # 0x6080 factory sensor + stick params (mzyy94 / Pro horizontal offsets
    # FD50,0000,0FC6 match dekuNukem Pro defaults).
    put(0x6080, bytes.fromhex("50fd0000c60f0f30619630f3d41454411554c7799c333663"))
    put(0x6098, bytes.fromhex("0f30619630f3d41454411554c7799c333663"))

    # 0x8010 user stick cal unused (0xFF). 0x8026 magic B2A1 → user IMU present,
    # as in the wired 0x8010 length-0x18 read that ended ...ffff b2a1.
    put(0x8010, b"\xff" * 22)
    put(0x8026, bytes.fromhex("b2a1"))
    put(0x8028, bytes.fromhex("beff3e00f001004000400040fefffeff0800e73be73be73b"))
    return flash


# Button name → (byte index in the 3-byte Nintendo map, bit).
# Byte 0 = report[3] Y X B A SR SL R ZR
# Byte 1 = report[4] Minus Plus R-Stick L-Stick Home Capture — ChargingGrip
# Byte 2 = report[5] Down Up Right Left SR SL L ZL
BUTTONS: Dict[str, Tuple[int, int]] = {
    "y": (0, 0x01),
    "x": (0, 0x02),
    "b": (0, 0x04),
    "a": (0, 0x08),
    "r-sr": (0, 0x10),
    "r-sl": (0, 0x20),
    "r": (0, 0x40),
    "zr": (0, 0x80),
    "minus": (1, 0x01),
    "plus": (1, 0x02),
    "rstick": (1, 0x04),
    "lstick": (1, 0x08),
    "home": (1, 0x10),
    "capture": (1, 0x20),
    "charging": (1, 0x80),
    "down": (2, 0x01),
    "up": (2, 0x02),
    "right": (2, 0x04),
    "left": (2, 0x08),
    "l-sr": (2, 0x10),
    "l-sl": (2, 0x20),
    "l": (2, 0x40),
    "zl": (2, 0x80),
}

DPAD = ("up", "down", "left", "right")
ALIASES = {
    "+": "plus",
    "-": "minus",
    "select": "minus",
    "start": "plus",
    "l3": "lstick",
    "r3": "rstick",
    "zl": "zl",
    "zr": "zr",
    "screenshot": "capture",
}


def normalize_button(name: str) -> str:
    key = name.strip().lower()
    key = ALIASES.get(key, key)
    if key not in BUTTONS:
        raise KeyError("unknown button %r; known: %s" % (name, ", ".join(sorted(BUTTONS))))
    return key


def pack_stick(x: int, y: int) -> bytes:
    x &= 0xFFF
    y &= 0xFFF
    return bytes((x & 0xFF, (x >> 8) | ((y & 0x0F) << 4), (y >> 4) & 0xFF))


def unpack_stick(data: bytes) -> Tuple[int, int]:
    horizontal = data[0] | ((data[1] & 0x0F) << 8)
    vertical = (data[1] >> 4) | (data[2] << 4)
    return horizontal, vertical


def parse_axis(value: str) -> int:
    """Accept 0..4095 raw, or a float in -1.0..1.0 (0 = center).

    Integers whose abs is <= 1 are treated as normalized so `stick l 0 1`
    means full up, not raw (0, 1). Use 0..4095 for raw.
    """
    text = value.strip()
    if "." in text:
        f = float(text)
        return max(0, min(STICK_MAX, int(round(STICK_CENTER + f * (STICK_CENTER - 1)))))
    n = int(text, 0)
    if n in (-1, 0, 1):
        return max(0, min(STICK_MAX, int(round(STICK_CENTER + n * (STICK_CENTER - 1)))))
    return max(0, min(STICK_MAX, n))


def pack_imu_sample(ax: int, ay: int, az: int, gx: int, gy: int, gz: int) -> bytes:
    return struct.pack("<6h", ax, ay, az, gx, gy, gz)


# Gyro counts per degree/second from the factory coefficient at SPI 0x6020
# (0x343B over the 936 dps reference used by hid-nintendo).
GYRO_COUNTS_PER_DPS = 0x343B / 936.0
GYRO_MAX_RAW = 32767
PITCH_ROTATION_MAX_DEG = 90.0
PITCH_ROTATION_MS = (50, 2000)


def gravity_for_pitch(pitch_deg: float) -> Tuple[int, int, int]:
    """Accelerometer gravity vector for a controller pitched about sensor Y.

    Pitch 0 is gravity on +Z. Positive pitch moves gravity toward +X, the
    direction the Switch has been observed to read as tilting up.
    """
    radians = math.radians(pitch_deg)
    return (
        int(round(math.sin(radians) * ACCEL_1G)),
        0,
        int(round(math.cos(radians) * ACCEL_1G)),
    )


def gyro_raw_for_rate(rate_dps: float) -> int:
    return max(-GYRO_MAX_RAW, min(GYRO_MAX_RAW, int(round(rate_dps * GYRO_COUNTS_PER_DPS))))


class SyntheticImu:
    """Persistent controller orientation plus angular velocity.

    Orientation and angular velocity are separate: a rotation emits a
    constant gyro pitch rate while orientation advances over its duration,
    then the rate returns to zero and the final orientation persists.
    """

    def __init__(self) -> None:
        self.pitch_deg = 0.0
        self._motion: Optional[Tuple[int, int, float, float]] = None

    def reset(self) -> None:
        self.pitch_deg = 0.0
        self._motion = None

    def start_rotation(self, delta_deg: float, duration_ms: int, now_ns: int) -> None:
        self.settle(now_ns)
        self._motion = (now_ns, duration_ms * 1_000_000, self.pitch_deg, float(delta_deg))

    def settle(self, now_ns: int) -> None:
        """Finish a rotation whose duration has elapsed."""
        if self._motion is not None and now_ns - self._motion[0] >= self._motion[1]:
            self.finish()

    def finish(self) -> None:
        if self._motion is not None:
            self.pitch_deg = self._motion[2] + self._motion[3]
            self._motion = None

    def sample(self, now_ns: int) -> Tuple[float, float]:
        """(pitch_deg, pitch_rate_dps) at now_ns."""
        self.settle(now_ns)
        if self._motion is None:
            return self.pitch_deg, 0.0
        start_ns, duration_ns, start_pitch, delta = self._motion
        frac = (now_ns - start_ns) / duration_ns
        return start_pitch + delta * frac, delta / (duration_ns / 1e9)

    @property
    def moving(self) -> bool:
        return self._motion is not None

    def report_bytes(self, now_ns: int) -> bytes:
        pitch, rate = self.sample(now_ns)
        ax, ay, az = gravity_for_pitch(pitch)
        return pack_imu_sample(ax, ay, az, 0, gyro_raw_for_rate(rate), 0) * 3


class InputReport(bytes):
    """Immutable input bytes tagged at packing time; never retag a stale report."""

    def __new__(cls, data: bytes, epoch: int, state_gen: int):
        result = super().__new__(cls, data)
        result.epoch = epoch
        result.state_gen = state_gen
        return result


class ProController:
    """Nintendo 0x80/0x81 handshake then 0x30 input stream on a hidg device."""

    def __init__(
        self,
        device: str = HIDG_DEFAULT,
        stream_hz: float = 1.0 / USB_INTERVAL_S,
        verbose: bool = True,
        reset_udc: bool = True,
        gadget_path: str = "/sys/kernel/config/usb_gadget/procon",
        ownership_gate: Optional[OwnershipGate] = None,
    ) -> None:
        self.device = device
        self.stream_period = 1.0 / stream_hz if stream_hz else USB_INTERVAL_S
        self.verbose = verbose
        self.reset_udc_on_start = reset_udc
        self.gadget_path = gadget_path
        self.ownership_gate = ownership_gate or OwnershipGate(
            SafetyState(0, True, "uninitialized")
        )

        self._fd: Optional[int] = None
        self._lock = threading.RLock()
        self._tx_epoch = 0
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._stream = threading.Event()
        self._threads: list[threading.Thread] = []
        self._rumble_last_log = 0.0
        self._rumble_suppressed = 0
        self._stream_report_logged = False
        self.link_stall_s = LINK_STALL_S
        self._last_report_ok = time.monotonic()
        self._link_stop_lock = threading.Lock()
        self._link_stop_thread: Optional[threading.Thread] = None

        self.timer = 0
        self.buttons = bytearray(3)
        self.buttons[1] = 0x80  # Charging Grip, as in wired idle dumps
        self.lx = self.ly = self.rx = self.ry = STICK_CENTER
        # Seed sticks from the public idle pack so first frames match the gist.
        self.lx, self.ly = unpack_stick(IDLE_LEFT)
        self.rx, self.ry = unpack_stick(IDLE_RIGHT)
        self.imu_enabled = False
        self.imu = SyntheticImu()
        self.player_lights = 0x00
        self.spi = build_spi_flash()

        # Serializes every command source (stdin, Unix socket, protocol v1).
        self.command_lock = threading.RLock()
        # Protocol v1 server owning the runtime SCLC gate (None: no SCLC path).
        self.sclc_control = None
        self.started_mono_ns = time.monotonic_ns()
        # state_gen bumps on every input change; report_seq counts successful
        # 0x30 writes and reported_gen is the newest state_gen they carried.
        self.state_gen = 0
        self.report_seq = 0
        self.reported_gen = 0
        self._report_cond = threading.Condition()
        self.neutral_write_evidence: Optional[dict] = None

    def log(self, *args) -> None:
        if self.verbose:
            print(*args, flush=True)

    def log_always(self, *args) -> None:
        print(*args, flush=True)

    # --- public input API -------------------------------------------------

    def press(self, *names: str) -> None:
        keys = [BUTTONS[normalize_button(name)] for name in names]
        with self.ownership_gate.mutation(), self._lock:
            for idx, bit in keys:
                self.buttons[idx] |= bit
            self.state_gen += 1

    def release(self, *names: str) -> None:
        keys = [BUTTONS[normalize_button(name)] for name in names]
        with self.ownership_gate.mutation(), self._lock:
            for idx, bit in keys:
                self.buttons[idx] &= ~bit
            self.state_gen += 1

    def release_all(self, keep_charging_grip: bool = True) -> None:
        with self.ownership_gate.mutation(), self._lock:
            grip = self.buttons[1] & 0x80 if keep_charging_grip else 0
            self.buttons[0] = 0
            self.buttons[1] = grip
            self.buttons[2] = 0
            self.state_gen += 1

    def neutral(self) -> None:
        """Release every button, center sticks, and reset the synthetic IMU to
        zero orientation with zero angular velocity."""
        with self.ownership_gate.neutralization(), self._lock:
            grip = self.buttons[1] & 0x80
            self.buttons[0] = 0
            self.buttons[1] = grip
            self.buttons[2] = 0
            self.lx = self.ly = self.rx = self.ry = STICK_CENTER
            self.imu.reset()
            self.state_gen += 1

    def current_gen(self) -> int:
        with self._lock:
            return self.state_gen

    def _fence_neutral(self, transition, preserved_error: str, timeout: float) -> dict:
        """Run one priority neutral inside an already-defined gate transition."""
        if not self._write_lock.acquire(timeout=timeout):
            with transition() as enforce:
                if enforce:
                    with self._lock:
                        self._tx_epoch += 1
                        self.neutral()
                        self._neutral_stop_gen = self.state_gen
                        self.neutral_write_evidence = None
            return {"activated": False, "internal_neutral": bool(enforce),
                    "error": "hid_fence_timeout"}
        try:
            with transition() as enforce:
                if not enforce:
                    return {"activated": False, "internal_neutral": False,
                            "error": preserved_error}
                activation_ns = time.monotonic_ns()
                with self._lock:
                    self._tx_epoch += 1
                    self.neutral()
                    self._neutral_stop_gen = self.state_gen
                    self.neutral_write_evidence = None
                    neutral_ns = time.monotonic_ns()
                    generation = self.ownership_gate.generation
                return {"activated": True, "internal_neutral": True,
                        "generation": generation, "tx_epoch": self._tx_epoch,
                        "pi_activated_mono_ns": activation_ns,
                        "pi_neutral_mono_ns": neutral_ns,
                        "neutral_state_gen": self._neutral_stop_gen}
        finally:
            self._write_lock.release()

    def activate_emergency_stop(self, timeout: float = 0.1, cause: str = "emergency_stop") -> dict:
        """Fence HID writes before activation; a stuck kernel write is degraded."""
        return self._fence_neutral(
            lambda: self.ownership_gate.stop_transition(cause), "human_owner_active", timeout)

    def activate_task_cancel(self, timeout: float = 0.1) -> dict:
        """Priority neutral for one task. Does not set the durable stop latch."""
        return self._fence_neutral(
            self.ownership_gate.cancel_transition, "cancel_not_owner", timeout)

    def is_streaming(self) -> bool:
        return self._stream.is_set()

    def wait_reported(self, gen: int, timeout: float) -> Optional[int]:
        """report_seq of the first 0x30 write carrying state_gen >= gen, or None."""
        with self._report_cond:
            if self._report_cond.wait_for(lambda: self.reported_gen >= gen, timeout):
                return self.report_seq
            return None

    def state_dict(self) -> Dict[str, object]:
        with self._lock:
            pressed = [
                name
                for name, (idx, bit) in BUTTONS.items()
                if name != "charging" and self.buttons[idx] & bit
            ]
            sticks = (self.lx, self.ly, self.rx, self.ry)
            imu = self.imu_enabled
            pitch, rate = self.imu.sample(time.monotonic_ns())
            lights = self.player_lights
        with self._report_cond:
            seq = self.report_seq
        return {
            "buttons": sorted(pressed),
            "sticks_raw": {"l": [sticks[0], sticks[1]], "r": [sticks[2], sticks[3]]},
            "stream": "on" if self.is_streaming() else "off",
            "imu": imu,
            "imu_pitch_deg": round(pitch, 3),
            "imu_pitch_rate_dps": round(rate, 3),
            "player_lights": lights,
            "report_seq": seq,
        }

    def tap(self, name: str, hold_s: float = 0.12) -> None:
        self.press(name)
        time.sleep(hold_s)
        self.release(name)

    def set_dpad(self, direction: Optional[str]) -> None:
        target = None
        if direction:
            key = normalize_button(direction)
            if key not in DPAD:
                raise KeyError("not a d-pad direction: %r" % direction)
            target = BUTTONS[key]
        with self.ownership_gate.mutation(), self._lock:
            for name in DPAD:
                _, bit = BUTTONS[name]
                self.buttons[2] &= ~bit
            if target:
                self.buttons[target[0]] |= target[1]
            self.state_gen += 1

    def set_stick(self, which: str, x: int, y: int) -> None:
        x = max(0, min(STICK_MAX, int(x)))
        y = max(0, min(STICK_MAX, int(y)))
        with self.ownership_gate.mutation(), self._lock:
            if which.lower() in ("l", "left"):
                self.lx, self.ly = x, y
            elif which.lower() in ("r", "right"):
                self.rx, self.ry = x, y
            else:
                raise KeyError("stick must be left or right, got %r" % which)
            self.state_gen += 1

    def center_sticks(self) -> None:
        self.set_stick("left", STICK_CENTER, STICK_CENTER)
        self.set_stick("right", STICK_CENTER, STICK_CENTER)

    def start_pitch_rotation(self, delta_deg: float, duration_ms: int) -> Tuple[float, float]:
        """Begin a constant-rate pitch rotation; returns (start_pitch, rate_dps)."""
        with self.ownership_gate.mutation(), self._lock:
            now = time.monotonic_ns()
            start = self.imu.sample(now)[0]
            self.imu.start_rotation(delta_deg, duration_ms, now)
            self.state_gen += 1
        return start, delta_deg / (duration_ms / 1000.0)

    def finish_pitch_rotation(self) -> float:
        """Settle an elapsed rotation so the final orientation is reported."""
        with self.ownership_gate.mutation(), self._lock:
            self.imu.finish()
            self.state_gen += 1
            return self.imu.pitch_deg

    def snapshot(self) -> str:
        with self._lock:
            return (
                "buttons=%02x %02x %02x sticks=L(%d,%d) R(%d,%d) imu=%s pitch=%.1f stream=%s"
                % (
                    self.buttons[0],
                    self.buttons[1],
                    self.buttons[2],
                    self.lx,
                    self.ly,
                    self.rx,
                    self.ry,
                    "on" if self.imu_enabled else "off",
                    self.imu.pitch_deg,
                    "on" if self._stream.is_set() else "off",
                )
            )

    # --- report packing ---------------------------------------------------

    def _input_prefix(self) -> bytes:
        """11-byte body used in both 0x21 replies and 0x30 (battery..vibration)."""
        with self._lock:
            body = bytearray(11)
            body[0] = BATTERY_USB_PRO
            body[1:4] = self.buttons
            body[4:7] = pack_stick(self.lx, self.ly)
            body[7:10] = pack_stick(self.rx, self.ry)
            body[10] = VIBRATION_IDLE
            return bytes(body)

    def pack_0x30(self) -> bytes:
        with self._lock:
            return InputReport(self._pack_0x30(), self._tx_epoch, self.state_gen)

    def _pack_0x30(self) -> bytes:
        rpt = bytearray(REPORT_SIZE)
        rpt[0] = 0x30
        rpt[1] = self.timer & 0xFF
        prefix = self._input_prefix()
        rpt[2:13] = prefix
        with self._lock:
            if self.imu_enabled:
                rpt[13:49] = self.imu.report_bytes(time.monotonic_ns())
        # else leave zeros in 13–48 (IMU disabled)
        return bytes(rpt)

    def pack_0x21(self, ack: int, subcmd: int, payload: bytes = b"") -> bytes:
        with self._lock:
            return InputReport(self._pack_0x21(ack, subcmd, payload), self._tx_epoch, self.state_gen)

    def _pack_0x21(self, ack: int, subcmd: int, payload: bytes = b"") -> bytes:
        rpt = bytearray(REPORT_SIZE)
        rpt[0] = 0x21
        rpt[1] = self.timer & 0xFF
        rpt[2:13] = self._input_prefix()
        rpt[13] = ack
        rpt[14] = subcmd
        payload = payload[: REPORT_SIZE - 15]
        rpt[15 : 15 + len(payload)] = payload
        return bytes(rpt)

    def pack_0x81(self, cmd: int, payload: bytes = b"") -> bytes:
        rpt = bytearray(REPORT_SIZE)
        rpt[0] = 0x81
        rpt[1] = cmd
        payload = payload[: REPORT_SIZE - 2]
        rpt[2 : 2 + len(payload)] = payload
        return bytes(rpt)

    def _write(self, report: bytes, trace: bool = False) -> bool:
        # Transmission admission is linearized by _write_lock. Stop takes this
        # fence before its short gate/pad transition. USB I/O holds only this
        # dedicated fence, never the mutation guard or pad-state lock.
        with self._write_lock:
            if report and report[0] in (0x30, 0x21):
                with self._lock:
                    if not isinstance(report, InputReport) or report.epoch != self._tx_epoch:
                        return False
            written = self._write_device(report, trace)
            if report and report[0] == 0x30 and not written and self._stream.is_set() \
                    and not self._stop.is_set() \
                    and time.monotonic() - self._last_report_ok >= self.link_stall_s:
                self._link_lost("report_stall")
            if written and report[0] == 0x30:
                self._last_report_ok = time.monotonic()
                with self._report_cond:
                    self.report_seq += 1
                    self.reported_gen = report.state_gen
                    if getattr(self, "_neutral_stop_gen", None) == report.state_gen:
                        self.neutral_write_evidence = {
                            "report_seq": self.report_seq, "state_gen": report.state_gen,
                            "pi_write_mono_ns": time.monotonic_ns(), "tx_epoch": report.epoch,
                        }
                    self._report_cond.notify_all()
            return written

    def _write_device(self, report: bytes, trace: bool = False) -> bool:
        if self._fd is None:
            if trace:
                self.log("TX dropped (hidg closed):", report.hex())
            return False
        buf = report if len(report) == REPORT_SIZE else (report + bytes(REPORT_SIZE - len(report)))[:REPORT_SIZE]
        try:
            written = os.write(self._fd, buf)
            if written != REPORT_SIZE:
                if trace:
                    self.log("TX short %d/%d: %s" % (written, REPORT_SIZE, buf.hex()))
                return False
            if trace:
                self.log("TX", buf.hex())
            return True
        except BlockingIOError:
            if trace:
                self.log("TX dropped (IN endpoint not ready):", buf.hex())
            return False
        except OSError as exc:
            # 108 ENOTCONN / 107 ENOTCONN-ish / 19 ENODEV / 32 EPIPE: no USB host
            # yet (unplugged) or the Switch dropped the gadget.
            if exc.errno in (19, 32, 107, 108, 113):
                if trace:
                    self.log("TX failed errno %d: %s" % (exc.errno, buf.hex()))
                self._link_lost("write_errno_%d" % exc.errno)
                return False
            self.log("write error:", exc)
            return False

    def _bump_timer(self) -> None:
        self.timer = (self.timer + 1) & 0xFF

    # --- SCLC link-loss STOP ------------------------------------------------

    def _link_lost(self, cause: str) -> None:
        """Latched SCLC STOP when the USB link drops or the host re-handshakes.

        Runs the v1 server's sclc_stop on its own thread so HID threads never
        wait for command_lock; a new stream waits for it (_await_link_stop).
        Human sessions and their input are left alone, as with sclc-stop.
        Called under _write_lock: sclc_engaged() may take only the v1 session
        lock and the SclcGate lock, and neither may be held while writing HID.
        """
        control = self.sclc_control
        if control is None:
            return
        with self._link_stop_lock:
            running = self._link_stop_thread
            if running is not None and running.is_alive():
                return
            if not control.sclc_engaged():
                return
            thread = threading.Thread(target=control.sclc_stop, args=("link_lost:" + cause,),
                                      name="sclc-link-stop", daemon=True)
            self._link_stop_thread = thread
            thread.start()
        self._log_after_stop("SCLC link lost (%s): stopping SCLC" % cause)

    def _await_link_stop(self) -> None:
        """Hold a new 0x30 stream until any link-loss STOP has neutralized."""
        thread = self._link_stop_thread
        if thread is None or not thread.is_alive():
            return
        thread.join(LINK_STOP_WAIT_S)
        if thread.is_alive():
            self.neutral()
            self._log_after_stop("SCLC link-loss STOP still running; neutralized before streaming")

    def _log_after_stop(self, message: str) -> None:
        # Stdout (journald) may fail or block; the STOP has already been started.
        try:
            self.log_always(message)
        except (OSError, ValueError):
            pass

    def _start_stream(self) -> None:
        self._await_link_stop()
        self._last_report_ok = time.monotonic()
        self._stream_report_logged = False
        self._stream.set()

    # --- USB init 0x80 / 0x81 ---------------------------------------------

    def _handle_usb_cmd(self, data: bytes) -> None:
        if len(data) < 2:
            return
        cmd = data[1]
        if cmd in (0x01, 0x02, 0x03, 0x05):
            # The host (re)negotiating means the link was (re)established.
            try:
                self._handle_usb_handshake(cmd, data)
            finally:
                self._link_lost("usb_80_%02x" % cmd)
            return
        self._handle_usb_handshake(cmd, data)

    def _handle_usb_handshake(self, cmd: int, data: bytes) -> None:
        if cmd == 0x01:
            # 81 01 00 03 + MAC little-endian (wired dump). Type 03 = Pro.
            self._write(
                self.pack_0x81(0x01, bytes([0x00, 0x03]) + MAC_LE),
                trace=True,
            )
            self.log("USB 80 01 connection status → 81 01 Pro + MAC")
        elif cmd == 0x02:
            self._write(self.pack_0x81(0x02), trace=True)
            self.log("USB 80 02 handshake → 81 02")
        elif cmd == 0x03:
            self._write(self.pack_0x81(0x03), trace=True)
            self.log("USB 80 03 baud → 81 03")
        elif cmd == 0x04:
            self.log_always("USB 80 04 force USB HID — starting 0x30 stream")
            self._start_stream()
        elif cmd == 0x05:
            # nscon stops reports here. A new 80 04 starts a fresh stream.
            self._stream.clear()
            self._stream_report_logged = False
            self.log_always("USB 80 05 allow BT timeout — stopped 0x30 stream")
        else:
            self.log("USB 80 %02x unhandled: %s" % (cmd, data[:16].hex()))

    def _spi_read(self, addr: int, length: int) -> bytes:
        length = max(0, min(0x1D, length))
        if addr < 0 or addr >= SPI_FLASH_SIZE:
            return b"\xff" * length
        end = min(SPI_FLASH_SIZE, addr + length)
        data = bytes(self.spi[addr:end])
        if len(data) < length:
            data += b"\xff" * (length - len(data))
        return data

    def _handle_subcommand(self, data: bytes) -> None:
        if len(data) < 11:
            return
        sub = data[10]
        arg = data[11] if len(data) > 11 else 0

        if sub == 0x01:
            self._write(self.pack_0x21(0x81, sub, bytes([0x03])), trace=True)
        elif sub == 0x02:
            # Device info: FW, type 03 Pro, 0x02, MAC big-endian.
            # Trailing 03 01 copied from the wired dump (dekuNukem lists 01 01).
            payload = FW_VERSION + bytes([0x03, 0x02]) + MAC_BE + bytes([0x03, 0x01])
            self._write(self.pack_0x21(0x82, sub, payload), trace=True)
            self.log("sub 0x02 device info")
        elif sub == 0x03:
            self._write(self.pack_0x21(0x80, sub), trace=True)
            self.log("sub 0x03 input mode %02x" % arg)
            if arg == 0x30:
                self._start_stream()
        elif sub == 0x04:
            self._write(self.pack_0x21(0x83, sub, bytes(14)), trace=True)
        elif sub == 0x08:
            self._write(self.pack_0x21(0x80, sub), trace=True)
        elif sub == 0x10:
            addr = int.from_bytes(data[11:15], "little") if len(data) >= 15 else 0
            length = data[15] if len(data) > 15 else 0
            blob = self._spi_read(addr, length)
            # Echo address (u32 LE) + length + payload. ACK 0x90.
            payload = addr.to_bytes(4, "little") + bytes([length]) + blob
            self._write(self.pack_0x21(0x90, sub, payload), trace=True)
            self.log("SPI read @0x%04x len %d" % (addr, length))
        elif sub == 0x11:
            self._write(self.pack_0x21(0x80, sub, bytes([0x01])), trace=True)  # write-protected
        elif sub == 0x12:
            self._write(self.pack_0x21(0x80, sub, bytes([0x01])), trace=True)
        elif sub == 0x21:
            self._write(
                self.pack_0x21(0xA0, sub, bytes.fromhex("0100ff0003000501")),
                trace=True,
            )
        elif sub == 0x30:
            self.player_lights = arg
            self._write(self.pack_0x21(0x80, sub), trace=True)
            self.log("player lights %02x" % arg)
        elif sub == 0x31:
            self._write(
                self.pack_0x21(0xB0, sub, bytes([self.player_lights])),
                trace=True,
            )
        elif sub == 0x38:
            self._write(self.pack_0x21(0x80, sub), trace=True)
        elif sub == 0x40:
            with self._lock:
                self.imu_enabled = arg == 0x01
                enabled = self.imu_enabled
            self._write(self.pack_0x21(0x80, sub), trace=True)
            self.log("IMU %s" % ("enable" if enabled else "disable"))
        elif sub == 0x41:
            self._write(self.pack_0x21(0x80, sub), trace=True)
        elif sub == 0x48:
            self._write(self.pack_0x21(0x80, sub), trace=True)
            self.log("vibration enable arg %02x" % arg)
        elif sub == 0x50:
            self._write(
                self.pack_0x21(0xD0, sub, bytes.fromhex("9006")),
                trace=True,
            )
        else:
            # Unused: ACK 0x80 + 0x03 (dekuNukem).
            self._write(
                self.pack_0x21(0x80, sub, bytes([0x03])),
                trace=True,
            )
            self.log("sub 0x%02x stub-ACK" % sub)

    def _log_host(self, data: bytes) -> None:
        """Log every host report; coalesce only high-rate 0x10 rumble."""
        if not self.verbose:
            return
        if data[0] != 0x10:
            self.log("RX", data.hex())
            return
        now = time.monotonic()
        if self._rumble_last_log == 0.0 or now - self._rumble_last_log >= 1.0:
            suffix = ""
            if self._rumble_suppressed:
                suffix = " (%d additional 0x10 reports suppressed)" % self._rumble_suppressed
            self.log("RX", data.hex() + suffix)
            self._rumble_last_log = now
            self._rumble_suppressed = 0
        else:
            self._rumble_suppressed += 1

    def _handle_host(self, data: bytes) -> None:
        if not data:
            return
        self._log_host(data)
        rid = data[0]
        if rid == 0x80:
            self._handle_usb_cmd(data)
        elif rid == 0x01:
            self._handle_subcommand(data)
        elif rid == 0x10:
            pass  # rumble only
        elif rid in (0x00,):
            pass
        else:
            self.log("host report %02x: %s" % (rid, data[:20].hex()))

    # --- gadget / threads -------------------------------------------------

    def _reset_udc(self) -> None:
        udc_file = os.path.join(self.gadget_path, "UDC")
        if not os.path.exists(udc_file):
            return
        self.log("rebind UDC before opening hidg0 (working-gist ordering)")
        try:
            with open(udc_file, "w") as fh:
                fh.write("\n")
            time.sleep(0.15)
            udcs = os.listdir("/sys/class/udc")
            if udcs:
                with open(udc_file, "w") as fh:
                    fh.write(udcs[0] + "\n")
            # Match the working gist: let enumeration settle, then open hidg0.
            # Host OUT reports queue until the reader starts.
            time.sleep(0.5)
        except OSError as exc:
            self.log("UDC reset failed:", exc)

    def start(self) -> None:
        if self._fd is not None:
            return
        self._stop.clear()
        self._stream.clear()
        if self.reset_udc_on_start:
            # Reset before opening hidg0 or starting threads. Closing/reopening
            # a live fd while its reader and streamer run races both threads.
            self._reset_udc()
        flags = os.O_RDWR
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        self._fd = None
        last_err: Optional[OSError] = None
        for _ in range(20):
            try:
                self._fd = os.open(self.device, flags)
                break
            except OSError as exc:
                last_err = exc
                time.sleep(0.05)
        if self._fd is None:
            raise last_err if last_err else OSError("cannot open %s" % self.device)
        self._start_threads()
        self.log("listening on %s" % self.device)

    def _start_threads(self) -> None:
        reader = threading.Thread(target=self._read_loop, name="hidg-read", daemon=True)
        streamer = threading.Thread(target=self._stream_loop, name="hidg-0x30", daemon=True)
        self._threads = [reader, streamer]
        reader.start()
        streamer.start()

    def stop(self) -> None:
        self._stop.set()
        self._stream.clear()
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            fd = self._fd
            if fd is None:
                time.sleep(0.05)
                continue
            try:
                ready, _, _ = select.select([fd], [], [], 0.1)
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            if not ready:
                continue
            try:
                data = os.read(fd, 128)
            except BlockingIOError:
                continue
            except OSError:
                time.sleep(0.05)
                continue
            if data:
                self._handle_host(data)

    def _stream_loop(self) -> None:
        while not self._stop.is_set():
            if not self._stream.wait(0.1):
                continue
            self._bump_timer()
            first = not self._stream_report_logged
            self._write(self.pack_0x30(), trace=first)
            self._stream_report_logged = True
            time.sleep(self.stream_period)


HELP_TEXT = (
    "commands:\n"
    "  press a b x y l r zl zr plus minus home capture up down left right\n"
    "  release <btn...> | releaseall\n"
    "  tap <btn> [seconds]\n"
    "  dpad up|down|left|right|clear\n"
    "  stick l|r <x> <y>     # raw 0..4095 or float -1..1\n"
    "  center\n"
    "  hold <btn> <seconds>\n"
    "  neutral               # release all, center sticks, zero IMU orientation\n"
    "  status\n"
    "  sclc-stop | sclc-enable | sclc-status   # SCLC v1 sessions; starts disabled\n"
    "  help\n"
    "  quit                  # stdin: stop daemon; socket: close this client"
)


class CommandError(Exception):
    """User-facing command error (unknown button, bad args)."""


class CommandQuit(Exception):
    """stdin CLI asked to exit the process."""


def run_cli_command(
    pad: ProController, line: str, source: MutationSource = MutationSource.INTERNAL
) -> str:
    """Run a legacy command under the unified ownership decision."""
    with pad.ownership_gate.source(source):
        return _run_cli_command(pad, line)


def _run_cli_command(pad: ProController, line: str) -> str:
    """Execute one stdin-language command. Return output text (may be empty).

    Raises CommandQuit for quit/exit (stdin should stop the process).
    Raises CommandError for bad input. Socket clients treat quit as disconnect.
    """
    parts = line.strip().split()
    if not parts:
        return ""
    cmd = parts[0].lower()
    args = parts[1:]
    if cmd in ("q", "quit", "exit"):
        raise CommandQuit()
    if cmd in ("h", "help", "?"):
        return HELP_TEXT
    try:
        if cmd == "press":
            if not args:
                raise CommandError("press requires a button")
            pad.press(*args)
        elif cmd == "release":
            if not args:
                raise CommandError("release requires a button")
            pad.release(*args)
        elif cmd == "releaseall":
            pad.release_all()
        elif cmd == "tap":
            if not args:
                raise CommandError("tap requires a button")
            hold = float(args[1]) if len(args) > 1 else 0.12
            pad.tap(args[0], hold)
        elif cmd == "hold":
            if not args:
                raise CommandError("hold requires a button")
            hold = float(args[1]) if len(args) > 1 else 0.5
            pad.press(args[0])
            time.sleep(hold)
            pad.release(args[0])
        elif cmd == "dpad":
            direction = args[0] if args else "clear"
            pad.set_dpad(None if direction in ("clear", "neutral", "none") else direction)
        elif cmd == "stick":
            if len(args) < 3:
                raise CommandError("stick l|r <x> <y>")
            which, x, y = args[0], parse_axis(args[1]), parse_axis(args[2])
            pad.set_stick(which, x, y)
        elif cmd == "center":
            pad.center_sticks()
        elif cmd == "neutral":
            pad.neutral()
        elif cmd == "status":
            return pad.snapshot()
        elif cmd in SCLC_CLI_COMMANDS:
            control = pad.sclc_control
            if control is None:
                return json.dumps({"sclc_enabled": False, "sclc_available": False})
            if cmd == "sclc-stop":
                return json.dumps(control.sclc_stop("manual_stop"))
            if cmd == "sclc-enable":
                return json.dumps(control.sclc_enable())
            return json.dumps(control.sclc_status())
        else:
            raise CommandError("unknown command %r (help for list)" % cmd)
    except CommandError:
        raise
    except (KeyError, ValueError, IndexError, TypeError, OwnershipDenied) as exc:
        raise CommandError(str(exc)) from exc
    return ""


SCLC_CLI_COMMANDS = ("sclc-stop", "sclc-enable", "sclc-status")


def _cli_lock(pad: ProController, line: str) -> "contextlib.AbstractContextManager":
    """SCLC gate commands take command_lock themselves, after disabling SCLC."""
    words = line.split()
    if words and words[0].lower() in SCLC_CLI_COMMANDS:
        return contextlib.nullcontext()
    return pad.command_lock


def _json_reply(ok: bool, text: str) -> bytes:
    return (json.dumps({"ok": ok, "text": text}, ensure_ascii=False) + "\n").encode("utf-8")


def peer_uid(conn: socket.socket) -> Optional[int]:
    """Kernel-reported uid of a Unix-socket peer; None where SO_PEERCRED is unavailable."""
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        return None
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, opt, struct.calcsize("3i"))
    except OSError:
        return None
    return struct.unpack("3i", creds)[1]


class ControlServer:
    """Unix-socket command channel. Same language as stdin. Does not open hidg."""

    def __init__(self, pad: ProController, path: str = SOCKET_DEFAULT, mode: int = SOCKET_MODE,
                 group: Optional[str] = SOCKET_GROUP, peer_uid=peer_uid) -> None:
        self.pad = pad
        self.path = path
        self.mode = mode
        self.group = group
        self.peer_uid = peer_uid
        self._sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(self.path)
            if self.group:
                import grp
                try:
                    gid = grp.getgrnam(self.group).gr_gid
                except KeyError as exc:
                    sock.close()
                    raise RuntimeError(
                        "control socket group %r does not exist; create it or pass --socket-group ''"
                        % self.group) from exc
                os.chown(self.path, -1, gid)
            os.chmod(self.path, self.mode)
            sock.listen(8)
            sock.settimeout(0.4)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, name="procon-sock", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._unlink()

    def _unlink(self) -> None:
        try:
            if self.path and os.path.exists(self.path):
                os.unlink(self.path)
        except OSError:
            pass

    def _accept_loop(self) -> None:
        assert self._sock is not None
        listen = self._sock
        while not self._stop.is_set():
            try:
                conn, _ = listen.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_conn, args=(conn,), name="procon-client", daemon=True
            ).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        buf = b""
        self.pad.ownership_gate.claim_human(conn)
        uid = self.peer_uid(conn)
        try:
            conn.settimeout(120.0)
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    self.pad.ownership_gate.claim_human(conn)
                    words = line.split()
                    if words and words[0].lower() in ROOT_ONLY_COMMANDS and uid != 0:
                        self.pad.log_always("%s refused on control socket: peer uid %s" % (words[0].lower(), uid))
                        conn.sendall(_json_reply(False, "%s requires root on the control socket (use sudo)"
                                                 % words[0].lower()))
                        continue
                    try:
                        with _cli_lock(self.pad, line):
                            text = run_cli_command(self.pad, line, MutationSource.UNIX_SOCKET)
                    except CommandQuit:
                        conn.sendall(_json_reply(True, "bye"))
                        return
                    except CommandError as exc:
                        conn.sendall(_json_reply(False, str(exc)))
                    except Exception as exc:
                        conn.sendall(_json_reply(False, "internal: %s" % exc))
                    else:
                        conn.sendall(_json_reply(True, text if text else "ok"))
        except OSError:
            pass
        finally:
            self.pad.ownership_gate.release_human(conn)
            try:
                conn.close()
            except OSError:
                pass


class ProconClient:
    """Talk to a running procon.py daemon over its Unix socket.

    Does not open /dev/hidg0. Same command language as stdin.

        from procon import ProconClient
        ProconClient().tap("a")
    """

    def __init__(self, path: str = SOCKET_DEFAULT, timeout: float = 60.0) -> None:
        self.path = path
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._buf = b""

    def connect(self) -> "ProconClient":
        if self._sock is not None:
            return self
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.path)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._buf = b""
        return self

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            self._buf = b""

    def __enter__(self) -> "ProconClient":
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    def _readline(self) -> str:
        assert self._sock is not None
        while b"\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("control socket closed (%s)" % self.path)
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("utf-8")

    def command(self, line: str) -> str:
        """Send one stdin-language command. Return daemon text. Raise on error."""
        line = line.strip()
        if not line:
            return ""
        self.connect()
        assert self._sock is not None
        self._sock.sendall((line + "\n").encode("utf-8"))
        raw = self._readline()
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConnectionError("bad reply from daemon: %r" % raw) from exc
        text = msg.get("text") or ""
        if not msg.get("ok"):
            raise RuntimeError(text or "command failed")
        return text

    def tap(self, name: str, hold_s: float = 0.12) -> str:
        return self.command("tap %s %s" % (name, hold_s))

    def press(self, *names: str) -> str:
        return self.command("press " + " ".join(names))

    def release(self, *names: str) -> str:
        return self.command("release " + " ".join(names))

    def release_all(self) -> str:
        return self.command("releaseall")

    def dpad(self, direction: Optional[str]) -> str:
        if not direction or direction in ("clear", "neutral", "none"):
            return self.command("dpad clear")
        return self.command("dpad " + direction)

    def stick(self, which: str, x, y) -> str:
        return self.command("stick %s %s %s" % (which, x, y))

    def center(self) -> str:
        return self.command("center")

    def neutral(self) -> str:
        return self.command("neutral")

    def status(self) -> str:
        return self.command("status")

    def help(self) -> str:
        return self.command("help")


def send_command(line: str, path: str = SOCKET_DEFAULT, timeout: float = 60.0) -> str:
    """One-shot helper for --send / procon_send.py."""
    client = ProconClient(path=path, timeout=timeout)
    try:
        return client.command(line)
    finally:
        client.close()


def initialize_safety_state(pad: ProController, store: StopMarkerStore) -> OwnershipGate:
    """Advance a verified generation, disarm autonomy, and force full neutral.

    A missing, incomplete, corrupt, exhausted, or unwritable high-water never
    authorizes continuity. The daemon remains usable for supervised human
    control, but the gate refuses autonomous reservation.
    """
    generation_ready = False
    continuity_cause = "startup_storage_failed"
    try:
        loaded = store.load_with_continuity()
        state = loaded.state
        continuity_cause = loaded.continuity_cause
        if loaded.generation_continuity and state.generation < MAX_AUTHORITY_GENERATION:
            state = store.persist_generation(state.generation + 1, startup=True)
            generation_ready = True
            continuity_cause = ""
        elif state.generation >= MAX_AUTHORITY_GENERATION:
            state = SafetyState(state.generation, True, "generation_exhausted")
            continuity_cause = "generation_exhausted"
        elif not state.requires_human_rearm:
            state = SafetyState(state.generation, True, "generation_continuity_unavailable")
    except (OSError, SafetyStateError):
        continuity_cause = "startup_storage_failed"
        try:
            prior = store.load()
        except OSError:
            prior = SafetyState(0, True, "storage_unreadable_generation_unknown")
        cause = prior.cause if prior.requires_human_rearm else "generation_persistence_failed"
        state = SafetyState(prior.generation, True, cause)
    gate = OwnershipGate(state)
    gate.generation_ready = generation_ready
    gate.continuity_cause = continuity_cause
    pad.ownership_gate = gate
    pad.neutral()
    return gate


def _self_test() -> int:
    """No gadget required. Checks report sizes and public dump constants."""
    pad = ProController(reset_udc=False, verbose=False)
    r30 = pad.pack_0x30()
    assert len(r30) == REPORT_SIZE, len(r30)
    assert r30[0] == 0x30
    assert r30[2] == BATTERY_USB_PRO
    assert r30[4] & 0x80  # charging grip
    pad.press("A")
    r30 = pad.pack_0x30()
    assert r30[3] & 0x08, "A should set bit 0x08 on byte 3"
    pad.release("A")
    pad.set_dpad("up")
    r30 = pad.pack_0x30()
    assert r30[5] & 0x02, "Up should set bit 0x02 on byte 5"
    pad.imu_enabled = True
    r30 = pad.pack_0x30()
    ax, ay, az, gx, gy, gz = struct.unpack_from("<6h", r30, 13)
    assert (gx, gy, gz) == (0, 0, 0)
    assert az == ACCEL_1G and ax == 0 and ay == 0
    r81 = pad.pack_0x81(0x01, bytes([0x00, 0x03]) + MAC_LE)
    assert r81[0] == 0x81 and r81[1] == 0x01
    assert r81[:10] == bytes.fromhex("810100031f861dd60304")
    assert r81[4:10] == MAC_LE
    assert not pad._stream.is_set(), "0x30 must stay off before USB 80 04"
    pad._handle_usb_cmd(bytes.fromhex("8004"))
    assert pad._stream.is_set(), "USB 80 04 must start 0x30"
    pad._handle_usb_cmd(bytes.fromhex("8005"))
    assert not pad._stream.is_set(), "USB 80 05 must stop 0x30"
    info = FW_VERSION + bytes([0x03, 0x02]) + MAC_BE + bytes([0x03, 0x01])
    r21 = pad.pack_0x21(0x82, 0x02, info)
    assert r21[0] == 0x21 and r21[13] == 0x82 and r21[14] == 0x02
    assert r21[15:21] == FW_VERSION + bytes([0x03, 0x02]) + MAC_BE[:2]
    assert parse_axis("0") == STICK_CENTER
    assert parse_axis("1") == STICK_MAX
    desc = bytes.fromhex(
        "050115000904A1018530050105091901290A150025017501950A550065008102"
        "0509190B290E150025017501950481027501950281030B01000100A1000B3000"
        "01000B310001000B320001000B35000100150027FFFF0000751095048102C00B"
        "39000100150025073500463B0165147504950181020509190F29121500250175"
        "01950481027508953481030600FF852109017508953F8103858109027508953F"
        "8103850109037508953F9183851009047508953F9183858009057508953F9183"
        "858209067508953F9183C0"
    )
    assert len(desc) == 203
    cal = pad._spi_read(0x603D, 0x19)
    assert cal[:9] == bytes.fromhex("ba156211b87f29065b")

    tmp = tempfile.mkdtemp(prefix="procon-sock-")
    sock_path = os.path.join(tmp, "procon.sock")
    server = ControlServer(pad, sock_path, group="")
    try:
        server.start()
        with ProconClient(sock_path, timeout=5.0) as client:
            assert client.press("a") == "ok"
            assert pad.buttons[0] & 0x08, "socket press a should set A"
            client.release("a")
            assert not (pad.buttons[0] & 0x08)
            client.dpad("up")
            assert pad.buttons[2] & 0x02
            client.dpad(None)
            client.stick("l", 0, 1)  # stdin language: 0/1 are normalized, not raw
            assert pad.lx == STICK_CENTER and pad.ly == STICK_MAX
            client.center()
            assert pad.lx == STICK_CENTER and pad.ly == STICK_CENTER
            snap = client.status()
            assert "buttons=" in snap
            help_text = client.help()
            assert "tap" in help_text and "neutral" in help_text
            try:
                client.command("no-such-cmd")
                raise AssertionError("unknown command should fail")
            except RuntimeError:
                pass
            # quit on the socket must not stop the pad; only this client.
            client.command("quit")
        with ProconClient(sock_path, timeout=5.0) as client:
            client.neutral()
            assert pad.imu.pitch_deg == 0.0
            client.tap("b", 0.01)
            assert not (pad.buttons[0] & 0x04)
    finally:
        server.stop()
        try:
            os.rmdir(tmp)
        except OSError:
            pass
    print("self-test ok")
    return 0


def _serve_commands(
    pad: ProController,
    socket_path: Optional[str],
    quiet: bool,
    socket_group: Optional[str] = SOCKET_GROUP,
) -> None:
    """Stdin while it is a TTY; always the Unix socket. EOF (systemd) → socket only."""
    server: Optional[ControlServer] = None
    if socket_path:
        server = ControlServer(pad, socket_path, group=socket_group or None)
        try:
            server.start()
        except (OSError, RuntimeError) as exc:
            interactive = False
            try:
                interactive = sys.stdin.isatty()
            except Exception:
                pass
            if not interactive:
                raise
            print("control socket unavailable (%s); stdin only" % exc, flush=True)
            server = None
        else:
            print("control socket %s mode %04o" % (socket_path, SOCKET_MODE), flush=True)

    stop = threading.Event()

    def _request_stop(signum, _frame) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    use_stdin = False
    try:
        use_stdin = sys.stdin.isatty()
    except Exception:
        use_stdin = False

    if use_stdin and not quiet:
        print(
            "stdin commands (help / quit). socket %s."
            % (socket_path or "(disabled)"),
            flush=True,
        )
    elif not quiet:
        print(
            "daemon mode: commands on %s (stdin EOF / not a TTY)."
            % (socket_path or "(no socket)"),
            flush=True,
        )

    stdin_identity = object()
    if use_stdin:
        pad.ownership_gate.claim_human(stdin_identity)
    try:
        while not stop.is_set():
            if not use_stdin:
                if stop.wait(0.4):
                    break
                continue
            try:
                ready, _, _ = select.select([sys.stdin], [], [], 0.4)
            except (OSError, ValueError):
                use_stdin = False
                continue
            if stop.is_set():
                break
            if not ready:
                continue
            line = sys.stdin.readline()
            if line == "":
                # TTY Ctrl-D: leave the CLI. Non-TTY EOF (systemd): keep the socket.
                try:
                    tty = sys.stdin.isatty()
                except Exception:
                    tty = False
                if tty:
                    break
                use_stdin = False
                if not quiet:
                    print(
                        "stdin EOF; driving %s until SIGTERM."
                        % (socket_path or "(no socket)"),
                        flush=True,
                    )
                continue
            try:
                with _cli_lock(pad, line):
                    text = run_cli_command(pad, line, MutationSource.STDIN)
            except CommandQuit:
                break
            except CommandError as exc:
                print("error: %s" % exc, flush=True)
            else:
                if text:
                    print(text, flush=True)
    except KeyboardInterrupt:
        print()
    finally:
        pad.ownership_gate.release_human(stdin_identity)
        if server is not None:
            server.stop()


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Emulate a wired Switch Pro Controller on /dev/hidg0."
    )
    parser.add_argument("--device", default=HIDG_DEFAULT)
    parser.add_argument("--hz", type=float, default=1.0 / USB_INTERVAL_S)
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--no-reset-udc", action="store_true")
    parser.add_argument("--tap", metavar="BUTTON", help="tap a button once after start")
    parser.add_argument("--press", metavar="BUTTON", help="hold a button (until quit)")
    parser.add_argument(
        "--socket",
        default=SOCKET_DEFAULT,
        help="Unix socket for a second process (default %s)" % SOCKET_DEFAULT,
    )
    parser.add_argument(
        "--no-socket",
        action="store_true",
        help="do not listen on a Unix socket (stdin CLI only)",
    )
    parser.add_argument(
        "--send",
        nargs="+",
        metavar="WORD",
        help="send a command to a running daemon (does not open /dev/hidg0)",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="pack handshake/0x30 reports without opening /dev/hidg0 and exit",
    )
    parser.add_argument(
        "--socket-group",
        metavar="NAME",
        default=SOCKET_GROUP,
        help="group owning /run/procon.sock (default %s; empty disables chgrp)" % SOCKET_GROUP,
    )
    parser.add_argument(
        "--v1-listen",
        metavar="HOST:PORT",
        help="also serve protocol v1 (PROTOCOL.md) on TCP, e.g. 127.0.0.1:47800",
    )
    parser.add_argument(
        "--v1-token-file",
        metavar="PATH",
        help="file holding the protocol v1 shared token (required with --v1-listen)",
    )
    parser.add_argument(
        "--v1-allow-network",
        action="store_true",
        help="allow non-loopback v1 bind (cleartext; prefer SSH tunnel to loopback)",
    )
    parser.add_argument("--v2-listen", metavar="HOST:PORT", help="enable experimental mTLS foundation")
    parser.add_argument("--v2-allow-network", action="store_true", help="allow non-loopback v2 bind")
    parser.add_argument("--v2-cert", metavar="PATH")
    parser.add_argument("--v2-key", metavar="PATH")
    parser.add_argument("--v2-ca", metavar="PATH")
    parser.add_argument("--v2-roles", metavar="PATH")
    parser.add_argument(
        "--enable-rearm",
        action="store_true",
        help="allow authenticated human v2 rearm (requires --v2-listen); off by default",
    )
    parser.add_argument(
        "--init-safety-store",
        action="store_true",
        help="maintenance: create a new stop-marker store and its initialization "
        "marker (refuses if either already exists); run with the daemon stopped",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.self_test:
        return _self_test()

    if args.init_safety_store:
        try:
            StopMarkerStore(SAFETY_STATE_DIR, SAFETY_MARKER_PATH).initialize_store()
        except (OSError, SafetyStateError) as exc:
            print("init-safety-store refused: %s" % exc, file=sys.stderr)
            return 1
        print("safety store initialized at %s (marker %s)" % (SAFETY_STATE_DIR, SAFETY_MARKER_PATH))
        return 0

    if args.send:
        line = " ".join(args.send)
        try:
            text = send_command(line, path=args.socket)
        except FileNotFoundError:
            print(
                "no socket at %s — is procon.py running as the HID daemon?" % args.socket,
                file=sys.stderr,
            )
            return 1
        except ConnectionRefusedError:
            print(
                "nothing listening on %s — start the daemon first (do not open hidg0 here)."
                % args.socket,
                file=sys.stderr,
            )
            return 1
        except (RuntimeError, OSError, ConnectionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if text:
            print(text)
        return 0

    v1_token = None
    v2_config = None
    enable_rearm = bool(args.enable_rearm)
    if enable_rearm and not args.v2_listen:
        print("protocol v2: --enable-rearm requires --v2-listen", file=sys.stderr)
        return 1
    if args.v2_listen:
        if not all((args.v2_cert, args.v2_key, args.v2_ca, args.v2_roles)):
            print("protocol v2: certificate, key, CA and role registry are required", file=sys.stderr)
            return 1
        from protocol_v2 import load_roles, parse_bind, server_context
        try:
            host, port = parse_bind(args.v2_listen, args.v2_allow_network)
            v2_config = (host, port, server_context(args.v2_cert, args.v2_key, args.v2_ca),
                         load_roles(args.v2_roles))
        except (OSError, ValueError) as exc:
            print("protocol v2: %s" % exc, file=sys.stderr)
            return 1
    v1_bind: Optional[Tuple[str, int]] = None
    if args.v1_listen:
        from protocol_v1 import parse_bind, read_token_file

        try:
            v1_bind = parse_bind(args.v1_listen, args.v1_allow_network)
            v1_token = read_token_file(args.v1_token_file)
        except (OSError, ValueError) as exc:
            print("protocol v1: %s" % exc, file=sys.stderr)
            return 1

    if not os.path.exists(args.device):
        print(
            "missing %s — run add_procon_gadget.sh over Wi-Fi SSH first "
            "(unbind g_cdc, bind HID)." % args.device,
            file=sys.stderr,
        )
        return 1

    socket_group = args.socket_group or None
    if not args.no_socket and socket_group:
        import grp
        try:
            grp.getgrnam(socket_group)
        except KeyError:
            print(
                "control socket group %r does not exist; create it or pass --socket-group ''"
                % socket_group,
                file=sys.stderr,
            )
            return 1

    safety_store = StopMarkerStore(SAFETY_STATE_DIR, SAFETY_MARKER_PATH)
    pad = ProController(
        device=args.device,
        stream_hz=args.hz,
        verbose=not args.quiet,
        reset_udc=not args.no_reset_udc,
    )
    initialize_safety_state(pad, safety_store)
    try:
        pad.start()
    except OSError as exc:
        print(
            "cannot open %s: %s (only one process may hold hidg0)." % (args.device, exc),
            file=sys.stderr,
        )
        return 1
    # Startup is always neutral and has no autonomous owner. Persistent marker
    # state governs only future autonomous arming, not legacy human control.
    if args.press:
        pad.press(args.press)
    if args.tap:
        time.sleep(0.4)
        pad.tap(args.tap)

    v1_server = None
    if v1_bind is not None:
        from protocol_v1 import V1Server

        host, port = v1_bind
        v1_server = V1Server(pad, host, port, v1_token)
        pad.sclc_control = v1_server
        try:
            v1_server.start()
        except OSError as exc:
            print("cannot listen for protocol v1 on %s: %s" % (args.v1_listen, exc), file=sys.stderr)
            pad.stop()
            return 1

    v2_server = None
    stop_coordinator = None
    lease_coordinator = None
    if v2_config:
        from protocol_v2 import V2Server
        from emergency_stop import StopCoordinator
        from lease import LeaseCoordinator
        stop_coordinator = StopCoordinator(pad, safety_store)
        identities = frozenset(
            fingerprint for fingerprint, role in v2_config[3].items() if role == "executor")
        lease_coordinator = LeaseCoordinator(pad, stop_coordinator, identities)
        v2_server = V2Server(
            pad, *v2_config,
            stop_coordinator=stop_coordinator,
            lease_coordinator=lease_coordinator,
            rearm_enabled=enable_rearm,
            safety_store=safety_store,
        )
        try:
            v2_server.start()
        except OSError as exc:
            print("cannot listen for protocol v2: %s" % exc, file=sys.stderr)
            if v1_server is not None:
                v1_server.stop()
            lease_coordinator.close()
            stop_coordinator.close()
            pad.stop()
            return 1
    sock_path = None if args.no_socket else args.socket
    try:
        _serve_commands(pad, sock_path, quiet=args.quiet, socket_group=socket_group)
    except (OSError, RuntimeError) as exc:
        print("cannot bind control socket %s: %s" % (sock_path, exc), file=sys.stderr)
        return 1
    finally:
        if v2_server is not None:
            v2_server.stop()
        if lease_coordinator is not None:
            lease_coordinator.close()
        if stop_coordinator is not None:
            stop_coordinator.close()
        if v1_server is not None:
            v1_server.stop()
        pad.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
