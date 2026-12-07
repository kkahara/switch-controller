# S2 — Network boundary and control credentials

Status: implementation for review; **not activated or hardware-qualified**.
One finding: a peer that can reach the Pi, or that can open the world-writable
control socket, must not obtain controller authority from an ambient cleartext
credential. Session takeover, command lifecycle, and the CLI hang while
`stream=on` are out of scope.

## Finding

The shipped unit binds protocol v1 to every IPv4 interface. TCP carries the
shared bearer token in cleartext. The same secret admits observe and control;
the peer picks role, takeover, and client label. Separately, `/run/procon.sock`
defaults to mode `0666`, so any local UID can drive manual input. Enabling the
loopback mTLS v2 listener does not wrap or protect v1.

## What changes

1. **Fail-closed v1 bind.** Server-side bind parsing mirrors v2: only an
   explicit `HOST:PORT` is accepted; non-loopback requires
   `--v1-allow-network`. The packaged unit listens on `127.0.0.1:47800`.
2. **Token file as a secret.** `read_token_file` refuses a path that is
   group- or world-readable/writable. Activation rotates any token that was
   previously sent over an untrusted link.
3. **Unix socket membership.** Default mode is `0660` with group `procon`.
   Creating the group and adding the deploy/UI accounts is part of activation,
   not of `deploy.sh`.

Client-side `parse_listen` (used by `procon_send.py` to *connect*) is unchanged:
operators may still target a remote host. Only the daemon’s bind path is gated.

## What does not change

- Protocol v1 message formats, hello fields, or SCLC client labels.
- v2 mTLS, roles, or rearm.
- Ownership latch, stop coordinator, or session takeover semantics (S3).
- Diagnosis of the `stream=on` CLI stall (independent track).

## Trust model after S2

- Loopback v1 is for co-resident or SSH-forwarded clients. The Mac/web UI that
  today speaks cleartext v1 to `0.0.0.0:47800` must either:
  - use an authenticated tunnel to `127.0.0.1:47800`, or
  - temporarily keep LAN reachability with an explicit drop-in
    `--v1-allow-network` (residual cleartext risk; prefer tunnel or v2).
- The Unix socket is not a public API for every local account.
- A digest still identifies release bytes; it is not a network credential.

## 1. Regression tests before activation

Hardware-free checks must pass on the workstation and as `nobody` during
`procon-release stage`:

- Non-loopback v1 bind without `--v1-allow-network` is rejected.
- Loopback bind is accepted; `0.0.0.0` / LAN addresses need the opt-in.
- World-readable or group-readable token files are rejected.
- Control socket is created mode `0660` and owned by the configured group
  when the group exists.
- Packaged `procon.service` listens on `127.0.0.1:47800` and does not set
  `--v1-allow-network`.

Do not activate on a live Pi from a failing suite.

## 2. Activation — attended checkpoint

Precondition: S1 release selected; operator at the Switch; `stream=off`;
Wi-Fi SSH. Record the effective unit/drop-in before changing listeners.

1. Create group `procon` if missing; add accounts that must use the Unix
   socket (`usermod -aG procon …`). New group membership needs a fresh login.
2. Ensure the v1 token file is mode `0600` and owned by its intended account.
   If the token ever crossed the LAN in cleartext, rotate it and update every
   client copy before restart.
3. Stage/select an S2 release under `/opt/procon` (S1 process). Update the
   drop-in so the effective `ExecStart` uses `/opt/procon/current`, `-EsBu`,
   `--v1-listen 127.0.0.1:47800`, and does **not** add `--v1-allow-network`
   unless the transitional LAN exception is explicitly accepted. Preserve v2
   loopback, certs, and rearm flags exactly.
4. Stop → select → install unit → reconcile drop-in → `daemon-reload` →
   verify → start (same physical gates as S1).
5. Prove from another host that TCP `47800` no longer accepts connections
   (connection refused / filtered). Prove loopback v1 with the token still
   works. Prove the Unix socket rejects a non-group UID and accepts a group
   member. If using a tunnel for the web UI, prove one benign control session
   through the tunnel. Do not infer safety from a green unit start alone.

## 3. Rollback

With `stream=off`, restore the previous release digest and the saved unit /
drop-in that bound `0.0.0.0` only if that residual exposure is accepted as the
rollback target. Prefer rolling back to a known-good S2 loopback build. Never
roll back the safety store with the code.

## Out of scope (later milestones)

- Distinct credentials for human vs automation vs observe (S3 / identity).
- Hello deadlines and connection admission limits (availability finding).
- CLI hang while HID streaming.
- Making v2 the only remote control path (optional follow-on once clients move).
