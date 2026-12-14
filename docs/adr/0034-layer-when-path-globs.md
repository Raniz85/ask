# Layer `when.path` glob conditions

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-14 | accepted |

## Context

`docs/adr/0019-apply-flavour-layers-by-condition-and-order.md` lets a layer apply when one of
the file names in its `when.files` exists in the project directory. Projects cannot always be
recognized by their contents, though: a personal project tree, a shared mount, or a checkout
location is a property of the project's path, not of the files in it.

## Decision

A layer's `when` table gains a `path` key alongside `files`: a list of glob patterns matched
against the project's absolute path with `pathlib.PurePath.full_match` semantics (`*` does not
cross directory separators, `**` does). `~` at the start of a pattern expands to the home
directory, escaped so glob metacharacters in it stay literal. A layer applies when any
condition matches: one of `when.files` exists in the project directory, or one of `when.path`
matches the project path. A `when` table with neither key is rejected. The base layer's existing
ban on `when` is unchanged.

## Consequences

- Layers can key off where a project lives, e.g. `path = ["~/work/**"]`, without naming files.
- Matching costs no file lookups when only `path` is used; `ask dump` shows which file or path
  pattern matched each conditional layer.
- The effective configuration still changes when a project's path starts or stops matching, so
  Ask offers to converge.
- Glob semantics differ from the flavour-level `when.path` regexes in
  `docs/adr/0018-select-the-environment-through-flavours.md`; both are named `path` because each
  matches the project's path at its own level.
