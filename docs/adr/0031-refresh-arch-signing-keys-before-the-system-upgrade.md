# Refresh Arch signing keys before the system upgrade

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-01 | accepted |

## Context

On Arch, `ask converge` installs packages with `pacman -Syu`, a full system
upgrade. When the `archlinux-keyring` package is upgraded in that run, pacman
may have to verify the new keyring (and other packages) against the old keys,
and signature checks can fail with the stale keyring — the classic "key could
not be looked up locally" / corrupted package failure mid-upgrade.

Tool managers like mise are irrelevant here: package-managed mise has
self-update compiled out and is upgraded by the same `pacman -Syu`, so the
only fix is making sure the keyring itself is current before that upgrade.

## Decision

On converge, for the `arch` distribution only, right after attaching the
shared pacman cache and before any packages are installed, Ask runs:

- `pacman-key --refresh-keys`
- `pacman -Sy --noconfirm archlinux-keyring`

The refresh comes first: the image's keyring can lack the trust path for
the key signing the new keyring package ("signature from ... is unknown
trust"), and refreshing master key signatures from the keyservers repairs
that before pacman has to verify the reinstall. Both run as root in the
container and fail the converge on a non-zero exit. Debian needs nothing:
apt keys are installed per-repository with `signed-by` and rotate with
those repositories.

## Consequences

- A converge that upgrades `archlinux-keyring` upgrades it in a dedicated
  step with fresh, refreshed keys instead of mid-`-Syu` with stale ones.
- The refresh needs network access to the keyservers on every arch converge,
  like the package sync it precedes.
- Two extra pacman invocations per arch converge; negligible next to the
  full upgrade they protect.
