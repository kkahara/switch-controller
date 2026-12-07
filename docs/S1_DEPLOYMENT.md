# S1 — stop executing the upload account’s checkout as root

Status: implementation for review; **not activated or hardware-qualified**.
One finding: write access to `~/switch-controller` must not confer authority over
the next root service start, stop, or Python import. The daemon still runs as
root. Network binding, tokens, socket permissions, takeover, stop semantics
and report generation do not change in S1.

Offline evidence (2026-12-07): staged `55e5a46` plus only S1 in a disposable
Linux namespace with mapped root and non-root UIDs. The guard, self-test and
124 tests passed on the packaged files as `nobody`; that UID could not write
the release module or installation directory. The isolated base unit passed
`systemd-analyze verify`. This checks the packaging and privilege boundary,
not the Pi's effective unit, sudo policy, or USB behavior.

**Correction (hardware preflight, 2026-12-07):** that `55e5a46` + S1 run is not
the acceptance candidate. The live Pi runs `lease.py` byte-identical to the
*uncommitted* working-tree file (sha256 prefix `393f53421bae`; `HEAD` has
`0cb86fd6f555`); the other six runtime files match `HEAD`. The acceptance
candidate is therefore the working tree: live runtime bytes plus S1 only
(130 tests passed in the isolated namespace, staged digest
`29b9398705646537f6e2dec2e6dddc83e5f520e038cb2ec74ddb536654fff646` before
later doc edits; the final digest is the one printed at build time). Re-verify
by hash against the live files immediately before the window. Do not rebuild
from `HEAD` for S1, which would silently roll `lease.py` back.

## What is trusted

- The build workstation supplies a reviewed archive and its SHA-256. A digest
  identifies bytes; **it is not a signature**. The Pi administrator obtains
  the expected digest independently of the upload account. Review the actual
  working-tree modules being bundled, not just the Git commit name.
- The upload account can submit and test candidates. It must not be able to
  install a unit, edit its drop-ins, run arbitrary `sudo`, choose the approved
  digest as root, or replace the release tool. Check `sudo -l -U <upload-user>`
  as admin; retire the previous passwordless install permissions. If the
  account is also a full administrator, S1 prevents accidental execution of
  edited checkout files, **not** deliberate escalation by that administrator.
- Bootstrap the reviewed `release.py` independently through the Pi admin’s
  trusted channel as `/usr/local/sbin/procon-release` (root:root, 0755, with
  protected ancestors). For example, from a root-owned admin workspace:
  `install -o root -g root -m 0755 release.py /usr/local/sbin/procon-release`.
  Do not run or install a helper or unit as root from the upload checkout.
- `/opt/procon/releases/<sha256>` is the administrator’s release namespace;
  do not populate it manually. `stage` publishes a directory there only after
  verification and tests. `/opt/procon/current` selects one published release.
  Tokens, certs, drop-ins and `/var/lib/procon*` are not release artifacts.

## 1. Build, upload, test — no activation

On the workstation, `python3 -I release.py build /new/path/candidate.tar`
builds locally and prints the digest (output path must not already exist).
For S1 hardware qualification the candidate must be byte-identical to the
live runtime plus the deployment patch only. The builder packages working-tree
bytes, so compare the listed runtime files against the Pi's hashes before
building (see the correction above: `lease.py` is the uncommitted version).
The sudo policy matters too: if the upload account has `NOPASSWD: ALL`
(observed on this Pi), it can still escalate on purpose, so S1 closes the
accidental-edit path but not that one. Record the account's sudo scope in the
acceptance result and treat narrowing it as a separate decision.
Alternatively, in the existing Gate B upload window:

```bash
S2B_GATE_B_APPROVED=yes ./deploy.sh
```

`deploy.sh` runs the successor guard, builds from `release-files.txt`, prints
the workstation digest, uploads into a new private `/var/tmp/procon-upload.*`,
and runs the self-test and unit suite there as the non-root SSH account. No
files in the live checkout or installed release are changed. Keep the upload
path and workstation digest. A failed transfer/test is not an installation.

As the Pi administrator, with `SHA` set to the independently reviewed digest
and `UPLOAD` to the uploaded tar path:

```bash
sudo /usr/local/sbin/procon-release stage "$SHA" < "$UPLOAD"
```

The helper snapshots the input, verifies its digest, creates fresh regular
files with normalized permissions, and runs `deploy_guard.py`, the self-test
and unittest discovery on those exact bytes as `nobody` with a clean environment.
`runuser`, Python 3 and OpenSSL must be available. The tested directory is
published by rename. Retrying the same published digest is safe. Staging
does not stop the daemon or update `current`. Remove private upload/test
copies when no longer needed; retain the root-owned rollback release.

## 2. First migration — attended checkpoint

1. Record `systemctl cat procon.service` and `systemctl show procon.service
   -p FragmentPath -p DropInPaths -p ExecStartPre -p ExecStart -p ExecStopPost
   -p WorkingDirectory`. Save the exact base unit and drop-ins in a protected
   admin location. Record the current listeners, capabilities and latch state.
   The [activation record](SCLC_STAGE2B3_GATE_V2_ACTIVATION.md) says
   *no rearm*, but the drop-in observed on the Pi on 2026-12-07
   (`/etc/systemd/system/procon.service.d/v2-listen.conf`) **does** contain
   `--enable-rearm` ("Stage 2C Rearm Enablement"), with v2 on
   `127.0.0.1:47801` and certs under `/etc/procon/v2/`. Treat the live
   drop-in as authoritative and reconcile the docs separately. S1 must
   neither add nor remove any flag. A v1-only base unit is not a substitute
   for the effective configuration.
2. Before stopping anything, have a known-good rollback runtime staged: for a
   first migration, package the reviewed known-good controller modules and
   matching tests with the S1 packaging changes. Verify those runtime file
   hashes against the known-good baseline. For later releases, record the
   existing `readlink /opt/procon/current` digest. Prepare the matching
   root-owned unit/drop-ins for both versions. If first migration uses identical
   runtime bytes and the same digest, prepare a fallback unit/drop-in set with
   paths pinned directly to the staged baseline (`/opt/procon/releases/<sha>/`).
   Re-selecting the same digest alone is not a rollback drill. If a rollback
   target or the effective configuration is unknown, do not cut over.
3. Use an approved hardware window, operator at the Switch and Wi-Fi SSH.
   Confirm neutral and `stream=off` before stopping the **existing** service;
   verify gadget teardown/restore. Do not start a second daemon.
4. With the unit inactive, select the candidate and install the base unit
   **from the selected, protected path**:

   ```bash
   sudo systemctl stop procon.service
   sudo /usr/local/sbin/procon-release select "$SHA"
   sudo install -o root -g root -m 0644 /opt/procon/current/procon.service \
     /etc/systemd/system/procon.service
   ```

   Reconcile any live drop-in *before starting*: change old executable/script
   paths to the protected release and retain the Python isolation flags
   (`-EsBu`). Preserve the approved listener, certificate, registry, token
   and rearm settings exactly. Review environment files and executable search
   paths too. Never discard an override just to make the base unit pass.
5. `sudo systemctl daemon-reload`; verify the installed unit with
   `systemd-analyze verify /etc/systemd/system/procon.service` and inspect the
   effective `systemctl show` properties again. Use `namei -l` on the release,
   executables, unit and drop-ins; confirm the upload UID cannot write any
   component (including via ACLs). The v1 token in the user’s home is *data*,
   not an executable/import path. Only then `sudo systemctl start procon.service`.
6. Record the selected digest, service PID/command line, neutral status,
   listeners, fresh startup generation/latched state, and absence of unexpected
   restart loops. At the Switch, check enumeration, the transition to HID
   streaming and delivery/release of an agreed benign input. Do not infer
   HID delivery from a successful `systemctl start` or a v1 ACK.

## 3. Rollback — also an attended hardware checkpoint

With the same neutral/stream-off precondition, stop the service, then
`sudo /usr/local/sbin/procon-release select "$KNOWN_GOOD_SHA"`. Install the
matching protected base unit as above and restore its reviewed **S1-path**
drop-ins if configuration changed. Reload, verify the effective configuration,
start once, and repeat the hardware and listener checks. Never roll back the
safety store, initialization marker or credentials with the code. Each valid
daemon restart may legitimately advance the durable generation.

If staging fails, the old selection needs no repair. If unit migration or
startup fails after selection, leave the daemon stopped until the known-good
selection **and** matching configuration are restored. Record both digests,
physical stop/restore, HID behavior and the rollback result before calling S1
hardware-verified. Keep the old checkout for unprivileged clients; it is not
the root rollback target.

Session takeover and command/estop semantics are separate remediation
milestones. Each needs regression tests followed by its own attended hardware
checkpoint; a successful S1 migration or rollback does not qualify them.

## Acceptance record (2026-12-07)

**Status: S1 hardware acceptance PASSED for deployment packaging/selection/rollback.**
Residual: CLI/socket commands can stall while `stream=on` (HID via web controller still works); treat as a separate finding, not an S1 deployment failure.

- Candidate digest (workstation, independently built):
  `0630d38bb5ffe65bd76d52aa2ab224809c7a6bb803cebd2730a27a05b1ccc3ae`.
  Uploaded tar re-hashed on the Pi to the same value.
- Runtime modules in the candidate are byte-identical to the live checkout
  (`procon.py`, `lease.py`, `safety.py`, `emergency_stop.py`, `protocol_v1.py`,
  `protocol_v2.py`, `procon_send.py`, `add_procon_gadget.sh`). Differences are
  limited to the S1 files (`deploy.sh`, `deploy_guard.py`, `procon.service`,
  `release.py`, `release-files.txt`, `tests/test_release.py`) and two test
  files (`tests/test_pi_protections.py`, `tests/test_safety.py`).
- Pi-hardware finding: the full suite on the Pi Zero W initially failed
  `SclcGateTests.test_switchcap_client_is_rejected_until_enable_and_stop_interrupts_a_hold`
  in about 3 of 5 runs. `sclc_stop` intentionally closes the SCLC session, so
  the interrupted `tap` reply races the close; the test assumed a reply. The
  test now accepts reply-or-close and asserts the hold ends in under 800 ms.
  Product code is unchanged. The test passed 15/15 on the Pi afterwards.
- Pi full-suite results: 130/130 as the upload user (584 s), then 130/130 as
  `nobody` during `procon-release stage` (705 s). Allow ~12 minutes per run.
- `/usr/local/sbin/procon-release` installed root:root 0755
  (sha256 `781726365021fd5c...`). Release published at
  `/opt/procon/releases/<digest>`: no non-root-owned or group/other-writable
  members, no symlinks. `/opt/procon/current` does not exist yet.
- The daemon was not stopped or modified: still the original start time, still
  running from `~/switch-controller`.
- Sudo scope of `s3-coaching`: `(ALL : ALL) ALL` and `(ALL) NOPASSWD: ALL`.
  Deliberate escalation by that account remains possible (see above).

Cutover (attended, Switch powered off / stream=off):
- Saved pre-S1 unit+drop-in under `/root/s1-pre/` (unit
  `86691f77…`, drop-in `6a68fa14…` including `--enable-rearm`).
- Stopped service: gadget removed (`g_cdc` restored), listeners and
  `/run/procon.sock` gone.
- `procon-release select` → `/opt/procon/current` → digest
  `0630d38bb5ffe65bd76d52aa2ab224809c7a6bb803cebd2730a27a05b1ccc3ae`.
- Installed unit from `/opt/procon/current`; drop-in rewritten only for
  path + `-EsBu`; all live flags preserved (v2 loopback, certs, rearm).
- Start: PID from `/opt/procon/current`, listeners 47800/47801, socket
  0666, latch generation **277** (`daemon_restart`, `requires_human_rearm`).
- Switch on: UDC `configured`, `stream=on`, `imu=on`, NRestarts=0.
- Benign HID delivery: web controller (`switchcap-controller-ui`) from a
  LAN peer drove press/release and returned to Home while the new release
  was running. Local `procon_send.py` tap attempts often timed out while
  `stream=on` (see residual).

Rollback drill (stream=off; same digest, so paths were pinned):
- Installed `/root/s1-pre/fallback/{procon.service,v2-listen.conf}` with
  paths under `/opt/procon/releases/<digest>/` (not the symlink).
- Start succeeded: cwd and argv used the pinned release path; listeners
  and status OK; generation **278**.
- Restored the intended S1 unit/drop-in via `/opt/procon/current`; start
  OK; generation **279**; Switch on again → `stream=on`.

End state: service active from `/opt/procon/current` (digest above);
pre-S1 unit/drop-in retained in `/root/s1-pre/`; sudo remains
`NOPASSWD: ALL` for `s3-coaching`.

Previously pending (now done): prepare the pinned fallback unit and
drop-in (paths under `/opt/procon/releases/<digest>/`), then run sections 2
and 3 with hardware checks.
