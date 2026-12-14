# User-managed Incus storage volumes

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-14 | accepted |

## Context

Bind mounts expose host directories, but some data should persist in the
container image's own storage and survive `ask destroy` and
`ask create`: it should not live on the host at all. Incus custom storage
volumes provide exactly that, and Ask already attaches shared cache volumes
(ADRs 0015, 0028, 0029), but only for Ask's own state.

## Decision

Layers and the manifest accept `[[volumes]]` tables with a `name`, a
container `target`, `global` (default `false`), and `initial_copy`
(default `false`). A global volume's Incus volume name is the configured
name, so all asks declaring it share one volume. A local volume's name is
prefixed with the ask's container name: `__<ask>__<name>`.

`initial_copy` names a host path copied into the volume when it is first
created (`incus storage volume create ... initial.copy=<path>`). Because
`initial.copy` is a very recent Incus feature, it is only passed to Incus
when set; the default `false` leaves the command untouched so older Incus
versions keep working.

At converge, each desired volume is created in the `default` pool if missing
and attached under a device name derived from volume name and target
(`volume-<slug>`). Ask-managed `volume-*` devices no longer desired are
detached. `~` in `target` expands to the container user's home, like bind
mount targets. Volume targets under the container home are chowned to the
container user, like bind mounts.

Volumes are never deleted: destroying an ask detaches its devices but the
local volumes remain in the pool, so recreating the ask mounts the same data.

## Consequences

- Global volumes are shared state between asks by name; two asks mounting
  different targets from the same global volume see the same data at
  different paths.
- Local volume names cannot collide across asks because of the `__<ask>__`
  prefix; the prefix also keeps them distinguishable from Ask's own
  `ask-*` volumes.
- The volumes are part of the converged configuration, so adding or removing
  one triggers a re-converge like any other configuration change.
- Deleting a volume's last referencing ask does not delete the volume; that
  stays manual (`incus storage volume delete`), matching the cache volumes.
