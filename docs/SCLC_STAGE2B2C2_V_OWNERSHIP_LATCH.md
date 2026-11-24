# SCLC S2B-2C2-V — ownership and latch interaction

**Status:** verified on a fake pad and temporary stores. No SSH, no deploy,
and no service restart. This does not approve Gate B1 or the v2 listener.

`tests/test_ownership_latch.py` covers the five interactions. The lease-owner
cases start from an in-memory clear latch. Daemon startup does not produce
that state.

1. A disposable copy of the observed generation 13/12 store, with a valid
   marker, starts at generation 14 with the latch set and `generation_ready`
   true. SCLC can be enabled and can press a button. `lease.arm` returns
   `rearm_required`, and `reserve_autonomy` is refused. The slot and marker
   bytes are unchanged.
2. A human takeover stops that SCLC session, neutralizes the button, and
   leaves generation 14 latched. A new SCLC client is rejected with
   `sclc_disabled`. After SCLC is enabled again, it still cannot displace
   the human session (`busy`). The store bytes stay unchanged.
3. While a lease owner is autonomous, an enabled SCLC client and a human
   client are both rejected with `busy`. A v1 `press` raises
   `OwnershipDenied` and does not change the buttons. The latch remains
   clear until expiry or estop.
4. Lease expiry calls the shared `StopCoordinator.submit("lease_expired")`.
   The gate and the written slot end latched with that cause, and the owner
   returns to none. Ordinary cancel returns `latch_durable` false, does not
   call `submit`, and writes no store file.
5. A v2 human `rearm` against the generation-14 startup gate is rejected
   with `rearm_disabled`. The latch, cause, generation, and store bytes
   stay as startup left them.

The attended sequence is unchanged: wait for the Switch window, approve
Gate B1 explicitly, deploy the v1 daemon, validate the physical restart,
and only then consider a separate v2 approval. S2B-3 stays after the
hardware lease validation.
