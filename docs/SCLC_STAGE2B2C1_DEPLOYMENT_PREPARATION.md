# SCLC S2B-2C1 deployment preparation

**Status:** preparation only. Gate A is recorded in
`SCLC_STAGE2B2C2_GATE_A.md`. Do not deploy. Do not restart `procon.service`.
`deploy.sh` exits unless `S2B_GATE_B_APPROVED=yes`, and this document does
not set that.

## 1. Audit against the deployed safety-v2 tree

`safety.py` on the Pi is the continuity store. The local file is that module
plus the lease hooks, and nothing else:

- `grant_is_current`
- `stop_transition(cause=...)`, still recording `generation_exhausted` when
  the unsigned 64-bit counter cannot advance
- `cancel_transition` and `finish_cancel`, which do not write the store and
  do not clear the latch
- a docstring on `reserve_autonomy`; the `generation_ready` and latch checks
  are unchanged

`emergency_stop.py` and `lease.py` are local-only. The running service does
not import them. The Pi's `procon.py` would import `emergency_stop.py` only
when `--v2-listen` is passed, and the unit does not pass it.

`protocol_v1.py` is the deployed file. `procon.py` is the deployed daemon plus
the lease coordinator and the shared neutral fence (`activate_task_cancel`,
`activate_emergency_stop(cause=...)`). The Pi-only paths are present again:

| Deployed behavior | Local tree |
|---|---|
| SCLC link-loss STOP on a stalled or failed `0x30` write, and on USB rehandshake | Restored. A new stream waits for that STOP |
| `SclcGate` wired into v1 control (`sclc-stop`, `sclc-enable`, `sclc-status`) | Restored, including human takeover and interruptible holds |
| Root-only control-socket `sclc-enable` | Restored. Stdin is not root-checked, matching the Pi |
| `--init-safety-store` maintenance flag | Restored. It still refuses an existing marker or store |

`deploy.sh` runs `deploy_guard.py` before rsync. The guard exits if any of
those paths, the safety-v2 continuity loader, or the lease hooks are missing,
or if `ExecStart` is no longer v1-only. `Restart=on-failure` would still load
whatever is on disk after a crash, so the guard has to pass before a copy.

Startup itself matches. Both the deployed `initialize_safety_state` and the
local one call `persist_generation(current + 1, startup=True)` only when
`load_with_continuity()` reports a verified high-water. The lease patch does
not change that rule.

## 2. Initialization-marker validation

`_marker_valid` is true only when `/var/lib/procon.initialized` (or the
store's configured marker path) is JSON whose fields, after the checksum is
removed, are exactly:

```json
{"schema":"procon-store-initialized-v1","state_dir":"/var/lib/procon"}
```

and the checksum is SHA-256 of that canonical payload. A missing file, bad
JSON, an extra field, a wrong schema, a wrong `state_dir`, or a bad checksum
is invalid. Presence of the file is not enough.

`_load_locked` grants continuity only when that check passes and both slots
exist, agree at the highest generation, and both say `continuity: verified`.
Otherwise startup does not call `persist_generation`.

`initialize_store` is the only writer of a new marker. It refuses when the
marker path already exists or the state directory is non-empty. Tests cover
that refusal. No service file, `deploy.sh`, or daemon startup path calls it.

The local and deployed `procon.py` can still call it if an operator passes
`--init-safety-store`. That flag is manual maintenance. Do not pass it
against the live directory. `deploy.sh` does not pass it, and
`deploy_guard.py` rejects a unit file that does.

## 3. Generation 14, on a disposable copy

The live slots observed on 2026-11-23, and not modified since that read, were:

| Slot | Generation | Latch | Cause | Continuity |
|---|---:|---|---|---|
| `stop-latch.a` | 13 | set | `store_initialized` | `verified` |
| `stop-latch.b` | 12 | set | `store_initialized` | `verified` |

`tests/test_safety.py` rebuilds those two records in a temporary directory.

| Marker | Startup generation | Store rewritten |
|---|---:|---|
| Valid, and `state_dir` is that temporary directory | 14, latch set, cause `store_initialized`, `generation_ready` true | Yes. Slots become generations 13 and 14, both still `verified` |
| Absent, bad checksum, or `state_dir` for a different directory | 13, latch set, `generation_ready` false | No |

Generation 14 is conditional on the live marker being valid for
`/var/lib/procon`. Gate A later read that marker without starting the daemon.
The marker is valid, so a future restart would write generation 14. That
restart is not approved. The disposable-copy result above is unchanged.

`reserve_autonomy` still fails after the generation-14 startup because the
latch stays set.

## 4. Deployment scripts and `initialize_store`

Searched `deploy.sh`, `procon.service`, and the local Python entry points.

- `deploy.sh` rsyncs, creates the v1 token if missing, runs the self-test and
  unit tests, and with `--install-service` copies the unit and restarts it.
  It never calls `initialize_store`.
- `procon.service` never calls it.
- `procon.py` invokes it only when an operator passes `--init-safety-store`,
  and that path returns before opening `/dev/hidg0`.
- The only local callers are `initialize_store` tests, using a temporary
  directory.

## 5. Service configuration

`procon.service` `ExecStart` is:

```text
python3 -u procon.py --quiet --socket /run/procon.sock
  --v1-listen 0.0.0.0:47800
  --v1-token-file /home/s3-coaching/.config/procon/v1-token
```

There is no `--v2-listen`, `--v2-cert`, `--v2-key`, `--v2-ca`, `--v2-roles`,
or `--v2-allow-network`. Protocol v2 stays off. Port 47801 is not part of
this unit.

## 6. v2 without interrupting a polling Switch

v2 is not a separate daemon. It is a listener inside the process that owns
`/dev/hidg0`. The running process cannot gain that listener.

`systemctl restart procon.service` always runs
`add_procon_gadget.sh remove` on stop, which unbinds the HID gadget and
restores `g_cdc`, then the start hook builds the HID gadget again. That
drops the Switch controller for the whole restart. `Restart=on-failure`
does the same start hook, including `remove_procon`, if the process exits.

Wi-Fi SSH is unaffected. USB is not.

There is no current way to deploy v2 while `stream=on`. The non-interrupting
action is to leave the service and its on-disk program alone. A later v2
change still requires a process restart, and that restart waits until
`procon_send.py status` reports `stream=off` (Switch asleep or the data
cable unplugged) with an operator present.

## 7. Deployment and rollback procedure

Not approved for execution. `deploy.sh` refuses to run until
`S2B_GATE_B_APPROVED=yes`.

### Before any copy

1. Operator confirms the Switch is idle and `stream=off`.
2. Take a fresh read-only copy of the sources, the installed unit, both
   slots, and the marker. Compare its hashes with
   `~/procon-backups/s2b-2c2-gate-a/MANIFEST.txt`. If they differ, stop.
   Do not write into `/var/lib/procon` or `/var/lib/procon.initialized`.
3. Record `systemctl show procon.service -p MainPID,ExecStart,ActiveState`
   and `procon_send.py status`.
4. Run `python3 deploy_guard.py`. A failure means stop.

### Deploy, v1 service only

1. Still `stream=off`, operator watching.
2. Set `S2B_GATE_B_APPROVED=yes` only for that command. Do not pass
   `--init-safety-store`. Do not delete the state directory or the marker.
   Do not add `--v2-listen` to the unit.
3. Restart once, only after the copy. `./deploy.sh --install-service` does
   that restart and also runs the on-Pi unit tests. Those tests call
   `initialize_store` only on temporary directories.
4. Read the new slots. The Gate A marker is valid, so expect generation 14,
   latch set, cause `store_initialized`, continuity `verified`.
5. Confirm `procon_send.py status` is neutral. Do not send a button.
6. Confirm nothing is listening on 47801 and the journal shows v1 only.

### Rollback

1. With `stream=off`, stop the service before restoring files. Do not run
   `initialize_store`.
2. Restore `procon.py`, `protocol_v1.py`, `safety.py`, and the unit from
   the Gate A snapshot. Their hashes are in the manifest.
3. Restore the slots and marker only if the new start wrote something other
   than generation 14 with the latch still set and continuity `verified`.
   Restoring generations 12 and 13 and starting either the current or the
   rolled-back daemon writes generation 14 again, because both programs
   share this startup rule and the marker is valid. Leaving the daemon
   stopped is the only way to keep generation 13 on disk.
4. Start only while `stream=off`.
5. Confirm the previous `ExecStart`, a neutral controller, and generation 14
   unless the daemon was left stopped.

### v2

Do not add `--v2-listen` in the v1 rollout restart. v2 is a separate review:
certificates are not in git, the listener lives in the hidg0 process, and
another `stream=off` restart is required. Rearm stays disabled. A lease arm
on that later listener is expected to be refused while the latch is set.

## 8. Attended hardware window

Prerequisites, all required before a restart:

- An operator is at the Switch and can unplug the Pi's data cable.
- Gameplay is stopped. The Switch is at a safe screen or asleep.
- `procon_send.py status` shows `stream=off` before the restart, and the
  operator accepts the gadget unbind described above.
- Wi-Fi SSH to `s3-coaching@192.168.0.252` works.
- The backup in section 7 exists and has been read back.
- `python3 deploy_guard.py` passes, so the tree still contains link-loss
  STOP, the SCLC gate, the root-only socket check, and the v1-only unit.
- The unit still has no v2 arguments.
- Nobody will pass `--init-safety-store`.
- The test plan for that window is startup latch and neutral status only.
  Lease attach, cancel, and expiry stay out of that window until v2 is a
  separate approved step and rearm is still known to be disabled.

This document does not approve that window.
