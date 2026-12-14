# Bind mount tables

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-14 | accepted |

## Context

`bind_mounts` entries are plain host paths, mounted read-write at the same
path in the container and required to exist. That cannot mount a file at a
different path (e.g. a dedicated SSH key as `~/.ssh/id_rsa`), mount it
read-only, or mount something only when it happens to exist on the host.

## Decision

A `bind_mounts` entry is either a path or a `BindMount` table with `source`,
optional `target`, `readonly` (default `false`) and `required` (default
`true`). A plain path is shorthand for a table with only `source`.

`~` in `source` expands to the host home when the configuration is loaded.
`~` in `target` expands to the container user's home (`/home/<user>`) when the
mounts are resolved, like agent and IDE mounts; a target must be absolute or
start with `~`. Without a target the source path is mounted at the same path.

A mount with `required = false` whose source is missing is neither reported by
validation nor mounted.

## Consequences

- Plain-path entries keep their behaviour.
- Bind mounts are serialised as tables in the converged configuration, so the
  configuration hash of every container changes once and existing containers
  converge again.
- Whether an optional mount is present is decided at converge time: creating
  or deleting its source takes effect on the next converge.
- Identical entries across layers are still mounted once; two different
  entries with the same target collide on the device name derived from the
  container path (ADR 0008) and the later one wins.
