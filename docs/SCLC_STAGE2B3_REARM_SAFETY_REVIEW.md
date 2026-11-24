# SCLC S2B-3 — rearm safety review

**Status:** review complete for the eight pre-Gate-V2 properties.  
**Gate V2:** not approved. Do not enable `--v2-listen` or `--enable-rearm` on
the Pi.

**Evidence:** `tests/test_rearm_safety.py` (failure injection on the
prepare → persist → commit window), plus existing `tests/test_rearm.py` and
`RearmRejectionTests`.

## Property results

| # | Property | Result | Notes |
|---|---|---|---|
| 1 | Only authenticated authorized human can rearm | PASS | Executor `rearm` → `role_forbidden`. Human with `rearm_v1` succeeds. |
| 2 | Invalid certificates cannot rearm | PASS | Foreign-CA client fails TLS / never receives a successful human hello; latch unchanged. Unregistered fingerprints are dropped before hello (existing v2 behavior). |
| 3 | Rearm blocked while another task owns the controller | PASS | Active autonomous lease (not stopped) → `busy`; owner stays `AUTONOMOUS`. |
| 4 | Rearm blocked during emergency-stop transition | PASS | `stopping=True` and `stop_activated=False` → `busy`; latch remains. |
| 5 | Persistent store cleared safely / atomically | PASS | `persist_cleared` uses the same durable single-slot writer as stops (`tmp` + `replace` + `fsync`). Exactly one slot advances per clear. |
| 6 | Crash between prepare and commit cannot leave system incorrectly armed | PASS | See crash matrix below. In-memory latch gates `reserve_autonomy`; durable clear alone does not arm. |
| 7 | Daemon restart cannot accidentally clear the latch | PASS | `persist_generation(..., startup=True)` always ORs the latch. A cleared store becomes `daemon_restart` latched on the next start. |
| 8 | Default configuration cannot enable rearm accidentally | PASS | `V2Server(rearm_enabled=False)` by default; `procon.service` has no v2/rearm flags; `deploy_guard.py` refuses those flags in ExecStart. |

## Crash recovery matrix (property 6)

Order: `prepare_rearm` (memory unchanged) → `persist_cleared` (disk) →
`commit_rearm` (memory publish).

| Failure point | Disk | Memory | Can `arm`? | Recovery |
|---|---|---|---|---|
| Before `persist_cleared` | latched | latched | no | Retry rearm |
| After `persist_cleared`, before / without `commit_rearm` | clear at gen N+1 | latched at N | no | Retry: accept exact durable clear, then commit (fixed in this review) |
| Injected `commit_rearm` failure after durable clear | clear | latched | no | Same retry path |
| After successful commit | clear | clear | yes (until next stop/restart) | Normal |
| Process crash after durable clear, then daemon restart | clear then startup write | new process | no | Startup forces latch (`daemon_restart`) |

**Fix included in this review:** if `persist_cleared` raises stale because gen
N+1 is already a `human_rearmed` clear, `_rearm` loads that record and
continues to `commit_rearm` instead of leaving the live process stuck until
restart.

## Residual risks (accepted for Gate V2 later)

- Dual-slot redundancy is sequential, not a single multi-slot transaction.
  Load uses the highest generation; a crash during the atomic replace of one
  slot still fails closed via the prior slot.
- `OSError` during persist is fail-closed (latch unchanged). Mapped to a
  rejected v2 result after this review.
- Production certs, physical operator presence, and unit-file review remain
  Gate V2 prerequisites — not covered here.

## Gate V2 stance

Do **not** open Gate V2 yet. When opened, keep the checklist in
[SCLC_STAGE2B3_GATE_V2_ACTIVATION.md](SCLC_STAGE2B3_GATE_V2_ACTIVATION.md):
operator present, safe Switch state, verified certs, explicit approval, exact
unit config review, intentional `--enable-rearm`, no automatic rearm on
startup, documented rollback to v1-only / rearm-disabled.
