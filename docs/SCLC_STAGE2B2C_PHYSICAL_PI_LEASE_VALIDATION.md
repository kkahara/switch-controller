# SCLC S2B-2C physical Pi lease validation

**Overall result:** PASS (attended one-shot harness). Production `--v2-listen`
was **not** enabled. `/var/lib/procon` was **not** opened by the harness.

**Date:** 2026-11-24 (CST)

**Harness:** `scripts/s2b_2c_lease_hardware_validate.py`  
Clear-latch `OwnershipGate` test seam + temporary `StopMarkerStore`. Real
`/dev/hidg0` after `procon.service` stop and `add_procon_gadget.sh`.

## Environment

| Item | Observed |
|---|---|
| Hostname | `SwitchController1` (`s3-coaching@192.168.0.252`) |
| Production unit | Stopped for the window; ExecStart remains v1-only (no `--v2-listen`) |
| Production store | Present at `/var/lib/procon` (untouched; gens 15/16 from prior restarts) |
| Switch | Data USB plugged on cue; `stream=on` after `80 04` |

## Results (2026-11-24 00:57–00:58 CST)

| Test | Result | Evidence |
|---|---|---|
| Startup / stream | PASS | `USB 80 04` → `stream=on`, latch clear |
| Lease attachment | PASS | `arm`+`attach` ok, generation 101, TTL 1000 ms |
| Duplicate attachment | PASS | second attach `invalid_lease` |
| Lease renewal | PASS | renew ok |
| Lease command | PASS | press A `hid_transmitted`, buttons `["a"]`, release ok |
| Normal cancellation | PASS | cancel ok, `latch_durable=false`, owner `NONE`, neutral HID ok |
| Missing attachment | PASS | `attach_timeout`, latch true, buttons `[]`; overshoot ≈ **13.2 ms** after 40 ms TTL |
| Lease expiry | PASS | `lease_expired`, latch true, buttons `[]`; overshoot ≈ **13.3 ms** after 40 ms TTL |
| Task deadline | PASS | `task_expired`, latch true, buttons `[]` |

**Summary:** 9 passed, 0 failed.

## Timing

Short-TTL expiry/attach detection on Pi Zero W (40 ms TTL):

| Scenario | Overshoot after deadline |
|---|---:|
| Attach timeout | ≈ 13.2 ms |
| Lease expiry | ≈ 13.3 ms |

S2B-0 acceptance allows much larger slack on a 1000 ms production TTL.
These figures are hardware overshoot after a 40 ms test TTL, not a full
1000 ms end-to-end wait.

## Notes

- On latched stop paths, `finish_stop` (owner → `NONE`) only runs when the
  stop transaction is fully successful including durable persist + neutral
  HID confirm. This run left `owner=AUTONOMOUS` with `stop_activated=true`
  on attach_timeout / lease_expired / task_expired while still latching the
  correct cause and neutralizing buttons. Cancel (non-latch) reached
  `Owner.NONE` with HID confirm.
- Production rearm remains disabled. A normal daemon start still cannot
  `arm`. This window does **not** approve production v2.
- Listener restart / lost-renewal under the production unit were not in
  this harness (unit stayed stopped).

## Next

Restore `procon.service` after the window (done 2026-11-24). S2B-3 rearm is
implemented opt-in locally; production v2 activation remains
[Gate V2](SCLC_STAGE2B3_GATE_V2_ACTIVATION.md). No v2 in the unit file until
explicitly approved.
