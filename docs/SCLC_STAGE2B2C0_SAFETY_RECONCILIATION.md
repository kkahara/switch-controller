# SCLC S2B-2C0 safety-v2 reconciliation

Offline only. Nothing in this slice was copied to the Pi or restarted there.

## Answer

Yes. S2B-2B's task lease and emergency stop can live on the Pi's safety-v2
continuity store. The lease does not require the safety-v1 marker layout.
The local tree now keeps the deployed v2 store and adds the lease hooks on
top of it. It does not replace v2 with v1.

## What was compared

| Source | Local tree before this slice | Pi `~/switch-controller` (2026-11-12 / 2026-11-10) |
|---|---|---|
| `safety.py` | 362 lines, `procon-safety-v1` only | 577 lines, reads v1 and v2, writes v2 |
| `emergency_stop.py` | S2B-2A/2B coordinator | **Not deployed.** `procon.py` imports it only if `--v2-listen` is set, and that flag is not in the service |
| `procon.py` `activate_emergency_stop` | Cause-aware fence shared with task cancel | Same fence, but `stop_transition()` with no cause argument |
| Startup | In-memory `generation + 1`, always cause `daemon_restart` | `load_with_continuity` and `persist_generation` only when the high-water is verified |

The Pi also has `SclcGate` in `safety.py` and matching checks in its
`protocol_v1.py`. That gate is a runtime v1 session switch. It is preserved
in local `safety.py`. The local v1 listener is not rewired to it here; that
wiring is separate from marker continuity.

## Marker formats

Both formats are one JSON object plus a SHA-256 checksum of the canonical
payload. The checksum is not an HMAC.

Safety-v1 payload:

```json
{"schema":"procon-safety-v1","generation":4,"requires_human_rearm":true,"cause":"legacy_stop"}
```

Safety-v2 payload adds continuity:

```json
{"schema":"procon-safety-v2","generation":13,"requires_human_rearm":true,"cause":"store_initialized","continuity":"verified"}
```

`continuity` is `verified` or `lost`. A v1 record has no continuity field.
The separate initialization marker is `procon-store-initialized-v1` at
`/var/lib/procon.initialized`, outside `/var/lib/procon`, and names the state
directory. The Pi's observed slots on 2026-11-23 were v2, generations 12 and
13, latch set, cause `store_initialized`, continuity `verified`.

## Behavior added by safety-v2

- Reads a v1 record and a v2 record. New writes are v2.
- `load_with_continuity` reports whether both slots, the initialization
  marker, and `continuity: verified` agree. Fail-closed states
  (`partial_write`, `missing_or_corrupt`, `conflicting_records`,
  `incomplete_redundancy`, `generation_out_of_range`) never count as a
  high-water.
- `initialize_store` creates generation 0, latched, in both slots, then
  publishes the marker. It refuses if the marker or any store file already
  exists, so lost history cannot be re-blessed.
- `persist_generation` moves the high-water without clearing a latch.
  Startup passes `startup=True`, which forces the latch and, when the
  previous record was clear, records cause `daemon_restart`.
- `persist_latched` still stores a newer stop. On a verified store the new
  slot stays `verified`. On a store that is not continuous the new slot is
  `lost`. A stop does not invent continuity.
- The generation counter is an unsigned 64-bit value. It does not wrap.
  `reserve_autonomy` requires `generation_ready` in addition to a clear latch.
- Startup persists the next generation only when continuity is verified.
  Otherwise the process stays latched and `generation_ready` is false.
- `SclcGate` can disable v1 clients whose name starts with `switchcap`,
  excluding `switchcap-controller-ui`. Enabling it requires
  `generation_ready`.

## What S2B-2B assumed from safety-v1

- `StopMarkerStore(directory)` and `persist_latched(generation, cause)` are
  enough. That call shape still works. v2 decides the continuity flag.
- `reserve_autonomy` refused only for a latch, a stop, or an existing owner.
  v2 also refuses when `generation_ready` is false or the counter is
  exhausted. Lease arm now treats a missing high-water as `rearm_required`.
- Startup always minted `generation + 1` in memory, including over clear or
  unreadable records. v2 will not mint a generation the store cannot verify.
  Tests that expected that bump on an untrusted store now expect the
  high-water to stay put and autonomy to stay refused.
- `stop_transition` always meant cause `emergency_stop`. The lease still
  passes `lease_expired`, `attach_timeout`, and `task_expired`. Those causes
  are stored only when the counter advances. Exhaustion still records
  `generation_exhausted`.
- Ordinary cancel does not call the store. That matches `reserve_autonomy`,
  which also bumps the in-memory generation without a marker write. A crash
  before the next `persist_latched` or `persist_generation` drops that
  in-memory value. The next verified startup continues from the last durable
  high-water. Cancel does not write `lost` over a verified store and does
  not clear the latch.

## Migration of `/var/lib/procon`

No file on the Pi is rewritten by this slice. When a later deploy is
reviewed, the reconciled process must:

1. Leave `/var/lib/procon/stop-latch.a`, `stop-latch.b`, and
   `/var/lib/procon.initialized` in place.
2. Open the store as `StopMarkerStore("/var/lib/procon", "/var/lib/procon.initialized")`.
3. Not call `initialize_store` on that directory.
4. Not run the old v1-only writer. It cannot read these slots and would
   replace a verified slot with a v1 record.
5. Let normal startup call `persist_generation(current + 1, startup=True)`.
   On the observed generation 13 store that durable result is generation 14,
   latch still set, continuity still `verified`, provided the marker is valid.
6. Treat a pair of v1 records, a missing marker, or `continuity: lost` as
   fail-closed. Do not rewrite them as `verified`.

There is no automatic v1-to-v2 promotion.

## Compatibility strategy

The deployed v2 module is the base. S2B-2B adds `grant_is_current`,
`cancel_transition`, `finish_cancel`, and a stop cause, and it keeps the v2
exhaustion rule. `emergency_stop.py` still ends at `persist_latched`; the v2
store chooses `verified` or `lost`. Lease arm requires `generation_ready`.
Rearm remains unimplemented, so a normal startup still cannot arm.

## Tests

`tests/test_safety.py` covers a v1 pair that loads without continuity, a
verified startup that advances the high-water and stays latched, an unmarked
clear history that does not advance, a `lease_expired` write that stays
`verified`, a stop on an empty store that is `lost`, refusal to re-initialize
an existing store, and a cancel that does not rewrite the marker.
Existing emergency-stop and lease tests cover the runtime fence. They were
adjusted only where they required a v1 startup to invent a generation.
