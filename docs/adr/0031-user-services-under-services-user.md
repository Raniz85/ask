# Manage per-user systemd units under `services.user`

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-03 | accepted |

## Context

`[services]` maps unit names to `enabled`/`disabled`/`masked` and is applied with
`systemctl` as root during converge. Some units must run in the user's session
instead — rootless Podman's `podman.socket`, Waybar, etc. — and are managed with
`systemctl --user` (ADR-0026 keeps a lingering user manager running for that).

## Decision

- The reserved `user` sub-table of `[services]` (or `[layers.<name>.services.user]`)
  holds per-user units: `[services.user]` with `"podman.socket" = "enabled"`.
  A `services.user` given as a single state string is rejected.
- The parsed model is `Services(system=..., user=...)`; unit names are normalized
  (`.service` suffix added when missing) and states validated in both tables.
  Merging across layers and the manifest keeps manifest precedence, separately
  for system and user units.
- Converge applies system units with `systemctl` as today, and user units with
  pyinfra's `systemd.service(..., user_mode=True, user_name=<user>)`, i.e.
  `systemctl --user --machine=<user>@.host`, which reaches the lingering user
  manager that `provision_user_session` starts earlier in the same converge.

## Consequences

- User units live in the user's manager, so they follow the user (linger), not the
  container boot; `disabled`/`masked` apply to the user manager only.
- The `user` key is reserved inside `[services]`: a system unit literally named
  `user` must be written as `"user.service"`.
- The converged-configuration hash changes shape (`services` dumps as
  `{"system": ..., "user": ...}`), so existing containers converge once more
  after upgrading.
