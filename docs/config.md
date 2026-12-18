# Ask Configuration

The configuration for an ask is a combination of two files:

1. The ask manifest
2. A flavour

## Editor schema

`docs/config.schema.json` covers both `ask.toml` and individual flavour files.
It is generated from the configuration models by `just docs`. Ask TOML files can
reference it with Taplo's schema directive:

```toml
#:schema https://raw.githubusercontent.com/raniz85/ask/main/docs/config.schema.json
```

## Ask manifest

The ask manifest lives in the project and details project-specific configuration such as required tooling and scripts.
It is defined in a file called _ask.toml_ and is usually checked in and shared between all developers.

<!-- ask:gen:manifest -->

| Key             | Type                       | Required | Description                                                                                                                                                                                                                                                      |
| --------------- | -------------------------- | -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `packages`      | list                       | no       | Packages to install; `aur:` prefix installs from the AUR, a `-` prefix removes a package set in a lower layer.                                                                                                                                                   |
| `bind_mounts`   | list                       | no       | Host paths to bind-mount into the container; either a path, mounted at the same path, or a bind mount table. `~` expands to the home directory.                                                                                                                  |
| `volumes`       | list                       | no       | Incus storage volumes to attach into the container; each is a `[[volumes]]` table with a `name` and a `target`.                                                                                                                                                  |
| `services`      | table                      | no       | systemd units to manage; keys are unit names (the `.service` suffix is optional), values are `enabled`, `disabled`, or `masked`. Per-user units nest under the reserved `user` table (`[services.user]`). Manifest services take precedence over flavour layers. |
| `tool_managers` | list                       | no       | Tool managers to provision the project's tools with, e.g. `mise`.                                                                                                                                                                                                |
| `tool_runners`  | list                       | no       | Tool runners to resolve `ask run <name>` targets with; known runners are `just`, `make`, and `task`.                                                                                                                                                             |
| `scripts`       | table of string            | no       | Shell scripts exposed as `ask run <name>`; keys are names, values are shell commands.                                                                                                                                                                            |
| `env`           | table of string or boolean | no       | Environment variables to set; `false` unsets the variable instead.                                                                                                                                                                                               |
| `taskfiles`     | list                       | no       | Extra pyinfra taskfiles to run last during converge; paths are relative to this file.                                                                                                                                                                            |
| `files`         | list                       | no       | Files to write in the container; entries override flavour layers for the same path.                                                                                                                                                                              |

Known tool managers: `mise`.

Known tool runners: `just`, `make`, `task`.

<!-- /ask:gen -->

## Flavours

Flavours decide the base of the ask.
It configures the base Linux distribution, the shell, your user and any tooling you want in there.
This is a personal configuration and typically not shared with anyone else.

Flavours are defined under _$XDG_CONFIG_HOME/ask/flavors/<name>.toml_.
The file name (without `.toml`) is the flavour's name.
Exactly one flavour applies to a project:
the one whose `when.path` matches the project directory,
or — if none matches — the one marked `default = true`.

### Top-level keys

<!-- ask:gen:flavor -->

| Key            | Type           | Required | Description                                                                                                                                                                                            |
| -------------- | -------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `distribution` | string         | yes      | The Linux distribution the container is created from.                                                                                                                                                  |
| `default`      | boolean        | no       | Use this flavour when no other flavour's `when.path` matches. Defaults to `false`.                                                                                                                     |
| `when`         | table          | no       | When this flavour applies, by matching the project path.                                                                                                                                               |
| `shell`        | table          | no       | The shell to install; either a name string or a table with `name` and per-shell options (e.g. `zshrc = true`).                                                                                         |
| `shells`       | list           | no       | Additional shells to install without changing the login shell; each entry is a name string or a table with `name` and per-shell options. An entry repeating the login shell must set the same options. |
| `user`         | table          | no       | The container user; mirrors the calling user by default.                                                                                                                                               |
| `layers`       | table of table | no       | Named layers applied bottom-up; the `base` layer always applies and cannot have conditions.                                                                                                            |

Known distributions: `arch`, `debian`.

<!-- /ask:gen -->

### User

The container user mirrors the calling user when unset.

<!-- ask:gen:user -->

| Key            | Type    | Required | Description                                                               |
| -------------- | ------- | -------- | ------------------------------------------------------------------------- |
| `name`         | string  | no       | Container user name; `null` mirrors the calling user. Defaults to `null`. |
| `uid`          | integer | no       | Container user id; `null` mirrors the calling user. Defaults to `null`.   |
| `extra_groups` | list    | no       | Additional groups for the container user.                                 |
| `group`        | table   | no       | The user's primary group; mirrors the user by default.                    |

<!-- /ask:gen -->

### Layers

Layers stack configuration bottom-up: `base` (if present) always applies,
other layers apply when their `when` condition matches the project — a file in `when.files`
exists directly in the project directory, or the project's absolute path matches a `when.path`
glob (`**` crosses directories, `~` expands to the home directory) — ordered by `order` (ties in
unspecified order).
The manifest is applied as the topmost layer.

<!-- ask:gen:layer -->

| Key           | Type                       | Required | Description                                                                                                                                                                                                                                     |
| ------------- | -------------------------- | -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `bind_mounts` | list                       | no       | Host paths to bind-mount into the container; either a path, mounted at the same path, or a bind mount table. `~` expands to the home directory.                                                                                                 |
| `volumes`     | list                       | no       | Incus storage volumes to attach into the container; each is a `[[volumes]]` table with a `name` and a `target`.                                                                                                                                 |
| `packages`    | list                       | no       | Packages to install; `aur:` prefix installs from the AUR, a `-` prefix removes a package set in a lower layer.                                                                                                                                  |
| `services`    | table                      | no       | systemd units to manage; keys are unit names (the `.service` suffix is optional), values are `enabled`, `disabled`, or `masked`. Per-user units nest under the reserved `user` table (`[services.user]`) and run in the user's systemd session. |
| `agents`      | table                      | no       | Agents to enable in the layer; agent names map to `true`/`false` or a settings table.                                                                                                                                                           |
| `ides`        | list                       | no       | IDEs to install and expose in the layer.                                                                                                                                                                                                        |
| `env`         | table of string or boolean | no       | Environment variables to set; `false` unsets the variable instead.                                                                                                                                                                              |
| `taskfiles`   | list                       | no       | Extra pyinfra taskfiles to run last during converge; paths are relative to the file declaring them.                                                                                                                                             |
| `files`       | list                       | no       | Files to write in the container; later layers and the manifest override entries for the same path.                                                                                                                                              |
| `order`       | integer                    | no       | Layers with lower order are applied first; equal orders are applied in unspecified order. Defaults to `0`.                                                                                                                                      |
| `when`        | table                      | no       | Condition for the layer to apply; `null` means always. Defaults to `null`.                                                                                                                                                                      |

Known IDEs: `clion`, `code`, `datagrip`, `goland`, `idea`, `phpstorm`, `pycharm`, `rider`, `rubymine`, `rustrover`, `webstorm`, `zed`. In a flavour, `ides` are configured per layer; the manifest has no `ides` key.

<!-- /ask:gen -->

### Bind mounts

`bind_mounts` lists host paths to mount into the container, in flavour layers and in the manifest.
A plain path such as `"~/.cache/uv"` mounts the host path read-write at the same path in the container, and must exist.
A table controls the mount in detail:

```toml
bind_mounts = [
  "~/.cache/uv",
  { source = "~/.ssh/id_rsa_ask", target = "~/.ssh/id_rsa", readonly = true, required = false },
]
```

In `source`, `~` expands to your home directory on the host; in `target`, it expands to the container user's home directory.
A mount with `required = false` whose source does not exist is skipped instead of failing validation.
Identical entries from several layers are mounted once.

<!-- ask:gen:bind-mounts -->

_Bind mount tables (entries of `bind_mounts` in ask.toml or a flavour layer):_

| Key        | Type    | Required | Description                                                                                                                     |
| ---------- | ------- | -------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `source`   | string  | yes      | Host path to mount; `~` expands to the home directory.                                                                          |
| `target`   | string  | no       | Container path to mount at, `null` for the source path; `~` expands to the container user's home directory. Defaults to `null`. |
| `readonly` | boolean | no       | Mount read-only in the container. Defaults to `false`.                                                                          |
| `required` | boolean | no       | Fail when the source does not exist; when `false` a missing source is skipped. Defaults to `true`.                              |

<!-- /ask:gen -->

### Volumes

`volumes` lists Incus storage volumes to attach into the container, in flavour layers as `[[layers.<layer>.volumes]]` and in the manifest as `[[volumes]]`.
Volumes persist data in the container's own storage, so it survives `ask destroy` and `ask create` without living on the host.
Layers apply bottom-up and identical entries from several layers are attached once.

```toml
[[volumes]]
name = "data"
target = "/var/lib/myapp"

# Shared between all asks using the same name
[[volumes]]
name = "dot-local"
target = "~/.local"
global = true
```

A `global = true` volume is shared between asks: its Incus volume name is the configured `name`.
A local volume (the default) is ask-specific and its Incus volume name is prefixed with the ask's name: `__<ask>__<name>`.
In `target`, `~` expands to the container user's home directory.

When `initial_copy = true`, Incus copies the container's content at the volume's `target` mount path into an empty custom volume when the container starts, once per volume. Ask passes this as `initial.copy=true` on the attached disk device. `false` (the default) leaves the volume empty and keeps older Incus versions without the `initial.copy` feature working.

```toml
[[volumes]]
name = "dotfiles"
target = "~/.config"
initial_copy = true
```

<!-- ask:gen:volumes -->

_Volume tables (`[[volumes]]` in ask.toml or `[[layers.<layer>.volumes]]` in a flavour):_

| Key            | Type    | Required | Description                                                                                                                                                                                           |
| -------------- | ------- | -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`         | string  | yes      | Volume name; a `global` volume uses this name as-is, a local one is prefixed with the ask's name.                                                                                                     |
| `target`       | string  | yes      | Container path to mount the volume at; `~` expands to the container user's home directory.                                                                                                            |
| `global`       | boolean | no       | Share the volume between asks; `false` makes it specific to this ask. Defaults to `false`.                                                                                                            |
| `initial_copy` | boolean | no       | Seed the volume with whatever is inside the container at the mount path when it is first created. Only passed to Incus when `true`, for compatibility with older Incus versions. Defaults to `false`. |

<!-- /ask:gen -->

### Files

Files are written in the container during converge, in flavour layers as `[[layers.<layer>.files]]` and in the manifest as `[[files]]`.
Layers apply bottom-up and the manifest is the topmost layer: a file entry overrides any lower-layer entry with the same `path`.
A file that a previous converge wrote but the configuration no longer lists is deleted on the next converge.

<!-- ask:gen:files -->

_Files to write in the container (`[[files]]` in ask.toml, `[[layers.<layer>.files]]` in a flavour):_

| Key       | Type    | Required | Description                                                                                                                                                        |
| --------- | ------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `path`    | string  | yes      | Container path of the file to write; `~` expands to the home directory.                                                                                            |
| `content` | string  | yes      | Content to write to the file.                                                                                                                                      |
| `mode`    | integer | no       | Octal permission bits for the file, e.g. `0o600`. Defaults to the file's existing mode or the umask. Defaults to `null`.                                           |
| `user`    | string  | no       | User owning the file. Defaults to the container user for files under the user's home, otherwise to the file's existing owner or root. Defaults to `null`.          |
| `group`   | string  | no       | Group owning the file. Defaults to the container user's group for files under the user's home, otherwise to the file's existing group or root. Defaults to `null`. |

<!-- /ask:gen -->

### Services

`[services]` maps system unit names to states. The reserved `user` sub-table (`[services.user]`) maps per-user unit names to states; user units are managed with `systemctl --user` in the container user's systemd session.

<!-- ask:gen:services -->

_Unit state tables (`[services]` for system units, `[services.user]` for per-user units):_

| Key      | Type            | Required | Description                                                                                                    |
| -------- | --------------- | -------- | -------------------------------------------------------------------------------------------------------------- |
| `system` | table of string | no       | System units managed with `systemctl`; in TOML these are the keys of the `[services]` table itself.            |
| `user`   | table of string | no       | Per-user units managed with `systemctl --user` in the user's session; in TOML the `[services.user]` sub-table. |

Known unit states: `disabled`, `enabled`, `masked`.

<!-- /ask:gen -->

### Agents

<!-- ask:gen:agents -->

_Per-agent settings (`[layers.<layer>.agents.<name>]`, or `true`/`false` shorthand):_

| Key          | Type                       | Required | Description                                                                                                                                                                          |
| ------------ | -------------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `enabled`    | boolean                    | no       | Whether the agent is installed; `false` removes an agent enabled in a lower layer. Defaults to `true`.                                                                               |
| `type`       | string                     | no       | Base agent type for a custom agent; required when the entry name is not a supported agent. Defaults to `null`.                                                                       |
| `options`    | table of boolean           | no       | Per-agent options; authentication state is mounted writable for re-authentication, and `auth = false` skips mounting it.                                                             |
| `extensions` | list                       | no       | Extensions for the agent to install; only `pi` and `oh-my-pi` support extensions. Extensions removed from the configuration are uninstalled on converge.                             |
| `env`        | table of string or boolean | no       | Environment variables for this agent; `false` unsets the variable.                                                                                                                   |
| `command`    | list                       | no       | Command template for this agent; `${agent_binary}` is replaced with the agent's binary and command-line arguments are appended. Defaults to [`${agent_binary}`]. Defaults to `null`. |

_Layer-level agent table (`[layers.<layer>.agents]`):_

| Key       | Type                       | Required | Description                                                                                                                                                                                              |
| --------- | -------------------------- | -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `default` | string                     | no       | Agent launched by bare `ask agent`; defaults to the first enabled agent. Defaults to `null`.                                                                                                             |
| `env`     | table of string or boolean | no       | Environment variables shared by all agents in the layer.                                                                                                                                                 |
| `command` | list                       | no       | Command template shared by all agents in the layer; `${agent_binary}` is replaced with each agent's binary and command-line arguments are appended. Defaults to [`${agent_binary}`]. Defaults to `null`. |
| `entries` | table of table             | no       | Agent name to settings; each value may also be a bare `true`/`false` for defaults.                                                                                                                       |

_Agent options:_

- `claude`: `auth`, `claude_md`, `config`, `skills`
- `codex`: `agents_md`, `auth`, `config`, `skills`
- `mistral-vibe`: `agents_md`, `auth`, `config`, `skills`
- `oh-my-pi`: `agents_md`, `auth`, `config`, `skills`
- `opencode`: `agents_md`, `auth`, `config`, `skills`
- `pi`: `auth`, `config`, `skills`, `system_md`

Custom agents use `type = "<supported-agent>"` with a custom table key. They also accept `agents_md` as an alias for the base agent's instructions option.

<!-- /ask:gen -->
