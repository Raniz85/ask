# Write configured files in the container

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-07 | accepted |

## Context

Flavour layers and `ask.toml` can mount host files into the container
(`bind_mounts`), but there is no way to create a file in the container with
fixed content — e.g. an `authorized_keys` entry or an `/etc` drop-in. Custom
pyinfra taskfiles can do it, but they are an escape hatch outside the
declarative configuration.

## Decision

Both configuration layers get a `files` list of `ManagedFile` entries with a
container `path` (a `~`-relative path expands to the container user's home) and
required `content`, plus optional `mode` (an octal integer between `0` and
`0o777`), `user` and `group`. In a flavour it is `[[layers.<layer>.files]]`, in
`ask.toml` it is `[[files]]`.

During converge the files of the applied layers are merged bottom-up with the
manifest on top: an entry in a higher layer overrides every lower-layer entry
with the same `path`, keeping the lower entry's position. The merged list is
provisioned with pyinfra's `files.put`, one operation per file.

## Consequences

- A file placed under the container user's home (`/home/<user>/...`) defaults
  to that user and its primary group as owner; an explicit `user`/`group` on
  the entry still wins. Files outside the home keep pyinfra's default (root).
  Missing parent directories of a home file, up to the home itself, are
  created owned by the container user and its group (a `files.directory` op
  per missing ancestor), so the root-run `files.put` can write into them.
- Files declared in configuration are idempotent: converge rewrites them when
  the content changes, since the merged list is part of the converged
  configuration hash.
- The paths of the configured files are recorded on the container
  (`user.ask.files`, like managed packages); a file a previous converge wrote
  but the configuration no longer lists is deleted on the next converge.
- `mode` is a strict octal integer, so a mode like `0999` or `"644"` is
  rejected with a validation problem instead of being silently misapplied.
