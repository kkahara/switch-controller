# SCLC S2B-2C2 Gate B1 result

**Status:** completed. Reconciled v1 daemon is running. Protocol v2 was not
enabled and is not approved.

## Preconditions

- Operator present. Data USB disconnected from the Switch.
- Software `stream` was still `on` before restart; the operator authorized
  proceeding with the cable disconnected.
- Pre-restart backup:
  `/home/kenjikahara/procon-backups/s2b-2c2-gate-b1-pre-20261123T194439/`
  Hashes matched Gate A (generation 13/12, valid marker).
- `deploy_guard.py` passed. `S2B_GATE_B_APPROVED=yes` was set for deploy.

## Deploy

- First `./deploy.sh --install-service` copied the tree and failed the on-Pi
  unit tests before the service restart. Cause:
  `test_v2_rearm_does_not_clear_a_startup_latch` asserted
  `/var/lib/procon` is absent; that path exists on the Pi. The assertion was
  changed to require the temporary store directory. The live store was not
  written by that failed run.
- Second `S2B_GATE_B_APPROVED=yes ./deploy.sh --install-service`: 104 tests
  OK on the Pi, then `systemctl restart procon.service` → `active`.

## Post-restart observations

| Check | Result |
|---|---|
| Service | active, MainPID 7104, started 2026-11-23 23:51:41 CST |
| ExecStart | v1 only on `0.0.0.0:47800`; no `--v2-listen` |
| Listeners | 47800 only; nothing on 47801 |
| Controller | `buttons=00 80 00`, sticks centered, `imu=off`, `stream=off` |
| Slot A | generation 13, latch set, `store_initialized`, `verified` |
| Slot B | generation 14, latch set, `store_initialized`, `verified` |
| Marker | unchanged, still valid for `/var/lib/procon` |
| SCLC | `sclc_enabled=false`, `sclc_reason=startup_disabled` |
| Root-only | non-root `sclc-enable` refused (`peer uid 1000`) |
| Journal | v1 listening only; no v2 start |

Deployed `procon.py` / `protocol_v1.py` / `safety.py` hashes match the
checkout. `lease.py`, `emergency_stop.py`, and `protocol_v2.py` are on disk
and unused while the unit stays v1-only.

## Reconnect check (2026-11-23 23:53–23:54)

Data USB reconnected. Same process (PID 7104). Journal shows USB `80 05`
then `80 04`. Status: neutral buttons `00 80 00`, sticks centered, `imu=on`,
`stream=on`. Slots unchanged (13 and 14, latched). SCLC still
`startup_disabled`. Non-root `sclc-enable` still refused. Port 47800 only.

## Not done

- No USB link-loss provocation against a connected Switch.
- No button input.
- No v2 listener.
- No lease arm/attach on hardware.
- Physical emergency-stop timing was not measured.

## Next

Keep the data cable unplugged until you choose to reconnect. Separately
approve any v2 activation. S2B-3 remains after that hardware lease window.
