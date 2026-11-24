# SCLC S2B-2C2 Gate B1 — deploy the reconciled v1 daemon

**Status:** not approved and not started. An operator was not present for
this review. The last status read, at 2026-11-23 22:05, was `stream=on`.
Do not set `S2B_GATE_B_APPROVED`. Do not enable v2.

Gate B1 is one restart of the existing v1 unit after the reconciled tree is
copied. It does not add `--v2-listen`. Approval 2 is a separate review and
does not become approved if this restart succeeds.

## Required order

1. An operator is at the Switch and can unplug the data cable.
2. Gameplay is stopped.
3. `python3 procon_send.py status` on the Pi reports `stream=off` and a
   neutral controller (`buttons=00 80 00`, sticks centered). If the stream
   is on, stop. Do not restart.
4. Read the live files again and compare them with
   `/home/kenjikahara/procon-backups/s2b-2c2-gate-a/MANIFEST.txt`. The Gate A
   hashes are the deployed `procon.py`, `protocol_v1.py`, `safety.py`, both
   service copies, both slots, and `/var/lib/procon.initialized`. Any
   mismatch stops the deploy. Do not write into the store or the marker.
5. `python3 deploy_guard.py` passes on the checkout that will be copied.
6. Copy with `S2B_GATE_B_APPROVED=yes ./deploy.sh`. Do not pass
   `--init-safety-store`. Do not start a second `procon.py`. A second
   process runs `initialize_safety_state` before it opens `/dev/hidg0`, so
   a failed extra start can still advance the generation.
7. Restart only the installed unit:
   `S2B_GATE_B_APPROVED=yes ./deploy.sh --install-service`.
   The unit's `ExecStart` stays v1 on `0.0.0.0:47800`. The restart unbinds
   the HID gadget for the whole restart.
8. Read the slots. Expect generation 14, latch set, cause
   `store_initialized`, continuity `verified`. The Gate A marker is valid,
   so this is the startup the current daemon would also perform.
9. `procon_send.py status` is neutral. Do not send a button.
10. Confirm the restored protections without a second restart: the journal
    shows v1 only, nothing listens on 47801, `sclc-status` reports SCLC
    disabled, and a non-root `sclc-enable` on `/run/procon.sock` is refused.
    Link-loss STOP is the code path already in the restarted process. Do
    not drop the USB link to provoke it during this window.

## If the slots are not generation 14

Stop. Do not run `--init-safety-store` and do not start another process.
With `stream=off`, stop the service and restore the Gate A program files.
Restore the slots only if the new start wrote something other than a
verified, still-latched generation 14. Starting again after that restore
writes generation 14 once more. Leaving the daemon stopped is the only way
to keep generation 13.
