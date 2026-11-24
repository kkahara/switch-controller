"""Local task lease, ordinary cancellation, and expiry latch. Rearm stays disabled."""

from __future__ import annotations

import base64
import hmac
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from procon import PITCH_ROTATION_MAX_DEG
from protocol_v1 import DPAD, V1_BUTTONS, ProtocolError, axis_to_raw
from safety import MutationSource, Owner, OwnershipDenied

LEASE_TTL_MS = 1000
RENEWAL_TARGET_MS = 250
MIN_RENEW_MS = 200
MAX_QUEUE_MS = 100
DIRECT_COMMAND_CAP_MS = 250
TASK_CAP_MS = 30000
MOTION_MS = (50, DIRECT_COMMAND_CAP_MS)
QUEUE_LIMIT = 8


def _nonce() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")


def _matches(left: str, right: str) -> bool:
    if not left or len(left) != len(right):
        return False
    return hmac.compare_digest(left.encode("ascii"), right.encode("ascii"))


def _full_neutral(pad: Any) -> bool:
    state = pad.state_dict()
    return (state["buttons"] == []
            and state["sticks_raw"] == {"l": [2048, 2048], "r": [2048, 2048]}
            and state["imu_pitch_deg"] == 0
            and state["imu_pitch_rate_dps"] == 0)


def _rejected(code: str, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"status": "rejected", "error": {"code": code}}
    result.update(extra)
    return result


@dataclass
class _Task:
    task_id: str
    generation: int
    grant: Any
    nonce: str
    executor_identity: str
    manifest: str
    task_deadline_ns: int
    attach_by_ns: int
    phase: str = "armed"
    lease_id: Optional[str] = None
    session_id: Optional[str] = None
    expires_ns: Optional[int] = None
    last_renew_ns: int = 0
    next_seq: int = 1
    closing: bool = False


@dataclass
class _Cmd:
    received_ns: int
    enqueued_ns: int
    op: str
    args: dict[str, Any]
    generation: int
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


class LeaseCoordinator:
    """One active task. Expiry and control loss use the emergency-stop latch.

    Ordinary cancellation neutralizes and invalidates the task without
    persisting requires_human_rearm. There is no rearm operation here.
    """

    def __init__(self, pad: Any, stop_coordinator: Any, executor_identities: frozenset[str],
                 ttl_ms: int = LEASE_TTL_MS, min_renew_ms: int = MIN_RENEW_MS,
                 max_queue_ms: int = MAX_QUEUE_MS) -> None:
        self.pad = pad
        self.stop = stop_coordinator
        self.identities = frozenset(executor_identities)
        self.ttl_ns = ttl_ms * 1_000_000
        self.min_renew_ns = min_renew_ms * 1_000_000
        self.max_queue_ns = max_queue_ms * 1_000_000
        self.ttl_ms = ttl_ms
        self.min_renew_ms = min_renew_ms
        self.max_queue_ms = max_queue_ms
        self._lock = threading.Lock()
        self._active: Optional[_Task] = None
        self._queue: queue.Queue = queue.Queue()
        self._closed = False
        self.hold_before_run = threading.Event()
        self.hold_before_run.set()
        self.command_entered = threading.Event()
        self._wake = threading.Event()
        self._workers = [
            threading.Thread(target=self._run_cmds, daemon=True, name="lease-cmds"),
            threading.Thread(target=self._watch, daemon=True, name="lease-expiry"),
        ]
        for worker in self._workers:
            worker.start()

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._wake.set()
        self.hold_before_run.set()
        self._queue.put(None)
        for worker in self._workers:
            worker.join(timeout=1)

    def arm(self, message: dict[str, Any]) -> dict[str, Any]:
        received = time.monotonic_ns()
        self._drop_revoked()
        task_id = message.get("task_id")
        manifest = message.get("source_manifest_sha256")
        deadline = message.get("task_deadline_ms")
        identity = message.get("executor_identity")
        try:
            parsed = str(uuid.UUID(str(task_id)))
        except (ValueError, TypeError, AttributeError):
            parsed = ""
        if (not isinstance(task_id, str) or parsed != task_id
                or not isinstance(manifest, str) or len(manifest) != 64
                or any(ch not in "0123456789abcdef" for ch in manifest)
                or isinstance(deadline, bool) or not isinstance(deadline, int)
                or not 1 <= deadline <= TASK_CAP_MS
                or not isinstance(identity, str) or identity not in self.identities):
            return self._done(_rejected("bad_args"), received)
        gate = self.pad.ownership_gate
        with gate._lock:
            if (not gate.generation_ready or gate._state.requires_human_rearm
                    or gate.stop_activated):
                return self._done(_rejected("rearm_required"), received)
            if gate._owner is not Owner.NONE or gate._humans or self._active is not None:
                return self._done(_rejected("busy"), received)
            with self.pad._lock:
                neutral = _full_neutral(self.pad)
            if not neutral:
                return self._done(_rejected("bad_args"), received)
            try:
                grant = gate.reserve_autonomy()
            except OwnershipDenied:
                return self._done(_rejected("busy"), received)
        now = time.monotonic_ns()
        task = _Task(task_id, grant.generation, grant, _nonce(), identity, manifest,
                     now + deadline * 1_000_000, now + self.ttl_ns)
        with self._lock:
            if self._closed or self._active is not None:
                gate.release_autonomy()
                return self._done(_rejected("busy"), received)
            self._active = task
        self._wake.set()
        return self._done({
            "status": "ok", "task_id": task_id, "attach_nonce": task.nonce,
            "authority_generation": grant.generation, "owner": "autonomous",
        }, received)

    def attach(self, session_id: str, fingerprint: str, message: dict[str, Any]) -> dict[str, Any]:
        received = time.monotonic_ns()
        with self._lock:
            task = self._active
            if (task is None or task.closing or task.phase != "armed"
                    or message.get("task_id") != task.task_id
                    or not isinstance(message.get("attach_nonce"), str)
                    or not _matches(message["attach_nonce"], task.nonce)):
                return self._done(_rejected("invalid_lease"), received)
            if message.get("authority_generation") != task.generation:
                return self._done(_rejected("stale_generation"), received)
            if fingerprint != task.executor_identity or not session_id:
                return self._done(_rejected("invalid_lease"), received)
            now = time.monotonic_ns()
            if now >= task.task_deadline_ns:
                cause = "task_expired"
            elif now >= task.attach_by_ns:
                cause = "attach_timeout"
            else:
                cause = None
            if cause is None:
                task.phase = "executing"
                task.lease_id = _nonce()
                task.session_id = session_id
                task.expires_ns = min(now + self.ttl_ns, task.task_deadline_ns)
                task.nonce = ""
                return self._done({
                    "status": "ok", "lease_id": task.lease_id,
                    "lease_expires_pi_mono_ns": task.expires_ns,
                    "authority_generation": task.generation,
                    "lease_ttl_ms": self.ttl_ms, "renewal_target_ms": RENEWAL_TARGET_MS,
                    "max_queue_ms": self.max_queue_ms,
                    "direct_command_cap_ms": DIRECT_COMMAND_CAP_MS,
                    "task_cap_ms": TASK_CAP_MS,
                }, received)
        self._fail_closed(cause)
        code = "task_expired" if cause == "task_expired" else "lease_expired"
        return self._done({"status": "expired", "error": {"code": code}}, received)

    def renew(self, session_id: str, fingerprint: str, message: dict[str, Any]) -> dict[str, Any]:
        received = time.monotonic_ns()
        with self._lock:
            task = self._bound(session_id, fingerprint, message.get("lease_id"))
            if isinstance(task, dict):
                return self._done(task, received)
            if message.get("authority_generation") != task.generation:
                return self._done(_rejected("stale_generation"), received)
            now = time.monotonic_ns()
            if now >= task.task_deadline_ns:
                cause = "task_expired"
            elif task.expires_ns is None or now >= task.expires_ns:
                cause = "lease_expired"
            else:
                cause = None
            if cause is None:
                if task.last_renew_ns and now - task.last_renew_ns < self.min_renew_ns:
                    return self._done(_rejected("bad_args"), received)
                task.last_renew_ns = now
                task.expires_ns = min(now + self.ttl_ns, task.task_deadline_ns)
                return self._done({
                    "status": "ok", "lease_id": task.lease_id,
                    "lease_expires_pi_mono_ns": task.expires_ns,
                    "authority_generation": task.generation,
                }, received)
        self._fail_closed(cause)
        return self._done({"status": "expired", "error": {"code": cause}}, received)

    def command(self, session_id: str, fingerprint: str, message: dict[str, Any]) -> dict[str, Any]:
        received = time.monotonic_ns()
        prepared = self._prepare(session_id, fingerprint, message, received)
        if isinstance(prepared, dict):
            return prepared
        if not prepared.done.wait(1.0):
            return self._done({"status": "error", "error": {"code": "command_pending"}}, received)
        return prepared.result

    def cancel(self, message: dict[str, Any]) -> dict[str, Any]:
        received = time.monotonic_ns()
        task_id = message.get("task_id")
        generation = message.get("authority_generation")
        reason = message.get("reason")
        if not isinstance(reason, str) or not reason or len(reason) > 64:
            return self._done(_rejected("bad_args"), received)
        with self._lock:
            task = self._active
            if task is None or task.task_id != task_id or task.closing:
                return self._done(_rejected("invalid_lease"), received)
            if generation != task.generation:
                return self._done(_rejected("stale_generation"), received)
            task.closing = True
            task.phase = "cancelling"
        neutral = self.pad.activate_task_cancel()
        canceled = self._fail_queue("stale_generation")
        hid = self._wait_hid(neutral) if neutral.get("internal_neutral") else False
        finished = False
        if neutral.get("activated"):
            finished = self.pad.ownership_gate.finish_cancel(neutral["generation"])
        with self._lock:
            if self._active is task:
                self._active = None
        result: dict[str, Any] = dict(neutral)
        result["canceled_count"] = canceled
        result["reason"] = reason
        result["latch_durable"] = False
        result["neutral_hid_transmitted"] = hid
        if neutral.get("error") == "cancel_not_owner":
            result.update(status="rejected", error={"code": "invalid_lease"})
        elif neutral.get("activated") and neutral.get("internal_neutral") and hid and finished:
            result["status"] = "ok"
        else:
            result["status"] = "degraded"
            result.setdefault("error", "neutral_unconfirmed")
        return self._done(result, received)

    def _prepare(self, session_id: str, fingerprint: str, message: dict[str, Any],
                 received: int) -> _Cmd | dict[str, Any]:
        try:
            op, args = _validate_op(message.get("op"), message.get("args"))
        except ProtocolError as exc:
            return self._done(_rejected(exc.code), received)
        except ValueError as exc:
            return self._done(_rejected(str(exc) or "bad_args"), received)
        planned = message.get("planned_deadline_pi_mono_ns")
        seq = message.get("seq")
        if (isinstance(planned, bool) or not isinstance(planned, int)
                or isinstance(seq, bool) or not isinstance(seq, int) or seq < 1
                or message.get("max_queue_ms") != self.max_queue_ms):
            return self._done(_rejected("bad_args"), received)
        now = time.monotonic_ns()
        if planned < now:
            return self._done({"status": "expired", "error": {"code": "queue_deadline"}}, received)
        with self._lock:
            task = self._bound(session_id, fingerprint, message.get("lease_id"))
            if isinstance(task, dict):
                return self._done(task, received)
            if message.get("authority_generation") != task.generation or message.get("task_id") != task.task_id:
                return self._done(_rejected("stale_generation"), received)
            if now >= task.task_deadline_ns:
                cause = "task_expired"
            elif task.expires_ns is None or now >= task.expires_ns:
                cause = "lease_expired"
            else:
                cause = None
            if cause is None:
                if seq != task.next_seq:
                    return self._done(_rejected("bad_args"), received)
                if self._queue.qsize() >= QUEUE_LIMIT:
                    return self._done(_rejected("busy"), received)
                task.next_seq += 1
                job = _Cmd(received, now, op, args, task.generation)
                self._queue.put(job)
                return job
        self._fail_closed(cause)
        return self._done({"status": "expired", "error": {"code": cause}}, received)

    def _bound(self, session_id: str, fingerprint: str, lease_id: Any) -> _Task | dict[str, Any]:
        task = self._active
        if (task is None or task.closing or task.phase != "executing" or task.lease_id is None
                or not isinstance(lease_id, str) or not _matches(lease_id, task.lease_id)
                or session_id != task.session_id or fingerprint != task.executor_identity):
            return _rejected("invalid_lease")
        return task

    def _execute(self, job: _Cmd) -> dict[str, Any]:
        if time.monotonic_ns() - job.enqueued_ns > self.max_queue_ns:
            return self._done({"status": "expired", "error": {"code": "queue_deadline"}}, job.received_ns)
        gate = self.pad.ownership_gate
        if not gate.grant_is_current(self._grant_for(job.generation)):
            return self._done(_rejected("stale_generation"), job.received_ns)
        grant = self._grant_for(job.generation)
        try:
            with gate.source(MutationSource.AUTONOMOUS, grant):
                if job.op == "press":
                    self.pad.press(*job.args["buttons"])
                elif job.op == "release":
                    self.pad.release(*job.args["buttons"])
                elif job.op == "dpad":
                    self.pad.set_dpad(job.args["dir"])
                elif job.op == "stick":
                    self.pad.set_stick(job.args["side"], job.args["x"], job.args["y"])
                elif job.op == "neutral":
                    self.pad.neutral()
                elif job.op == "rotate_pitch":
                    self.pad.start_pitch_rotation(job.args["delta_deg"], job.args["duration_ms"])
            if job.op == "rotate_pitch" and not self._wait_motion(grant, job.args["duration_ms"]):
                return self._done(_rejected("stale_generation"), job.received_ns)
            if job.op == "rotate_pitch":
                with gate.source(MutationSource.AUTONOMOUS, grant):
                    self.pad.finish_pitch_rotation()
        except OwnershipDenied:
            return self._done(_rejected("stale_generation"), job.received_ns)
        if not gate.grant_is_current(grant):
            return self._done(_rejected("stale_generation"), job.received_ns)
        result: dict[str, Any] = {"status": "ok", "applied": True, "authority_generation": job.generation}
        if self.pad.is_streaming():
            seq = self.pad.wait_reported(self.pad.current_gen(), 0.05)
            result["hid_transmitted"] = seq is not None
            if seq is None:
                result.update(status="error", error={"code": "report_timeout"})
            else:
                result["first_report_seq"] = seq
        else:
            result.update(status="error", hid_transmitted=False, error={"code": "not_streaming"})
        return self._done(result, job.received_ns)

    def _wait_motion(self, grant: Any, duration_ms: int) -> bool:
        deadline = time.monotonic() + duration_ms / 1000.0
        while time.monotonic() < deadline:
            if not self.pad.ownership_gate.grant_is_current(grant):
                return False
            time.sleep(0.01)
        return self.pad.ownership_gate.grant_is_current(grant)

    def _grant_for(self, generation: int) -> Any:
        with self._lock:
            task = self._active
            if task is None or task.generation != generation:
                return None
            return task.grant

    def _run_cmds(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            self.command_entered.set()
            self.hold_before_run.wait()
            self.command_entered.clear()
            self._settle(job, self._execute(job))

    def _watch(self) -> None:
        while not self._closed:
            self._wake.wait(0.01)
            self._wake.clear()
            if self._closed:
                return
            cause = None
            with self._lock:
                task = self._active
                if task is not None and not task.closing:
                    now = time.monotonic_ns()
                    if now >= task.task_deadline_ns:
                        cause = "task_expired"
                    elif task.phase == "armed" and now >= task.attach_by_ns:
                        cause = "attach_timeout"
                    elif task.phase == "executing" and task.expires_ns is not None and now >= task.expires_ns:
                        cause = "lease_expired"
            if cause:
                self._fail_closed(cause)

    def _fail_closed(self, cause: str) -> None:
        with self._lock:
            task = self._active
            if task is None or task.closing or self._closed:
                return
            task.closing = True
        try:
            job = self.stop.submit(cause)
        except RuntimeError:
            return
        job.done.wait(2.0)
        with self._lock:
            if self._active is task:
                self._active = None
        self._fail_queue("lease_expired")

    def _fail_queue(self, code: str) -> int:
        rejected = 0
        while True:
            try:
                job = self._queue.get_nowait()
            except queue.Empty:
                return rejected
            if job is None:
                self._queue.put(None)
                return rejected
            self._settle(job, _rejected(code))
            rejected += 1

    def _drop_revoked(self) -> None:
        with self._lock:
            task = self._active
            if task is None or task.closing:
                return
            gate = self.pad.ownership_gate
            if gate.generation != task.generation or gate.owner is not Owner.AUTONOMOUS:
                self._active = None

    def _wait_hid(self, neutral: dict[str, Any]) -> bool:
        deadline = time.monotonic() + 0.25
        with self.pad._report_cond:
            while self.pad.neutral_write_evidence is None and time.monotonic() < deadline:
                self.pad._report_cond.wait(max(0, deadline - time.monotonic()))
            evidence = self.pad.neutral_write_evidence
        return bool(neutral.get("activated") and evidence is not None
                    and evidence.get("state_gen") == neutral.get("neutral_state_gen")
                    and evidence.get("tx_epoch") == neutral.get("tx_epoch")
                    and isinstance(evidence.get("report_seq"), int) and evidence["report_seq"] > 0
                    and evidence.get("pi_write_mono_ns", -1) >= neutral.get("pi_neutral_mono_ns", 0))

    @staticmethod
    def _settle(job: _Cmd, result: dict[str, Any]) -> None:
        with job.lock:
            if job.done.is_set():
                return
            job.result = result
            job.done.set()

    def _done(self, result: dict[str, Any], received: int) -> dict[str, Any]:
        result.setdefault("pi_recv_mono_ns", received)
        result.setdefault("pi_end_mono_ns", time.monotonic_ns())
        result.setdefault("authority_generation", self.pad.ownership_gate.generation)
        return result


def _validate_op(op: Any, args: Any) -> tuple[str, dict[str, Any]]:
    if op == "tap":
        raise ValueError("unknown_op")
    if op not in ("press", "release", "dpad", "stick", "rotate_pitch", "neutral"):
        raise ValueError("unknown_op")
    if not isinstance(args, dict):
        raise ValueError("bad_args")
    if op in ("press", "release"):
        buttons = args.get("buttons")
        if not isinstance(buttons, list) or not buttons or any(button not in V1_BUTTONS for button in buttons):
            raise ValueError("bad_args")
        return op, {"buttons": list(buttons)}
    if op == "dpad":
        direction = args.get("dir")
        if direction is not None and direction not in DPAD:
            raise ValueError("bad_args")
        return op, {"dir": direction}
    if op == "stick":
        if args.get("side") not in ("l", "r"):
            raise ValueError("bad_args")
        return op, {"side": args["side"], "x": axis_to_raw(args.get("x")), "y": axis_to_raw(args.get("y"))}
    if op == "rotate_pitch":
        delta = args.get("delta_deg")
        duration = args.get("duration_ms")
        if (isinstance(delta, bool) or not isinstance(delta, (int, float)) or delta == 0
                or abs(float(delta)) > PITCH_ROTATION_MAX_DEG):
            raise ValueError("bad_args")
        if (isinstance(duration, bool) or not isinstance(duration, int)
                or not MOTION_MS[0] <= duration <= MOTION_MS[1]):
            raise ValueError("bad_args")
        return op, {"delta_deg": float(delta), "duration_ms": duration}
    return op, {}
