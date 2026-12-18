# Agent authentication state is writable

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-18 | accepted |

## Context

Agents must be able to re-authenticate inside their containers and persist the
updated credentials on the host. Authentication state can include SQLite databases
and their WAL/SHM sidecars, all of which require writes. Existing containers may
still have authentication devices mounted read-only.

## Decision

- Every agent state mount is writable by default, including authentication state.
- `auth = false` omits the agent's authentication paths.
- Convergence compares an existing bind device's `readonly` option with the desired
  mount and replaces the device when they differ, so existing containers converge
  to writable authentication state.

## Consequences

Container processes can modify host credentials and other agent state. Only
trusted agents and projects should receive these mounts; `auth = false` remains
available to omit authentication state entirely.
