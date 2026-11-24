# SCLC S2B-2B local task lease

Status: local implementation and fake-Pi verification only. Rearm stays
disabled. No Mac authority arbiter, production credential provisioning,
physical recovery, or hardware deployment is implemented or authorized by
this file.

## What this slice adds

The opt-in v2 listener accepts a lease coordinator beside the S2B-2A stop
coordinator. Hello then advertises `autonomy_lease_v1`, `autonomy_arm_v1`,
and `ownership_bridge_v1`. `ping` and `state` are allowed for every
authenticated role and do not renew a lease.

| Operation | Role | Effect |
|---|---|---|
| `arm` | human | Requires a clear latch, owner none, no human session, and full neutral. Reserves autonomy, increments the generation, and returns a single-use attach nonce. The executor identity must be a provisioned executor certificate fingerprint. |
| `attach` | executor | The named certificate consumes the nonce once and receives a lease. Expiry is `min(now + TTL, task deadline)`. |
| `lease_renew` | executor | Extends that lease only, up to the task deadline. The first renewal is immediate. Later renewals closer than 200 ms are rejected. The advertised target remains 250 ms. |
| `cmd` | executor | `press`, `release`, `dpad`, `stick`, `neutral`, and `rotate_pitch` of 50–250 ms. `tap` and a longer rotation are rejected. Queue residence is capped at 100 ms and depth at 8. |
| `cancel` | human | Invalidates that task, drops queued commands, and priority-neutralizes. It does not persist `requires_human_rearm`. |
| `rearm` | any | Still `rearm_disabled`. Nothing clears the latch. |

A command result of `ok` requires a confirmed `0x30` report. Without a stream
the pad update is reported as `applied` with `not_streaming`; that is not a
transmission claim. v2 commands do not take `command_lock`, so stop and
cancel are not queued behind an ordinary v1 command.

## Expiry and loss

An unattached arm, a missed renewal, or the task deadline calls the existing
emergency-stop transaction. That latches `requires_human_rearm`, neutralizes,
and invalidates the grant. Ownership returns to none only when that
transaction reaches status ok, including HID confirmation. A degraded stop
stays latched and continues to block legacy mutation until a later successful
stop or daemon restart.

Daemon startup still forces the latch. With rearm disabled, a normally
started daemon cannot complete `arm`. The clear-latch path exists so tests,
and a future rearm slice, can exercise it. One expiry write fills a single
marker slot; `load()` then fails closed as incomplete redundancy, while the
written slot carries `lease_expired`, `attach_timeout`, or `task_expired`.

Approved production limits remain 1000 ms TTL, 250 ms renewal target, 100 ms
queue deadline, 250 ms direct-command cap, and 30000 ms task cap. Tests may
shorten the TTL. They do not change the daemon defaults.

## Verification

`tests/test_lease.py` and the v2 TLS test cover refusal while latched, not
neutral, or while a human session exists; single-use attach; v1 mutation
denied during the lease; ordinary cancel without a latch and with human
control restored afterward; queue deadline; renewal capped at the task
deadline; and 100 cancel-versus-motion races. Those races finished neutral,
with pitch back at zero, and without setting the latch.

Expiry detection used a 30 ms TTL for 100 repetitions so the measured value
is overshoot after the deadline, not a 1000 ms wait. On this Mac host, with
a fake Pi and no Switch:

| Scenario | p99 overshoot | Maximum overshoot |
|---|---:|---:|
| Lease expiry after a 30 ms TTL | 0.985 ms | 0.992 ms |

The S2B-0 acceptance window is p99 ≤ 1200 ms and maximum ≤ 1300 ms from the
last renewal receipt plus the 1000 ms TTL, which allows 200 ms and 300 ms of
overshoot. The observed overshoot is inside that slack. It is not a
measurement on Raspberry Pi hardware, and it does not exercise the full
1000 ms production TTL end to end.
