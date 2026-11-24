# SCLC S2B-2C2 — v2 listener integration review

**Status:** review only. Do not add `--v2-listen`. A successful Gate B1
restart does not approve this listener. Certificates are not in git, and
turning v2 on is another `stream=off` restart of the one process that owns
`/dev/hidg0`.

`protocol_v2.py` and `emergency_stop.py` enter that process only from
`main`, and only when `--v2-listen` is present together with the
certificate, key, CA, and role registry. The unit does not pass those
arguments. `V2Server.start` binds its own socket. It never opens
`/dev/hidg0`.

## One device, one authority

`main` constructs one `ProController` and one `StopMarkerStore`, calls
`initialize_safety_state`, then `pad.start()`. That open is the only claim
on `/dev/hidg0`. The v1 listener and, if configured, the v2 listener are
created afterward and receive that same pad. Lease commands use
`MutationSource.AUTONOMOUS`. v1 and SCLC commands use `MutationSource.V1`.
Both go through `OwnershipGate`. v2 estop and lease expiry use one
`StopCoordinator` bound to that pad and that store.

A second `procon.py` cannot hold the device: `os.open` fails and `main`
returns. It is not harmless. `initialize_safety_state` runs before the
open, so the failed process can still persist a new generation. v2 must be
added to the existing process, not started beside it.

## SCLC and the gate

SCLC is a v1 control session whose client name starts with `switchcap`,
excluding `switchcap-controller-ui`. Its commands run under
`MutationSource.V1`. `allow_mutation` rejects that source while the owner
is autonomous or a stop is in progress. SCLC has no call to
`reserve_autonomy` and no write that clears `requires_human_rearm`.

`sclc_enable` checks `generation_ready` and `stopping`. It does not check
the latch. After a continuous startup the latch stays set and
`generation_ready` is true, so an operator can enable SCLC. That admits v1
sessions. It does not arm a lease. Link-loss STOP and `sclc-stop` disable
the SCLC epoch and neutralize an SCLC session. They do not call
`StopCoordinator` and do not write the safety latch.

## Human takeover

A human v1 session still wins over SCLC. `_claim_control` stops SCLC,
interrupts the hold, and neutralizes before answering the human hello.
An SCLC client cannot displace a live human session.

A human session does not win over an active lease. `claim_human` fails
while the owner is autonomous, and v1 button commands are denied. The lease
ends by cancel, which neutralizes without the latch, or by expiry or
estop, which use the shared stop. That is the gate, not a second takeover
path.

## Lease expiry

The lease watcher, and the attach, renew, and command paths, call
`_fail_closed` when the active task reaches its attach deadline, lease
expiry, or task deadline. `_fail_closed` calls `StopCoordinator.submit`
with that cause. The coordinator calls `activate_emergency_stop`, which
latches through the same gate, then `persist_latched` on the same store.

Ordinary cancel does not submit a stop. It calls `activate_task_cancel`.
If the task is already closing, a second expiry does not submit another
stop. If the coordinator has been closed during process shutdown,
`submit` raises and `_fail_closed` does not retry. While the coordinator
is running, an expiry of the active task reaches that one path.

## Startup does not rearm

`persist_generation(..., startup=True)` sets the latch. The current marker
is valid and the current slots are already latched, so a restart keeps
`store_initialized` and the latch, and may set `generation_ready`. Ready
is not armed. `reserve_autonomy` and `LeaseCoordinator.arm` both refuse a
set latch. The v2 `rearm` operation is rejected with `rearm_disabled`.
No daemon path clears the latch. `SclcGate` starts disabled, and `main`
does not call `sclc_enable`.

A normal start therefore cannot arm a lease. Enabling the v2 listener
would not change that until a rearm path exists, and this tree does not
have one.
