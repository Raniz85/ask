# Tool runners are project-defined script providers

## Status

| date       | state    |
| ---------- | -------- |
| 2026-12-18 | accepted |

## Context

Projects already use tools such as just, make, and task to define common commands.
Duplicating those commands as Ask scripts would let them drift apart. Recipe names
must also participate in bare-command shortcut resolution. Discovery and execution
must share the container preparation so a shortcut does not repeat startup,
convergence, user-session setup, or discovery.

## Decision

- Project `ask.toml` opts into tool runners with an ordered `tool_runners` list;
  flavour files and layers cannot configure them.
- Explicit scripts take precedence, followed by tool runners in their configured
  order. The first runner containing the requested recipe supplies the command.
  Explicit scripts do not trigger discovery or container preparation before execution.
- Recipe discovery and execution run inside the project's container with the same
  uid, gid, cwd, and merged environment. Discovery is captured and noninteractive;
  final execution inherits stdio and propagates its exit code.
- Runner discovery lazily uses the normal converged-container path, starting stopped
  containers and following existing missing-container creation rules. Bare runner
  shortcuts hand the prepared invocation and final argv through an invocation-scoped
  context so preparation, discovery, and user-session startup happen exactly once.
- Supported runners are just, make, and task. Just discovery uses
  `just --ceiling <project_dir> --summary` through the injected capture callback,
  accepts only guest status 0, and matches whitespace-separated recipe names. Just
  execution appends the recipe name and its arguments to
  `just --ceiling <project_dir>`.
- Make discovery uses `make --directory <project_dir> --no-print-directory
  --print-data-base --question` through the injected capture callback, accepts guest
  statuses 0 and 1, selects only the outer (last) complete `# Files` database ending
  in the finished marker, and rejects trailing partial output. Make execution
  appends the target followed by its arguments; those arguments retain native Make
  option, goal, and variable-assignment semantics rather than becoming generic
  positional recipe parameters. No `--` is inserted, and target names beginning
  with `-` are rejected before capture because target-first execution would parse
  them as options.
- Task discovery uses `task --dir <project_dir> --list-all --silent` through the
  same callback, accepts only guest status 0, and compares complete `splitlines()`
  entries so spaces are preserved and substrings do not match. Silent listing
  includes tasks without descriptions and aliases as separate names; internal tasks
  remain hidden. Task execution uses
  `task --dir <project_dir> <name> -- <args...>`. Trailing arguments are exposed as
  `.CLI_ARGS` and `.CLI_ARGS_LIST`, not automatically appended to shell commands;
  Taskfiles must opt in. Names beginning with `-` or containing `=` are rejected
  before capture because Task would parse them as options or variable assignments.
- Runner configuration is on-demand dispatch configuration and does not affect
  convergence fingerprints.

## Consequences

- The container needs the runner installed for both discovery and execution.
  Discovery may start or create the container even when no recipe matches. Guest
  discovery failures mean no match (Just and Task accept only status 0; Make also
  accepts status 1); infrastructure exceptions, including capture status 255,
  propagate.
- Make discovery evaluates the Makefile inside the prepared container. Parse-time
  expressions and exceptional recursive/`+` recipes may run there, so discovery is
  not side-effect-free, but those effects are confined to the container.
- Make excludes builtin and implicit/static-pattern recipe records. This can also
  hide an explicit target with no recipe of its own when Make attaches an implicit
  recipe. The special-target filter is limited to the GNU Make Special Targets
  manual's set; actual multi-suffix rules are excluded too, while other
  dot-uppercase names and escaped `%` targets remain eligible.
- Task discovery evaluates Taskfiles and dynamic variables and may fetch remote
  includes inside the prepared container. Discovery is therefore not side-effect-
  free, although those effects are confined to the container. Task recipe arguments
  require explicit Taskfile interpolation, and option/assignment-like task names
  cannot be exposed safely through Task's CLI.
- Adding another runner requires a registry implementation that uses the injected
  captured-command callback for discovery and constructs the final command; merely
  listing its name is not sufficient.
- Bare-command resolution retains its existing ambiguity checks across scripts,
  recipes, agents, and IDEs, and cleans up prepared state on every exit path.
