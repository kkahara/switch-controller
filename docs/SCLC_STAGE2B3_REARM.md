# SCLC S2B-3 — authenticated human rearm

**Status:** implemented locally, opt-in, not enabled on the Pi unit.

## What this slice adds

A durable clear-latch path for autonomy after a stop or startup latch:

1. `StopMarkerStore.persist_cleared(generation, cause)` writes
   `requires_human_rearm=false` with verified continuity only.
2. `OwnershipGate.prepare_rearm` / `commit_rearm` publish that generation only
   after the durable write succeeds.
3. Protocol v2 human `rearm` performs that sequence when the daemon was
   started with `--enable-rearm` (requires `--v2-listen` and a safety store).
4. Hello advertises `rearm_v1` when enabled; otherwise `rearm_disabled_v1`.

Default remains **rearm disabled**. `procon.service` stays v1-only.
`deploy_guard.py` refuses `--v2-listen` and `--enable-rearm` in ExecStart.

## Preconditions for a successful `rearm`

- Client authenticates as role `human` over mTLS.
- Controller fully neutral (no buttons, sticks centered, pitch zero).
- No active autonomous lease (unless already `stop_activated`).
- No human v1 session claimed on the gate.
- Generation continuity verified on the store.

## Not in this slice

- Production certificate provisioning
- Enabling `--v2-listen` / `--enable-rearm` on the live unit
- Mac authority arbiter
- Changing the Gate B1 deploy path

## Verification

- Existing `test_v2_rearm_does_not_clear_a_startup_latch` still expects
  `rearm_disabled` by default.
- `tests/test_rearm.py` covers enabled rearm clearing a startup latch and
  allowing a subsequent `arm`, and refusal when not neutral.
- `tests/test_rearm_safety.py` failure-injects the prepare/persist/commit
  window and checks the eight pre-Gate-V2 properties. See
  [rearm safety review](SCLC_STAGE2B3_REARM_SAFETY_REVIEW.md).

## Next

See [Gate V2 activation](SCLC_STAGE2B3_GATE_V2_ACTIVATION.md). That gate is
a separate attended approval and is **not** granted by this file. Do not
open it until the safety review properties remain PASS and an operator
explicitly approves the window.
