# SCLC S2B-2C2 Gate A — deployment readiness

**Gate A:** ready for review. **Gate B:** not approved and not started.
Nothing was rsynced. `procon.service` was not restarted. PID 641 was still
the daemon at inspection. No process called `initialize_store` or
`persist_generation` on `/var/lib/procon`.

`deploy.sh` now exits before rsync unless `S2B_GATE_B_APPROVED=yes`.
This review does not set that variable.

## Diff that would reach the Pi

The deployed sources match the copies used for S2B-2C1A. `protocol_v1.py`
is unchanged. `procon.service` in the home directory and the installed unit
are the same file as this tree: protocol v1 on `0.0.0.0:47800` only.

| File | Pi SHA-256 | What the local tree would change |
|---|---|---|
| `protocol_v1.py` | `1dd8af20c4472c50cf51378e505ebb3a6a7f5495976ba8587d2ed260c2d8f4f6` | Nothing |
| `procon.service` | `86691f77b5935ca0c24f21d5dac389c9b618c3d7608286a401dbe5b1f4402649` | Nothing |
| `procon.py` | `d8e1596f85052e63f66de18c8012df202871ea8986e0651d247b3ee2a7ddeb7c` | Lease coordinator, plus `activate_task_cancel` and `activate_emergency_stop(cause=)` on the shared neutral fence |
| `safety.py` | `9e5d21b42f448d19f21e383e7a29573f68118e96b6d34a52fcbb0d5dd6cb3df2` | `grant_is_current`, `stop_transition(cause=)`, `cancel_transition`, `finish_cancel`. Store, marker, and continuity logic are unchanged |

The Pi does not have `lease.py`, `protocol_v2.py`, `emergency_stop.py`, or
`deploy_guard.py`. Those would be new files. The running unit does not import
them. Git `HEAD` is still `6739a21`, which never contained the deployed
safety-v2 daemon; the Pi diff above is the deploy diff.

`Kenji.md` is an untracked local note. `deploy.sh` would copy it. It names a
token-file path and does not contain the token.

## deploy_guard.py

The guard runs locally, before rsync, and does not connect to the Pi. It
rejects a tree that drops link-loss STOP, the SCLC gate, the root-only
socket command, `--init-safety-store`, `load_with_continuity`, the lease
hooks, or the v1-only `ExecStart`. It also rejects a `deploy.sh` that
contains `initialize_store` or `--init-safety-store`, or that can rsync
without `S2B_GATE_B_APPROVED=yes`.

The checks are source text, not a second execution of the daemon. The
behavior itself is covered by `tests/test_pi_protections.py`. A comment that
repeats one of the required lines would satisfy the guard; deleting the
function would not, because the tests call it.

## Backup and rollback

Read-only snapshot, hashed again after copy:

`/home/kenjikahara/procon-backups/s2b-2c2-gate-a/`

`MANIFEST.txt` lists the hashes. The copied slot and marker bytes match the
Pi `sha256sum` output. The snapshot was taken while `stream=on`. The store
was not being written: slot A is dated 2026-11-23 08:59, slot B 2026-11-21
16:05, and the marker 2026-11-10 13:08. Gate B has to take another snapshot
after `stream=off` and stop if those hashes changed.

Rollback restores the four hashed program files. It does not run
`initialize_store`. The service has to be stopped before files are restored.
Restoring generations 12 and 13 and starting the daemon writes generation 14
again. Both the deployed program and this tree do that when the marker is
valid. The backup preserves generation 13 only while the daemon stays
stopped, and it is the recovery copy if a start writes something other than
a verified, still-latched generation 14.

## Initialization marker

Inspected by `sudo -n cat` and validated locally. The store was not opened
on the Pi by Python.

`/var/lib/procon.initialized` is 149 bytes, SHA-256
`9fa8ef3d22542295601abee8c029f3cc79eab931459731954771c92d2b134caf`.
`StopMarkerStore("/var/lib/procon", <backup marker>)._marker_valid()` is
true. The payload is exactly:

```json
{"schema":"procon-store-initialized-v1","state_dir":"/var/lib/procon"}
```

| Slot | Generation | Latch | Cause | Continuity | Checksum |
|---|---:|---|---|---|---|
| `stop-latch.a` | 13 | set | `store_initialized` | `verified` | matches |
| `stop-latch.b` | 12 | set | `store_initialized` | `verified` | matches |

Because this marker is valid, the next start of the current daemon would
persist generation 14, keep the latch and `store_initialized`, and leave
continuity `verified`. This review did not start it. `reserve_autonomy`
would still fail.

## Commands that do not touch the live store

- `deploy.sh` does not contain `initialize_store` or `--init-safety-store`.
  Without `S2B_GATE_B_APPROVED=yes` it does not rsync.
- `procon.service` does not pass either flag. `ExecStart` is v1 only.
  Nothing is listening on 47801.
- `--self-test` packs reports and uses a temporary socket. It does not open
  `/dev/hidg0` or the store.
- The unit tests that call `initialize_store` or `procon.main(["--init-safety-store"])`
  pass a temporary directory. Nothing else in the tests constructs
  `/var/lib/procon`.
- The only live caller is an operator passing `--init-safety-store` to
  `procon.py`. That command was not run. It would refuse anyway, because
  the marker and the slots already exist.

## Observed controller

`procon_send.py status` reported neutral buttons `00 80 00`, centered
sticks, and `stream=on`. Gate B's restart prerequisite is not met. v2 was
not added and needs its own review before any startup that passes
`--v2-listen`. With rearm disabled and the latch set, that later listener
still cannot arm.
