# Ask

> _ask_ \[as:k\] liten låda -- [SAOL](https://lexin.nada.kth.se/lexin/#searchinfo=both,swe_swe,ask;)

> _ask_ _noun_
> a case for holding
> something -- [Cambridge Swedish/English dictionary](https://dictionary.cambridge.org/dictionary/swedish-english/ask_1)

_Ask_ creates persistent, isolated, declarative development environments for your projects.
Each project gets its own [Incus](https://linuxcontainers.org/incus) container,
provisioned with [PyInfra](https://pyinfra.com),

Distributions inside the containers are limited to Arch Linux and Debian right now.
More distributions may come in the future.

## Installation

<details open>
<summary>UV</summary>

```shell
$ uv tool install git+https://github.com/raniz85/ask.git
```

</details>

<details>
<summary>pipx</summary>

```shell
$ pipx install git+https://github.com/raniz85/ask.git
```

</details>

You also need [Incus](https://linuxcontainers.org/incus) installed and initialised (i.e. run `incus admin init`)
on your host.
`ask setup` will attempt to install and help you set up Incus,
but to get everything right,
it is best if you [do it yourself](https://linuxcontainers.org/incus/docs/main/installing/).

## Getting started

Run the one-time setup to configure Incus for rootless containers and create a default flavour:

```shell
~/ $ ask setup
```

Then, in any project directory, create its manifest:

```shell
~/ $ cd ~/my-project
~/my-project $ ask init
```

Edit the generated `ask.toml` to declare packages, bind mounts, services, tool managers, scripts and custom pyinfra
taskfiles.
Shared container configuration lives in flavour files under `$XDG_CONFIG_HOME/ask/flavors/`.

Once configured, create the container with

```shell
~/my-project $ ask create
```

The container will be created and provisioned using your configuration.

## Daily usage

Enter the project's container with a shell:

### Start a shell

```shell
~/my-project $ ask enter
raniz@my-project ~/my-project $ _
```

Use `ask enter --root` for a root shell in the container.

### Run scripts and recipes

Run a script defined in `ask.toml` without entering the container:

```shell
~/my-project $ ask run test
```

Projects can also expose tool runner recipes as scripts:

```toml
tool_runners = ["just", "make", "task"]
```

Explicit scripts take precedence, followed by enabled runners in their configured
order. The runner must be installed in the container for both recipe discovery and
execution. Discovery starts a stopped container and follows the normal missing-
container creation rules. Explicit scripts do not trigger discovery. Supported
runners are `just`, `make`, and `task`.

Just discovery runs `just --ceiling <project_dir> --summary` and matches
whitespace-separated recipe names. Execution appends the recipe name and its
arguments to `just --ceiling <project_dir>`.

Make discovery runs `make --directory <project_dir> --no-print-directory
--print-data-base --question` inside the container and parses the outer (last)
complete `# Files` database, rejecting trailing partial output. This evaluates the
Makefile inside the container, so parse-time expressions and exceptional
recursive/`+` recipes can have side effects there; discovery is not side-effect-free.
Make arguments are Make CLI arguments (such as additional goals and variable
assignments), not generic positional recipe parameters:

```shell
~/my-project $ ask run build VARIABLE=value another-goal
```

Target names beginning with `-` are not exposed because the target-first Make
invocation would parse them as options. No `--` is inserted, so arguments after an
ordinary target retain their native meaning. Builtin and implicit/static-pattern
recipe records are not exposed; an explicit target with no recipe of its own can
therefore be hidden when Make associates an implicit recipe with it. The
special-target filter follows GNU Make's Special Targets manual, and actual
multi-suffix rules are excluded. Other dot-uppercase names and escaped `%` targets
remain eligible.

Task discovery runs `task --dir <project_dir> --list-all --silent` and compares
complete output lines, preserving spaces and avoiding substring matches. The silent
list includes tasks without descriptions and prints aliases as separate names;
internal tasks remain hidden. Execution runs
`task --dir <project_dir> <name> -- <args...>`. Arguments after `--` are exposed as
`.CLI_ARGS` and `.CLI_ARGS_LIST`; Task does not automatically append them to shell
commands, so Taskfiles must opt in, for example with `{{.CLI_ARGS}}`. Task names
beginning with `-` or containing `=` are rejected before discovery because Task
would parse them as options or variable assignments and could invoke something else.
Task discovery evaluates Taskfiles and dynamic variables and may fetch remote
includes inside the container, so it is not side-effect-free.

If the name is unambiguous with other shortcuts, you can drop `run`:

```shell
~/my-project $ ask test
```

### Run arbitrary commands

Or run any command directly:

```shell
~/my-project $ ask exec uv run pytest
```

Any options that come after the command are passed on:

```shell
~/my-project $ ask exec echo --debug
--debug
```

Run ask against a project without changing to its directory with the global `--path`/`-p` option:

```shell
~ $ ask -p ~/my-project exec uv run pytest
```

Everything behaves as if ask was started from that directory.

### Start an agent

Start the default agent with the `agent` subcommand.

```shell
~/my-project $ ask agent
```

If you have multiple agents defined, you can start a specific one.

```shell
~/my-project $ ask agent claude
```

Agents can also be started by command-line aliases — `ask agent omp` is the same as `ask agent oh-my-pi`, and
`ask agent vibe` is the same as `ask agent mistral-vibe`. Aliases work on the command line only, not in `ask.toml`.

If the agent name is unambigous with other shortcuts, you can drop `agent`:

```shell
~/my-project $ ask claude
```

Options following the agent name, or unknown options if no name is given, are passed on to the agent.

```shell
~/my-project $ ask agent --resume
```

### Start an IDE

IDEs are listed per flavour layer and started with the `ide` subcommand, which opens them with GUI access by default
(`--no-gui` disables it).

```toml
[layers.python]
ides = [
  "pycharm",
]
```

```shell
~/my-project $ ask ide
```

If you have multiple IDEs defined, you can start a specific one, and pass options on to it.

```shell
~/my-project $ ask ide pycharm .
```

Supported IDEs: `clion`, `code` (alias `vscode`), `datagrip`, `goland`, `idea` (alias `intellij-idea`), `phpstorm`,
`pycharm`, `rider`, `rubymine`, `rustrover`, `webstorm`, `zed`.

The JetBrains IDEs install the official JetBrains binaries (from the AUR on Arch, JetBrains' release tarball on Debian).
VS Code installs Microsoft's official binary (`visual-studio-code-bin` from the AUR, the stable tarball on Debian), and
Zed installs the official release (`zed-bin` from the AUR, the GitHub release tarball on Debian). The license and
settings state lives under each IDE's config directory, which Ask mounts into the container.

GUI access shares the host's Wayland socket with the container. X11 applications are supported
through [xwayland-satellite](https://github.com/Supreeeme/xwayland-satellite), started inside the
container when the first GUI session opens and stopped when the last one closes. It is used when
the `xwayland-satellite` package is installed in the container: JetBrains IDEs pull it in on Arch (and build it from
source on Debian), and other layers can add it to their `packages`.

### Management

To apply configuration changes explicitly, or to manage the container by hand:

```shell
~/my-project $ ask converge              # apply ask.toml to the container
~/my-project $ ask create                # create the container
~/my-project $ ask restart               # restart the container
~/my-project $ ask stop                  # stop the container now instead of waiting for idle shutdown
~/my-project $ ask destroy               # delete the container and its configuration entirely
~/ $ ask rename my-project your-project  # rename the ask and the project directory
```

## More

Look at the [examples](examples/) or read the documentation for the [cli commands](docs/commands.md)
or [configuration](docs/config.md)
