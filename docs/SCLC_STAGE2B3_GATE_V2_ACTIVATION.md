# SCLC S2B-3 Gate V2 — production v2 + rearm activation

**Status:** not approved. Do not change `procon.service`. Do not set any
v2 ExecStart flags. Rearm safety review is documented in
[SCLC_STAGE2B3_REARM_SAFETY_REVIEW.md](SCLC_STAGE2B3_REARM_SAFETY_REVIEW.md);
that review does **not** open this gate.

This gate is independent of Gate B1. Completing S2B-3 code and the hardware
lease harness does **not** approve this activation.

## Why a separate gate

v2 shares the single `/dev/hidg0` process. Enabling it requires:

- Provisioned server/client certs, CA, and a role registry (not in git)
- Another `stream=off` restart of `procon.service`
- Explicit choice of `--enable-rearm` if autonomy arming is required

Without rearm, a latched startup still refuses `arm`.

## Required order (attended)

1. Operator at the Switch; gameplay stopped; data USB unpluggable.
2. Confirm `stream=off` (or operator accepts unplug-first).
3. Backup `/var/lib/procon` and the current unit file.
4. Install certs and roles under a root-only path on the Pi (for example
   `/etc/procon/v2/`), mode `0600` / `0640` as appropriate.
5. Confirm `python3 deploy_guard.py` still passes on the tree intended to
   run (unit file in the tree must remain without v2 flags; the live unit
   override is edited only after approval).
6. Explicit operator approval string recorded (for example
   `S2B_GATE_V2_APPROVED=yes` for the window — not wired into `deploy.sh`
   yet).
7. Edit the **live** unit (or a drop-in) to add `--v2-listen`, cert paths,
   and optionally `--enable-rearm`. Prefer loopback bind first
   (`127.0.0.1:47801`) unless network exposure is intentional
   (`--v2-allow-network`).
8. `systemctl daemon-reload && systemctl restart procon.service`.
9. Confirm: v1 on 47800, v2 on the chosen port, latch state as expected,
   hello capabilities match (`rearm_v1` only if enabled).
10. If rearm enabled: human `rearm` → clear latch → executor attach path
    smoke test on a safe screen.
11. Rollback plan: restore the v1-only unit and restart.

## Rollback

Remove v2 arguments from the unit, `daemon-reload`, restart. Safety store
generations already written remain; a clear latch from rearm is durable.

## Out of scope here

- Shipping certs in the repo
- Automatic deploy of v2 via `deploy.sh`
- Closing S2B-3 as “production autonomy complete” without this attended window
