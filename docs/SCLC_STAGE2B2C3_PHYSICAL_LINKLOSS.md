# SCLC S2B-2C3 — physical link-loss STOP validation

**Status:** complete (cases 1–5 PASS). No v2. Safety store still
generation 13/14, latch set, cause `store_initialized` (pre-reboot run);
post-reboot rehandshake used a fresh SCLC epoch pair (1→2).

## Case results

| # | Behavior | Result | Evidence |
|---|---|---|---|
| 1 | USB write failure / report stall triggers STOP | PASS | Journal `SCLC link lost (report_stall)`; also `write_errno_108` on case 4 |
| 2 | USB rehandshake triggers STOP | PASS | `link_lost:usb_80_05`; journal `SCLC link lost (usb_80_05)` |
| 3 | SCLC hold is neutralized | PASS | `sclc_stop` … `"neutralized":true`; pad `buttons=00 80 00` |
| 4 | Human input not cleared by SCLC-specific stop | PASS | Human A kept (`08 80 00`) after `link_lost:write_errno_108`; SCLC takeover was `busy` |
| 5 | New stream waits for prior STOP | PASS | After `usb_80_05` STOP, `USB 80 04` starts stream only after `sclc_stop`/`session_closed_neutral` |
| — | Physical neutralization latency | measured | see below |

## Timing (2026-11-24 00:02:31–00:02:39 CST) — case 1 stall

Pi monotonic ns from journal:

| Event | `pi_mono_ns` |
|---|---:|
| SCLC press A ok | 54182049316672 |
| Last ping ok (end) | 54189993895296 |
| `sclc_stop` (`link_lost:report_stall`) | 54190099476693 |
| `session_closed_neutral` | 54190101468682 |

- Operator wait (press → link-loss): ~8.05 s (includes time to unplug).
- Once stall STOP ran: last ping end → `sclc_stop` ≈ **105.6 ms**.
- `sclc_stop` → session closed ≈ **2.0 ms**.
- Stall gate in code: `LINK_STALL_S = 0.5` s of failed `0x30` writes before `_link_lost("report_stall")`.

Note: after unplug, status can still show `stream=on` because report-stall
STOP does not clear the stream flag; only USB `80 05` does.

## Case 4 detail (2026-11-24 00:04 CST)

Human `procon_send` held A; SCLC takeover rejected `busy`. After unplug:
`sclc_reason=link_lost:write_errno_108`, `kept_human_press=True`,
`PASS_HUMAN_RETAINED`. Operator wait ≈ 5.8 s. Pad later neutralized for cleanup.

## Case 2 + 5 (2026-11-24 00:44–00:45 CST)

Procedure: data USB unplugged → `systemctl restart procon` while offline
(`stream=off`) → `sclc-enable` + control session → plug on cue.

| Event | `pi_mono_ns` / note |
|---|---|
| `sclc_enable` epoch 1 | 353471250161 |
| session open `switchcap-linkloss` | 353543704171 |
| Last ping ok before handshake | 359614445880 |
| USB `80 05` | clears stream |
| `SCLC link lost (usb_80_05)` | STOP started |
| `session_closed_neutral` | 359834275579 |
| `sclc_stop` `link_lost:usb_80_05` `neutralized:true` epoch 2 | 359835745196 |
| USB `80 04` starting 0x30 stream | **after** STOP lines above |

- Operator wait (arm → plug/STOP): ≈ **6.34 s**.
- Last ping → `sclc_stop` ≈ **221 ms** (includes USB enumerate + `80 05`).
- `session_closed_neutral` → `sclc_stop` ≈ **1.5 ms**.
- Case 5: no forced `link-loss STOP still running` log — STOP finished before
  `_start_stream`; journal order still shows stream start only after STOP.
- Final status: `stream=on`, `sclc_enabled=false`, reason `link_lost:usb_80_05`.

## Next

Hardware lease validation, then S2B-3. Do **not** enable v2 yet.
