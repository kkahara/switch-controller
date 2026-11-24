"""Safety-v2 continuity store and ownership gate, with S2B-2B lease hooks.

Marker history and generation continuity are the Pi's deployed behavior.
Task cancel and a caller-supplied stop cause are added without a v1 writer.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterator

MARKER_SCHEMA_V1 = "procon-safety-v1"
MARKER_SCHEMA = "procon-safety-v2"
MARKER_A = "stop-latch.a"
MARKER_B = "stop-latch.b"
MAX_AUTHORITY_GENERATION = (1 << 64) - 1
CONTINUITY_VERIFIED = "verified"
CONTINUITY_LOST = "lost"
INIT_MARKER_SCHEMA = "procon-store-initialized-v1"
# Startup continuity causes reported alongside the loaded state.
STORE_UNINITIALIZED = "store_uninitialized"
STORE_CONTINUITY_LOST = "continuity_lost"


class SafetyStateError(RuntimeError):
    """A stale or otherwise unsafe persistent-state transition."""


class OwnershipDenied(RuntimeError):
    """A command source attempted to mutate while autonomy owns the pad."""


class MutationSource(str, Enum):
    INTERNAL = "internal"
    STDIN = "stdin"
    UNIX_SOCKET = "unix_socket"
    V1 = "v1"
    AUTONOMOUS = "autonomous"


class Owner(str, Enum):
    NONE = "none"
    AUTONOMOUS = "autonomous"


@dataclass(frozen=True)
class SafetyState:
    generation: int
    requires_human_rearm: bool
    cause: str


@dataclass(frozen=True)
class SafetyLoad:
    """Loaded state plus whether both slots establish a usable high-water."""

    state: SafetyState
    generation_continuity: bool
    continuity_cause: str = ""


@dataclass(frozen=True)
class _Record:
    state: SafetyState
    continuity: str | None  # None for legacy v1 records, which never verify continuity


@dataclass(frozen=True)
class MutationGrant:
    instance: str
    generation: int


def _payload(state: SafetyState, continuity: str | None = CONTINUITY_VERIFIED) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": MARKER_SCHEMA if continuity is not None else MARKER_SCHEMA_V1,
        "generation": state.generation,
        "requires_human_rearm": state.requires_human_rearm,
        "cause": state.cause,
    }
    if continuity is not None:
        payload["continuity"] = continuity
    return payload


def _checksum(payload: dict[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class StopMarkerStore:
    """Crash-safe, dual-slot persistent stop-marker store.

    Missing, partial, corrupt, conflicting, or stale-on-write state is always
    returned as requires_human_rearm. The checksum detects accidental
    corruption; authenticated integrity is deferred with credential provisioning.
    """

    def __init__(self, directory: str | Path, marker_path: str | Path | None = None) -> None:
        self.directory = Path(directory)
        # The initialization marker lives outside the state directory so that
        # losing the directory is distinguishable from a fresh installation.
        self.marker_path = (Path(marker_path) if marker_path is not None
                            else self.directory.with_name(self.directory.name + ".initialized"))
        self._lock = threading.RLock()

    @property
    def paths(self) -> tuple[Path, Path]:
        return self.directory / MARKER_A, self.directory / MARKER_B

    def _ensure_directory(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)

    def _read(self, path: Path) -> SafetyState | None:
        record = self._read_record(path)
        return None if record is None else record.state

    def _read_record(self, path: Path) -> _Record | None:
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return None
            checksum = raw.pop("checksum", None)
            generation = raw.get("generation")
            latch = raw.get("requires_human_rearm")
            cause = raw.get("cause")
            state = SafetyState(generation, latch, cause)
            schema = raw.get("schema")
            if schema == MARKER_SCHEMA:
                continuity = raw.get("continuity")
                if continuity not in (CONTINUITY_VERIFIED, CONTINUITY_LOST):
                    return None
            elif schema == MARKER_SCHEMA_V1:
                continuity = None
            else:
                return None
            if (
                raw != _payload(state, continuity)
                or not isinstance(generation, int)
                or isinstance(generation, bool)
                or generation < 0
                or not isinstance(latch, bool)
                or not isinstance(cause, str)
                or not cause
                or not isinstance(checksum, str)
                or checksum != _checksum(raw)
            ):
                return None
            return _Record(state, continuity)
        except (OSError, TypeError, ValueError):
            return None

    def _marker_payload(self) -> dict[str, object]:
        return {"schema": INIT_MARKER_SCHEMA, "state_dir": str(self.directory)}

    def _marker_valid(self) -> bool:
        try:
            raw = json.loads(self.marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(raw, dict):
            return False
        checksum = raw.pop("checksum", None)
        return raw == self._marker_payload() and checksum == _checksum(raw)

    def _store_data_exists(self) -> bool:
        if not self.directory.exists():
            return False
        return any(self.directory.iterdir())

    def initialize_store(self) -> SafetyState:
        """Explicit human maintenance: create a brand-new store and its marker.

        Refuses if a marker (valid or not) or any store data already exists, so
        it can never re-bless a store whose history was lost. Two verified
        records are made durable before the marker is published; an interrupted
        initialization leaves records without a marker, which stays untrusted.
        """
        with self._lock:
            if os.path.lexists(self.marker_path):
                raise SafetyStateError("store already initialized (marker exists): %s"
                                       % self.marker_path)
            if self._store_data_exists():
                raise SafetyStateError("store data already exists: %s" % self.directory)
            state = SafetyState(0, True, "store_initialized")
            self._ensure_directory()
            parent_fd = os.open(self.directory.parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
            for path in self.paths:
                self._write_atomic(path, state, CONTINUITY_VERIFIED)
            self._publish_marker_locked()
            return state

    def _publish_marker_locked(self) -> None:
        payload = self._marker_payload()
        encoded = (json.dumps(dict(payload, checksum=_checksum(payload)), sort_keys=True,
                              separators=(",", ":")) + "\n").encode("utf-8")
        self._write_file_durably(self.marker_path, encoded)
        if not self._marker_valid():
            raise SafetyStateError("initialization marker read-back validation failed")

    def _temporary_write_exists(self) -> bool:
        return any(self.directory.glob("stop-latch.*.tmp")) if self.directory.exists() else False

    def load(self) -> SafetyState:
        """Return persistent state, defaulting to an explicit fail-closed latch."""
        with self._lock:
            return self._load_locked().state

    def load_with_continuity(self) -> SafetyLoad:
        """Load fail-closed state and report whether both slots are trustworthy.

        A synthetic recovery state may be suitable for supervised human
        startup, but it never establishes authority-generation continuity.
        """
        with self._lock:
            return self._load_locked()

    def _load_locked(self) -> SafetyLoad:
        records = [record for record in (self._read_record(path) for path in self.paths)
                   if record is not None]
        states = [record.state for record in records]
        highest = max((state.generation for state in states), default=0)
        if (not os.path.lexists(self.marker_path) and not self._store_data_exists()):
            lost = STORE_UNINITIALIZED
        else:
            lost = STORE_CONTINUITY_LOST
        if self._temporary_write_exists():
            return SafetyLoad(
                SafetyState(highest, True, "partial_write"), False, lost
            )
        if not states:
            return SafetyLoad(SafetyState(0, True, "missing_or_corrupt"), False, lost)
        if any(state.generation > MAX_AUTHORITY_GENERATION for state in states):
            return SafetyLoad(SafetyState(highest, True, "generation_out_of_range"), False, lost)
        newest = [state for state in states if state.generation == highest]
        if len({(state.requires_human_rearm, state.cause) for state in newest}) != 1:
            return SafetyLoad(SafetyState(highest, True, "conflicting_records"), False, lost)
        if len(states) != 2:
            return SafetyLoad(
                SafetyState(newest[0].generation, True, "incomplete_redundancy"), False, lost
            )
        if (not self._marker_valid()
                or any(record.continuity != CONTINUITY_VERIFIED for record in records)):
            return SafetyLoad(newest[0], False, lost)
        return SafetyLoad(newest[0], True)

    def persist_generation(self, generation: int, *, startup: bool = False) -> SafetyState:
        """Durably reserve a newer high-water without clearing the stop latch.

        This shares the marker lock and slot writer with ``persist_latched``.
        Thus an older delayed reservation either completes before a newer stop
        write (which then supersedes it), or observes the newer generation and
        is rejected. This method persists data only; it never publishes control
        authority.
        """
        if (not isinstance(generation, int) or isinstance(generation, bool)
                or not 0 <= generation <= MAX_AUTHORITY_GENERATION):
            raise SafetyStateError("generation must be an unsigned 64-bit integer")
        with self._lock:
            loaded = self._load_locked()
            if not loaded.generation_continuity:
                raise SafetyStateError("cannot reserve generation without a valid high-water record")
            current = loaded.state
            if generation <= current.generation:
                raise SafetyStateError(
                    "stale authority generation %d (current %d)"
                    % (generation, current.generation)
                )
            requires_rearm = current.requires_human_rearm or startup
            cause = current.cause
            if startup and not current.requires_human_rearm:
                cause = "daemon_restart"
            state = SafetyState(generation, requires_rearm, cause)
            self._write_next_slot_locked(state)
            return state

    def persist_latched(self, generation: int, cause: str) -> SafetyState:
        """Durably write a newer stopped state, or reject a stale generation."""
        if (not isinstance(generation, int) or isinstance(generation, bool)
                or not 1 <= generation <= MAX_AUTHORITY_GENERATION):
            raise SafetyStateError("generation must be a positive unsigned 64-bit integer")
        if not isinstance(cause, str) or not cause:
            raise SafetyStateError("cause is required")
        with self._lock:
            loaded = self._load_locked()
            current = loaded.state
            if generation <= current.generation:
                raise SafetyStateError(
                    "stale safety generation %d (current %d)" % (generation, current.generation)
                )
            # A stop is always recorded, but it can never vouch for history it
            # could not verify: on a non-continuous store the record says lost.
            continuity = CONTINUITY_VERIFIED if loaded.generation_continuity else CONTINUITY_LOST
            state = SafetyState(generation, True, cause)
            self._write_next_slot_locked(state, continuity)
            return state

    def persist_cleared(self, generation: int, cause: str = "human_rearmed") -> SafetyState:
        """Durably write a newer clear-latch state after authenticated human rearm.

        Refuses when generation continuity is unavailable. A clear record never
        claims verified history the store could not load.
        """
        if (not isinstance(generation, int) or isinstance(generation, bool)
                or not 1 <= generation <= MAX_AUTHORITY_GENERATION):
            raise SafetyStateError("generation must be a positive unsigned 64-bit integer")
        if not isinstance(cause, str) or not cause:
            raise SafetyStateError("cause is required")
        with self._lock:
            loaded = self._load_locked()
            if not loaded.generation_continuity:
                raise SafetyStateError("cannot clear latch without verified generation continuity")
            current = loaded.state
            if generation <= current.generation:
                raise SafetyStateError(
                    "stale safety generation %d (current %d)" % (generation, current.generation)
                )
            state = SafetyState(generation, False, cause)
            self._write_next_slot_locked(state, CONTINUITY_VERIFIED)
            return state

    def _write_next_slot_locked(self, state: SafetyState,
                                continuity: str = CONTINUITY_VERIFIED) -> None:
        self._ensure_directory()
        first, second = self.paths
        first_state, second_state = self._read(first), self._read(second)
        if first_state is None or (
            second_state is not None and first_state.generation <= second_state.generation
        ):
            target = first
        else:
            target = second
        self._write_atomic(target, state, continuity)

    def _write_atomic(self, target: Path, state: SafetyState,
                      continuity: str = CONTINUITY_VERIFIED) -> None:
        payload = _payload(state, continuity)
        record = dict(payload, checksum=_checksum(payload))
        encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        self._write_file_durably(target, encoded)
        record = self._read_record(target)
        if self._read(target) != state or record is None or record.continuity != continuity:
            raise SafetyStateError("stop marker read-back validation failed")

    @staticmethod
    def _write_file_durably(target: Path, encoded: bytes) -> None:
        temporary = target.with_name(target.name + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            remaining = memoryview(encoded)
            while remaining:
                count = os.write(fd, remaining)
                if count <= 0:
                    raise OSError("short stop-marker write")
                remaining = remaining[count:]
            os.fsync(fd)
            os.replace(temporary, target)
            directory_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            os.close(fd)


class OwnershipGate:
    """Single decision point for every mutating controller source.

    Human sources remain compatible while no autonomous owner exists. Once a
    future v2 path explicitly reserves autonomy, every non-autonomous mutation
    is denied. Full neutralization is always permitted because it reduces
    controller authority.
    """

    def __init__(self, state: SafetyState) -> None:
        self._state = state
        self._owner = Owner.NONE
        self._lock = threading.RLock()
        self._local = threading.local()
        self.instance = uuid.uuid4().hex
        self.generation = state.generation
        self.generation_ready = (
            isinstance(state.generation, int)
            and not isinstance(state.generation, bool)
            and 0 <= state.generation <= MAX_AUTHORITY_GENERATION
        )
        if not self.generation_ready:
            self.generation = MAX_AUTHORITY_GENERATION
            self._state = SafetyState(
                MAX_AUTHORITY_GENERATION, True, "generation_out_of_range"
            )
        self.stop_activated = False
        self.stopping = False
        self.continuity_cause = ""
        self._grant: MutationGrant | None = None
        self._humans: set[object] = set()

    @property
    def state(self) -> SafetyState:
        with self._lock:
            return self._state

    @property
    def owner(self) -> Owner:
        with self._lock:
            return self._owner

    def current_source(self) -> MutationSource:
        return getattr(self._local, "source", MutationSource.INTERNAL)

    @contextmanager
    def source(self, source: MutationSource, grant: MutationGrant | None = None) -> Iterator[None]:
        previous = self.current_source()
        previous_grant = getattr(self._local, "grant", None)
        self._local.source = source
        self._local.grant = grant
        try:
            yield
        finally:
            self._local.source = previous
            self._local.grant = previous_grant

    def allow_mutation(self) -> None:
        with self._lock:
            source = self.current_source()
            if source is MutationSource.AUTONOMOUS:
                grant = getattr(self._local, "grant", None)
                if (self._owner is not Owner.AUTONOMOUS or self.stop_activated or
                        grant is None or grant is not self._grant):
                    raise OwnershipDenied("revoked autonomous generation")
            if self.stopping:
                raise OwnershipDenied("emergency stop in progress")
            if self._owner is Owner.AUTONOMOUS and source is not MutationSource.AUTONOMOUS:
                raise OwnershipDenied("autonomous ownership blocks %s mutation" % source.value)

    @contextmanager
    def mutation(self) -> Iterator[None]:
        with self._lock:
            self.allow_mutation()
            yield

    def claim_human(self, identity: object) -> bool:
        with self._lock:
            if self._owner is Owner.AUTONOMOUS or self.stopping:
                return False
            self._humans.add(identity)
            return True

    def release_human(self, identity: object) -> None:
        with self._lock:
            self._humans.discard(identity)

    def grant_is_current(self, grant: MutationGrant) -> bool:
        with self._lock:
            return (grant is self._grant and self._owner is Owner.AUTONOMOUS
                    and not self.stopping and not self.stop_activated)

    @contextmanager
    def stop_transition(self, cause: str = "emergency_stop") -> Iterator[bool]:
        """Caller holds transmission fence; no I/O or callbacks inside this guard.

        The generation counter stops at the unsigned 64-bit maximum. A supplied
        cause is recorded only when the counter actually advances; exhaustion
        keeps its own cause. This does not write the marker.
        """
        if not isinstance(cause, str) or not cause:
            cause = "emergency_stop"
        with self._lock:
            preserve = (bool(self._humans) and self._owner is Owner.NONE and
                        self._grant is None and not self.stop_activated and not self.stopping)
            if not preserve:
                exhausted = self.generation >= MAX_AUTHORITY_GENERATION
                if not exhausted:
                    self.generation += 1
                self.stop_activated = True
                self.stopping = True
                self._grant = None
                recorded = "generation_exhausted" if exhausted else cause
                self._state = SafetyState(self.generation, True, recorded)
            yield not preserve

    @contextmanager
    def cancel_transition(self) -> Iterator[bool]:
        """Invalidate one autonomous task without setting the durable stop latch."""
        with self._lock:
            enforce = (self._owner is Owner.AUTONOMOUS and self._grant is not None
                       and not self.stop_activated and not self.stopping)
            if enforce:
                if self.generation < MAX_AUTHORITY_GENERATION:
                    self.generation += 1
                self.stopping = True
                self._grant = None
                self._state = SafetyState(
                    self.generation, self._state.requires_human_rearm, "task_cancelled")
            yield enforce

    def finish_cancel(self, expected_generation: int) -> bool:
        with self._lock:
            if (self.generation != expected_generation or self.stop_activated
                    or self._owner is not Owner.AUTONOMOUS):
                return False
            self._owner = Owner.NONE
            self.stopping = False
            return True

    def finish_stop(self, expected_generation: int) -> bool:
        with self._lock:
            if self.generation != expected_generation or not self.stop_activated:
                return False
            self._owner = Owner.NONE
            self.stopping = False
            return True

    def allows_legacy_control(self) -> bool:
        with self._lock:
            return self._owner is not Owner.AUTONOMOUS and not self.stopping

    @contextmanager
    def neutralization(self) -> Iterator[None]:
        """Serialize neutral with ownership decisions; trusted safety paths remain available."""
        with self._lock:
            if self.current_source() is MutationSource.AUTONOMOUS:
                self.allow_mutation()
            if (self._owner is Owner.AUTONOMOUS and
                    self.current_source() not in (MutationSource.INTERNAL, MutationSource.AUTONOMOUS)):
                raise OwnershipDenied("autonomous ownership blocks external neutral")
            yield

    def reserve_autonomy(self) -> MutationGrant:
        """Reserve autonomy for one lease arm. Continuity and the latch still apply.

        A missing high-water or a set rearm latch refuses the reservation.
        Daemon startup sets the latch, and rearm stays disabled, so a normally
        started daemon cannot complete this call.
        """
        with self._lock:
            if not self.generation_ready:
                raise OwnershipDenied("authority-generation continuity is unavailable")
            if self._state.requires_human_rearm or self.stop_activated:
                raise OwnershipDenied("human rearm required before autonomous authority")
            if self._owner is not Owner.NONE or self._humans:
                raise OwnershipDenied("controller already has autonomous ownership")
            if self.generation >= MAX_AUTHORITY_GENERATION:
                raise OwnershipDenied("authority generation exhausted")
            self._owner = Owner.AUTONOMOUS
            self.generation += 1
            self._grant = MutationGrant(self.instance, self.generation)
            return self._grant

    def release_autonomy(self) -> None:
        with self._lock:
            self._owner = Owner.NONE
            self._grant = None

    def prepare_rearm(self) -> int:
        """Reserve the next generation for a durable clear-latch write.

        Does not publish the clear state. Caller must ``persist_cleared`` then
        ``commit_rearm``. Refuses an active autonomous lease that is not already
        in a stop, and refuses while a stop transition is mid-flight.
        """
        with self._lock:
            if self.stopping and not self.stop_activated:
                raise OwnershipDenied("emergency stop in progress")
            if self._owner is Owner.AUTONOMOUS and not self.stop_activated:
                raise OwnershipDenied("autonomous lease active")
            if self._humans:
                raise OwnershipDenied("human session active")
            if not self.generation_ready:
                raise OwnershipDenied("authority-generation continuity is unavailable")
            if self.generation >= MAX_AUTHORITY_GENERATION:
                raise OwnershipDenied("authority generation exhausted")
            return self.generation + 1

    def commit_rearm(self, generation: int, cause: str = "human_rearmed") -> SafetyState:
        """Publish a durable clear-latch generation after ``persist_cleared``."""
        if (not isinstance(generation, int) or isinstance(generation, bool)
                or not 1 <= generation <= MAX_AUTHORITY_GENERATION):
            raise OwnershipDenied("invalid rearm generation")
        if not isinstance(cause, str) or not cause:
            raise OwnershipDenied("cause is required")
        with self._lock:
            if self.stopping and not self.stop_activated:
                raise OwnershipDenied("emergency stop in progress")
            if self._owner is Owner.AUTONOMOUS and not self.stop_activated:
                raise OwnershipDenied("autonomous lease active")
            if self._humans:
                raise OwnershipDenied("human session active")
            if generation != self.generation + 1:
                raise OwnershipDenied("stale rearm generation")
            self.generation = generation
            state = SafetyState(generation, False, cause)
            self._state = state
            self._owner = Owner.NONE
            self._grant = None
            self.stop_activated = False
            self.stopping = False
            return state

    def latch_stop(self, store: StopMarkerStore, cause: str) -> SafetyState:
        """Latch runtime before storage; persistence failure never releases control."""
        with self._lock:
            if self.generation >= MAX_AUTHORITY_GENERATION:
                self.generation = MAX_AUTHORITY_GENERATION
                self._state = SafetyState(
                    self.generation, True, "generation_exhausted"
                )
                self.stop_activated = True
                self.stopping = True
                self._grant = None
                raise OwnershipDenied("authority generation exhausted")
            self.generation += 1
            state = SafetyState(self.generation, True, cause)
            self._state = state
            self.stop_activated = True
            self.stopping = True
            self._grant = None
        store.persist_latched(state.generation, cause)
        return state


SCLC_UI_CLIENT = "switchcap-controller-ui"


def is_sclc_client(role: str, client: object) -> bool:
    """SCLC is a v1 control session whose self-declared client starts with
    "switchcap", excluding the human controller UI. Not authentication."""
    return (role == "control" and isinstance(client, str) and client.startswith("switchcap")
            and not client.startswith(SCLC_UI_CLIENT))


class SclcGate:
    """Runtime-only manual STOP / ENABLE for SCLC v1 control sessions.

    Starts disabled in every process. A session is admitted at the current
    epoch and may execute only while enabled at that same epoch, so STOP (or a
    later re-enable) permanently invalidates every previously admitted session.
    Lock order: never hold this lock while waiting for pad.command_lock or
    during HID execution; the v1 worker reads it briefly under command_lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._enabled = False
        self._epoch = 0
        self._reason = "startup_disabled"

    def admit(self) -> int | None:
        with self._lock:
            return self._epoch if self._enabled else None

    def permits(self, epoch: int | None) -> bool:
        with self._lock:
            return epoch is not None and self._enabled and epoch == self._epoch

    def stop(self, reason: str) -> int:
        with self._lock:
            self._enabled = False
            self._epoch += 1
            self._reason = reason
            return self._epoch

    def enable(self) -> int:
        with self._lock:
            if not self._enabled:
                self._epoch += 1
                self._enabled = True
                self._reason = "manual_enable"
            return self._epoch

    def status(self) -> dict[str, object]:
        with self._lock:
            return {"sclc_enabled": self._enabled, "sclc_epoch": self._epoch,
                    "sclc_reason": self._reason}
