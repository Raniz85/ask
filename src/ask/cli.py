import logging
import os
import pwd
import shlex
import subprocess
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Annotated, Self, cast

from cyclopts import Parameter
from rich.console import Console
from rich.table import Table

from ask import (
    agent as agents,
)
from ask import (
    config,
    convergence,
    incus,
    manifest,
    problems,
    provision,
    shell,
    slug,
    user_session,
    validation,
)
from ask import gui as gui_support
from ask import (
    ide as ides,
)
from ask import (
    setup as setup_ops,
)
from ask.errors import AskError
from ask.module import Module
from ask.schema import SCHEMA_HEADER
from ask.tool_manager import Mise
from ask.tool_runner import CaptureCommand
from ask.user import ResolvedUser, home_env

logger = logging.getLogger(__name__)

# How often a running Ask command refreshes the recorded invocation, so the
# in-instance idle watch keeps the instance up while Ask is using it. Must
# stay well below the idle threshold in ask.idle.
_INVOCATION_REFRESH_INTERVAL = 60

# How long a container may go without converging before Ask asks to converge
# it again even when its configuration has not changed.
_CONVERGENCE_MAX_AGE = timedelta(weeks=1)

# The Incus storage pool user volumes live in.
_STORAGE_POOL = "default"

# Command-specific arguments for CLI
CreateMissing = Annotated[
    bool,
    Parameter(
        name="--create",
        negative="",
        help="Create the project's container if it does not exist, without asking.",
    ),
]
ConvergeChanged = Annotated[
    bool | None,
    Parameter(
        name="--converge",
        help="Converge the project's container if its configuration has "
        "changed since it was last converged, without asking. "
        "--no-converge never converges it.",
    ),
]

Gui = Annotated[
    bool,
    Parameter(
        help="Start a GUI session sharing the host's Wayland socket with the container."
    ),
]
AgentName = Annotated[
    str | None,
    Parameter(help="Agent name; defaults to the flavour's default agent."),
]
CommandArgs = Annotated[
    str,
    Parameter(
        name="ARGS",
        help="Arguments passed to the command.",
    ),
]

FAKE_SSH_ENV = {
    "SSH_CLIENT": "127.0.0.1 1 22",
    "SSH_CONNECTION": "127.0.0.1 1 127.0.0.1 22",
    "SSH_TTY": "/dev/pts/0",
}

CHANGED_PROMPT = (
    "Configuration has changed since the container was last converged. "
    "Converge now? [Y/n] "
)
CHANGED_WARNING = (
    "ask: warning: configuration has changed since the container was last "
    "converged; run `ask converge` to apply it"
)

STALE_PROMPT = (
    "The container has not been converged in over a week. Converge now? [Y/n] "
)
STALE_WARNING = (
    "ask: warning: the container has not been converged in over a week; "
    "run `ask converge` to update it"
)


def _resolve_project(project_dir: Path) -> manifest.ResolvedManifest:
    flavors_dir = config.default_dir()
    cfg = validation.load_config(flavors_dir)
    m = validation.load_manifest(project_dir / "ask.toml")
    return validation.resolve_project(flavors_dir, cfg, m, project_dir)


INIT_TEMPLATE = (
    SCHEMA_HEADER
    + "\n\n"
    + """\
# Ask project manifest: configures the development container for this project.
# Shared container configuration (flavours) lives in ~/.config/ask/flavors/.

# Packages to install in the container.
# Prefix with "aur:" for AUR packages, or with "-" to remove a package that a
# flavour layer added.
# packages = [
#   "uv",
#   "python",
# ]

# Host paths to mount into the container at the same path.
# "~" expands to your home directory.
# A table sets the container path ("~" there is the container user's home),
# read-only mounting, and whether a missing source is skipped:
# bind_mounts = [
#   "~/.cache/uv",
#   { source = "~/.ssh/id_rsa_ask", target = "~/.ssh/id_rsa", readonly = true, required = false },
# ]

# Systemd units to enable, disable or mask in the container.
# [services]
# "sshd.service" = "enabled"
# "man-db.timer" = "disabled"
# Per-user units, managed with `systemctl --user` in the user's session:
# [services.user]
# "podman.socket" = "enabled"

# Tool managers to enable for this project. Known tool managers: mise.
# tool_managers = [
#   "mise",
# ]

# Tool runners whose recipes are exposed as scripts. Explicit scripts take
# precedence, followed by runners in this order. Known tool runners: just, make, task.
# Discovery and recipes both run in the container. Make and Task discovery evaluate
# project files there and are not side-effect-free. Make arguments are Make CLI
# arguments. Task arguments are exposed as .CLI_ARGS and .CLI_ARGS_LIST, so Taskfiles
# must opt in. Task names beginning with "-" or containing "=" are not exposed.
# tool_runners = [
#   "just",
#   "make",
#   "task",
# ]

# Environment variables for every shell and command in the container.
# Set a variable to false to remove one that a flavour layer set.
# [env]
# EDITOR = "nvim"

# Named shell commands to run inside the container with `ask run <name>`.
# [scripts]
# test = "uv run pytest"

# Custom pyinfra taskfiles to run last during `ask converge`, after Ask's own
# provisioning. Paths are relative to this file; absolute paths work too.
# taskfiles = [
#   "my-custom-pyinfra-task.py",
# ]

# Files to write in the container; entries override flavour-layer entries
# for the same path.
# [[files]]
# path = "/etc/motd"
# content = "Managed by ask\\n"
# mode = 0o644
# user = "raniz"
# group = "raniz"
"""
)


def _active_tool_managers(
    resolved: manifest.ResolvedManifest,
) -> list[tuple[Mise, list[Path]]]:
    return [
        (manager, config_files)
        for manager in resolved.tool_managers
        if (config_files := manager.config_files(resolved.project_dir))
    ]


@dataclass(frozen=True)
class _Packages:
    official: list[str]
    aur: list[str]
    npm: list[str]
    pipx: list[str]

    @property
    def tracked(self) -> list[str]:
        return (
            self.official
            + self.aur
            + provision.with_npm_prefix(self.npm)
            + provision.with_pipx_prefix(self.pipx)
        )


def _all_packages(
    resolved: manifest.ResolvedManifest,
    distribution: str,
    tool_managers: list[tuple[Mise, list[Path]]],
) -> _Packages:
    user_shell = shell.resolve(config.resolve_user(resolved.flavor).shell)
    # an entry repeating the login shell (allowed when its options match) adds
    # nothing beyond the login shell itself
    extra_shells = [
        shell.resolve(entry.name)
        for entry in resolved.flavor.shells
        if entry.name != user_shell.name
    ]
    package_modules: list[Module] = [
        cast(Module, user_shell),
        *[cast(Module, extra_shell) for extra_shell in extra_shells],
        *[agent for agent in resolved.agents if isinstance(agent, Module)],
        *[ide for ide in resolved.ides if isinstance(ide, Module)],
    ]
    packages = list(resolved.packages)
    for mod in package_modules:
        packages += mod.packages_for(distribution)
    for manager, _ in tool_managers:
        packages += manager.packages_for(distribution)
    official, aur = provision.split_aur_packages(packages)
    official, npm = provision.split_npm_packages(official)
    official, pipx = provision.split_pipx_packages(official)
    return _Packages(official=official, aur=aur, npm=npm, pipx=pipx)


def _all_mounts(resolved: manifest.ResolvedManifest) -> list[incus.Mount]:
    user = config.resolve_user(resolved.flavor)
    user_shell = shell.resolve(user.shell)
    project = resolved.project_dir
    mounts = [incus.Mount(host_path=project, container_path=project)]
    mounts += resolved.bind_mounts_for(user)
    mounts += user_shell.mounts_for(user, resolved.flavor.shell.options)
    for entry in resolved.flavor.shells:
        if entry.name == user.shell:
            continue
        mounts += shell.resolve(entry.name).mounts_for(user, entry.options)
    mounts += resolved.agent_mounts(user)
    mounts += resolved.ide_mounts(user)
    return mounts


def _items(items: list[str]) -> str:
    return ", ".join(items) if items else "(none)"


def _bool(value: bool) -> str:
    return "true" if value else "false"


def _print_mounts(console: Console, mounts: list[incus.Mount], indent: str) -> None:
    if not mounts:
        console.print(f"{indent}(none)")
        return
    for mount in mounts:
        readonly = " (readonly)" if mount.readonly else ""
        console.print(f"{indent}{mount.host_path} -> {mount.container_path}{readonly}")


def _print_pairs(console: Console, mapping: dict[str, str], indent: str) -> None:
    if not mapping:
        console.print(f"{indent}(none)")
        return
    for name, value in mapping.items():
        console.print(f"{indent}{name}: {value}")


def _print_env(console: Console, env: dict[str, str], indent: str) -> None:
    if not env:
        console.print(f"{indent}(none)")
        return
    for name, value in env.items():
        console.print(f"{indent}{name}={value}")


def _print_resolved(resolved: manifest.ResolvedManifest) -> None:
    flavor = resolved.flavor
    user = config.resolve_user(flavor)
    tool_managers = _active_tool_managers(resolved)
    packages = _all_packages(resolved, flavor.distribution, tool_managers)
    console = Console()

    console.print(f"project: {resolved.project_dir}")
    console.print(f"distribution: {flavor.distribution}")
    console.print("layers:")
    matches = resolved.layer_matches
    if not matches:
        console.print("  (none)")
    for name, matched in matches.items():
        if matched is None:
            reason = "always"
        else:
            reasons = (
                [f"matched: {_items(matched.files)}"] if matched.files else []
            ) + ([f"matched path: {_items(matched.paths)}"] if matched.paths else [])
            reason = ", ".join(reasons)
        console.print(f"  {name} ({reason})")
    shell_options = ", ".join(
        f"{key}: {_bool(value)}" for key, value in flavor.shell.options.items()
    )
    console.print(f"shell: {flavor.shell.name} (options: {shell_options or '(none)'})")
    for extra_shell in flavor.shells:
        extra_options = ", ".join(
            f"{key}: {_bool(value)}" for key, value in extra_shell.options.items()
        )
        console.print(
            f"extra shell: {extra_shell.name} (options: {extra_options or '(none)'})"
        )
    console.print(
        f"user: {user.name} (uid: {user.uid}, gid: {user.gid}, "
        f"group: {user.group_name}, shell: {user.shell}, "
        f"extra groups: {_items(user.extra_groups)})"
    )

    console.print("\npackages:")
    console.print(f"  official: {_items(packages.official)}")
    console.print(f"  aur: {_items(packages.aur)}")
    console.print(f"  npm: {_items(packages.npm)}")
    console.print(f"  pipx: {_items(packages.pipx)}")

    console.print("\nbind mounts:")
    _print_mounts(console, _all_mounts(resolved), "  ")

    console.print("\nvolumes:")
    if not resolved.volumes:
        console.print("  (none)")
    for volume in resolved.volumes_for(user, slug.slugify(resolved.project_dir.name)):
        console.print(f"  {volume.volume} -> {volume.target}")

    console.print("\nservices:")
    _print_pairs(console, resolved.services.system, "  ")
    if resolved.services.user:
        console.print("  user:")
        _print_pairs(console, resolved.services.user, "    ")

    console.print("\nenvironment:")
    _print_env(console, resolved.instance_env, "  ")

    console.print("\nscripts:")
    _print_pairs(console, resolved.scripts, "  ")
    console.print("\ntaskfiles:")
    console.print(f"  {_items([str(taskfile) for taskfile in resolved.taskfiles])}")
    console.print("\nfiles:")
    console.print(f"  {_items([str(file.path) for file in resolved.files])}")

    console.print("\nagents:")
    entries = resolved.merged_agents()
    if not entries:
        console.print("  (none)")
    for entry in entries:
        resolved_agent = resolved.resolve_agent(entry.name)
        assert resolved_agent is not None
        console.print(f"  {entry.name}")
        effective_options = {
            key: entry.options.get(key, True)
            for key in sorted(resolved_agent.option_keys())
        }
        console.print("    options:")
        for key, value in effective_options.items():
            console.print(f"      {key}: {_bool(value)}")
        if (entry.type or entry.name) in agents.EXTENSIONS_AGENTS:
            console.print("    extensions:")
            if entry.extensions:
                for extension in entry.extensions:
                    console.print(f"      {extension}")
            else:
                console.print("      (none)")
        console.print(
            f"    packages: {_items(resolved_agent.packages_for(flavor.distribution))}"
        )
        console.print("    environment:")
        _print_env(console, resolved.agent_env(entry.name), "      ")
        console.print("    mounts:")
        candidate_mounts = resolved_agent.candidate_mounts(user, entry.options)
        if not candidate_mounts:
            console.print("      (none)")
        for mount in candidate_mounts:
            readonly = " (readonly)" if mount.readonly else ""
            missing = "" if mount.host_path.exists() else " (missing on host)"
            console.print(
                f"      {mount.host_path} -> {mount.container_path}{readonly}{missing}"
            )

    console.print("\nides:")
    if not resolved.ide_names:
        console.print("  (none)")
    for resolved_ide in resolved.ides:
        console.print(f"  {resolved_ide.name}")
        console.print(
            f"    packages: {_items(resolved_ide.packages_for(flavor.distribution))}"
        )
        console.print("    mounts:")
        candidate_mounts = resolved_ide.mounts_for(user)
        if not candidate_mounts:
            console.print("      (none)")
        for mount in candidate_mounts:
            console.print(f"      {mount.host_path} -> {mount.container_path}")

    console.print("\ntool managers:")
    if not resolved.tool_managers:
        console.print("  (none)")
    for manager in resolved.tool_managers:
        console.print(f"  {manager.name}")
        config_files = [str(f) for f in manager.config_files(resolved.project_dir)]
        console.print(f"    config files: {_items(config_files)}")


def dump() -> None:
    """Print the project's resolved configuration."""

    project_dir = validation.find_project_dir(Path.cwd())
    resolved = _resolve_project(project_dir)
    _print_resolved(resolved)


def ls() -> None:
    """List all known asks (Incus containers created by ask)."""

    asks = incus.list_asks()
    if not asks:
        print("No asks found.")
        return
    console = Console()
    table = Table(show_header=True, header_style="bold")
    table.add_column("NAME")
    table.add_column("STATUS")
    table.add_column("PATH")
    table.add_column("FLAVOUR")
    table.add_column("LAYERS")
    table.add_column("CREATED")
    table.add_column("LAST CONVERGE")
    table.add_column("LAST RUN")
    for name, snapshot in asks:
        path = snapshot.project_path()
        converged_at = snapshot.converged_at()
        invoked_at = snapshot.last_invocation()
        table.add_row(
            name,
            snapshot.status,
            str(path) if path else "-",
            snapshot.flavour() or "-",
            ",".join(snapshot.layers()) or "-",
            _format_timestamp(snapshot.created_at),
            _format_datetime(converged_at) if converged_at else "never",
            _format_datetime(invoked_at) if invoked_at else "never",
        )
    console.print(table)


def _format_timestamp(value: str) -> str:
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value or "-"


def _format_datetime(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M")


def init() -> None:
    """Create an ask.toml template in the current directory."""

    path = Path.cwd() / "ask.toml"
    if path.exists():
        raise AskError(f"{path} already exists; not overwriting it.")
    path.write_text(INIT_TEMPLATE)


def setup() -> None:
    """Set up Incus and create a default flavour."""

    user = pwd.getpwuid(os.getuid())
    setup_ops.run_setup(setup_ops.config_dir(), user.pw_name, user.pw_uid, _confirm)


def create() -> None:
    """Create the project's container and converge it."""

    project_dir = validation.find_project_dir(Path.cwd())
    resolved = _resolve_project(project_dir)
    container_name = slug.slugify(project_dir.name)
    if incus.Container(container_name).snapshot() is not None:
        raise incus.ContainerExistsError(
            f"Container {container_name!r} already exists. "
            "Run `ask converge` to update it."
        )
    incus.Container.create(container_name, resolved.flavor.distribution)
    converge()


def converge(
    *,
    create_missing: CreateMissing = False,
) -> None:
    """Apply ask.toml and the flavour's configuration to the container."""

    project_dir = validation.find_project_dir(Path.cwd())
    resolved = _resolve_project(project_dir)
    distribution = resolved.flavor.distribution
    slug.slugify(project_dir.name)
    container, _ = _running_container(project_dir, create_missing)
    with _keep_invocation_fresh(container):
        logger.debug("converging container %r", container.name)
        _converge_container(container, project_dir, resolved, distribution)


def _converge_container(
    container: incus.Container,
    project_dir: Path,
    resolved: manifest.ResolvedManifest,
    distribution: str,
) -> None:
    user = config.resolve_user(resolved.flavor)

    tool_managers = _active_tool_managers(resolved)

    packages = _all_packages(resolved, distribution, tool_managers)
    mounts = _all_mounts(resolved)

    provisioner = provision.Provisioner(container)
    aur_builder = provision.AurBuilder(container)

    provisioner.provision_user(user)
    provisioner.provision_user_session(user)
    container.converge(mounts)
    volumes = resolved.volumes_for(user, slug.slugify(project_dir.name))
    container.converge_volumes(
        _STORAGE_POOL,
        [(v.volume, v.target, v.initial_copy) for v in volumes],
    )
    provisioner.fix_bind_mount_ownership(
        [mount.container_path for mount in mounts]
        + [volume.target for volume in volumes],
        user,
    )

    # vendor apt repositories must be registered before the packages they
    # provide are installed
    for agent in resolved.agents:
        for repository in agent.apt_repositories_for(distribution):
            provisioner.provision_apt_repository(repository)

    if distribution == "arch":
        provisioner.share_pacman_cache()
        # upgraded signing keys must be in place before the full system
        # upgrade, or pacman rejects package signatures with the old keys
        provisioner.refresh_signing_keys(distribution)
    elif distribution == "debian":
        provisioner.share_apt_cache()
    provisioner.provision_packages(distribution, packages.official)
    aur_builder.install_packages(distribution, packages.aur)
    if packages.npm:
        provisioner.provision_npm_packages(packages.npm)
    if packages.pipx:
        provisioner.provision_pipx_packages(packages.pipx)

    # Debian has no pi, omp, JetBrains IDE, or mise packages; install their
    # standalone binaries or tarballs. xwayland-satellite is built from source
    # when an IDE needs the X11 bridge.
    if "pi" in resolved.agent_base_names and distribution == "debian":
        provisioner.provision_pi()
    if "oh-my-pi" in resolved.agent_base_names and distribution == "debian":
        provisioner.provision_oh_my_pi()
    if distribution == "debian":
        if any(isinstance(ide, ides.JetbrainsIde) for ide in resolved.ides):
            provisioner.provision_xwayland_satellite()
        for resolved_ide in resolved.ides:
            provisioner.provision_ide(resolved_ide)
    if tool_managers and distribution == "debian":
        provisioner.provision_mise()

    # Provision agent extensions once their binaries are installed
    for agent_name, extensions in resolved.agent_extensions.items():
        resolved_agent = resolved.resolve_agent(agent_name)
        assert resolved_agent is not None
        binary = resolved_agent.binary
        provisioner.provision_pi_extensions(user, extensions, binary=binary)

    # Provision systemd services
    services = resolved.services
    if services.system or services.user:
        provisioner.provision_services(services, user)

    # Remove extensions previous converges installed that the configuration
    # no longer lists, then record the desired ones
    tracked_extensions = [
        f"{resolved.agent_extension_tracking_key(name)}:{extension}"
        for name, extensions in resolved.agent_extensions.items()
        for extension in extensions
    ]
    stale_extensions = incus.stale_packages(
        container.get_managed_extensions(), tracked_extensions
    )
    for tracked_extension in stale_extensions:
        tracked_agent, _, extension = tracked_extension.partition(":")
        agent_name, separator, base_name = tracked_agent.rpartition("@")
        if separator:
            # Custom tracking keys retain their base type after the agent is removed.
            resolved_agent = agents.resolve_custom(agent_name, base_name)
        else:
            resolved_agent = resolved.resolve_agent(tracked_agent)
        assert resolved_agent is not None
        binary = resolved_agent.binary
        provisioner.remove_pi_extensions(user, [extension], binary=binary)
    container.set_managed_extensions(tracked_extensions)

    provisioner.provision_instance_env(resolved.instance_env)
    provisioner.provision_idle_shutdown(distribution, user)

    tracked_packages = packages.tracked
    stale = incus.stale_packages(container.get_managed_packages(), tracked_packages)
    if stale:
        stale_distro, stale_npm = provision.split_npm_packages(stale)
        stale_distro, stale_pipx = provision.split_pipx_packages(stale_distro)
        provisioner.remove_npm_packages(stale_npm)
        provisioner.remove_pipx_packages(stale_pipx)
        if stale_distro:
            provisioner.remove_packages(distribution, stale_distro)
    container.set_managed_packages(tracked_packages)

    # clean only after installs and removals: a package dropped in this
    # converge should free its cache entry in the same run
    if distribution == "arch":
        provisioner.clean_pacman_cache()
    elif distribution == "debian":
        provisioner.clean_apt_cache()

    mise_provisioner = provision.MiseProvisioner(container)
    path_entries: list[Path] = []
    for manager, config_files in tool_managers:
        mise_provisioner.trust(project_dir, user, config_files)
        mise_provisioner.install(project_dir, user)
        path_entries += manager.path_entries(user)
    container.set_path_prefix(path_entries)

    provisioner.provision_files(resolved.files, user)

    # remove files a previous converge wrote that the configuration no
    # longer lists, then record the desired ones
    tracked_files = [str(file.path) for file in resolved.files]
    stale_files = incus.stale_packages(container.get_managed_files(), tracked_files)
    if stale_files:
        provisioner.remove_files([Path(path) for path in stale_files])
    container.set_managed_files(tracked_files)

    # custom taskfiles are the escape hatch and run last, after all of Ask's
    # own provisioning, but before the converged state is recorded
    provisioner.provision_taskfiles(resolved.taskfiles)

    configuration = convergence.effective_configuration(resolved)
    fingerprint = convergence.fingerprint(configuration)
    container.set_project_path(project_dir)
    container.set_flavour(resolved.flavor_name, resolved.layer_names)
    container.set_converged_state(
        incus.ConvergedState(
            fingerprint=fingerprint,
            configuration=configuration,
            at=datetime.now(UTC),
        )
    )
    logger.debug(
        "container %r converged (config hash %s)",
        container.name,
        fingerprint.config_hash,
    )


def enter(
    gui: Gui = False,
    *,
    root: Annotated[
        bool,
        Parameter(help="Start a root shell instead of the container user's."),
    ] = False,
    create_missing: CreateMissing = False,
    converge_changed: ConvergeChanged = None,
) -> None:
    """Start a shell in the project's container."""

    cwd = Path.cwd()
    project_dir = validation.find_project_dir(cwd)
    resolved = _resolve_project(project_dir)
    user = config.resolve_user(resolved.flavor)
    container = _converged_container(
        project_dir, resolved, create_missing, converge_changed
    )
    uid, gid = (0, 0) if root else (user.uid, user.gid)
    _record_invocation(container)
    user_env = {"HOME": "/root"} if root else _start_user_session(container, user)
    with gui_support.session(container, user, enabled=gui) as gui_env:
        returncode = container.exec_command(
            uid,
            gid,
            cwd,
            [user.shell],
            env=resolved.instance_env | user_env | FAKE_SSH_ENV | gui_env,
        )
    _record_invocation(container)
    sys.exit(returncode)


def agent(
    name: AgentName = None,
    *args: CommandArgs,
    gui: Gui = False,
    create_missing: CreateMissing = False,
    converge_changed: ConvergeChanged = None,
) -> None:
    """Start an AI agent in the project's container."""

    cwd = Path.cwd()
    project_dir = validation.find_project_dir(cwd)
    resolved = _resolve_project(project_dir)
    if name is not None and name.startswith("-"):
        args = (name, *args)
        name = None
    if name is None:
        name = resolved.default_agent
        if name is None:
            raise agents.AgentError(
                "No agents configured in the flavour layers that apply to this project."
            )
    resolved_agent = resolved.resolve_agent(name)
    if resolved_agent is None:
        custom_names = [
            agent_name
            for agent_name in resolved.agent_names
            if agent_name not in agents.known_names()
        ]
        known = [*agents.known_with_aliases(), *custom_names]
        raise agents.AgentError(f"Unknown agent {name!r} {problems.known(known)}.")
    _exec_in_container(
        project_dir,
        resolved,
        resolved.agent_command(resolved_agent.name, args),
        cwd,
        resolved.agent_env(resolved_agent.name),
        gui,
        create_missing,
        converge_changed,
        required_binary=resolved_agent.binary,
        required_agent=resolved_agent.name,
    )


def ide(
    name: Annotated[
        str | None,
        Parameter(help="IDE name; defaults to the project's first configured IDE."),
    ] = None,
    *args: Annotated[
        str,
        Parameter(name="ARGS", help="Arguments passed to the IDE's binary."),
    ],
    gui: Gui = True,
    create_missing: CreateMissing = False,
    converge_changed: ConvergeChanged = None,
) -> None:
    """Start an IDE in the project's container."""

    cwd = Path.cwd()
    project_dir = validation.find_project_dir(cwd)
    resolved = _resolve_project(project_dir)
    if name is not None and name.startswith("-"):
        args = (name, *args)
        name = None
    if name is None:
        name = resolved.ide_names[0] if resolved.ide_names else None
        if name is None:
            raise ides.IdeError(
                "No ides configured in the flavour layers that apply to this project."
            )
    resolved_ide = ides.resolve_name(name)
    if resolved_ide is None:
        raise ides.IdeError(
            f"Unknown ide {name!r} {problems.known(ides.known_with_aliases())}."
        )
    # open the project by default; the container bind-mounts it at the same
    # path, so the host's project path is valid inside it too
    if not args:
        args = (str(project_dir),)
    _exec_in_container(
        project_dir,
        resolved,
        [resolved_ide.binary, *args],
        cwd,
        resolved.instance_env,
        gui,
        create_missing,
        converge_changed,
    )


@dataclass
class _ContainerInvocation:
    project_dir: Path
    resolved: manifest.ResolvedManifest
    cwd: Path
    variables: dict[str, str]
    gui: bool = False
    create_missing: bool = False
    converge_changed: bool | None = None
    _container: incus.Container | None = field(default=None, init=False, repr=False)
    _user: ResolvedUser | None = field(default=None, init=False, repr=False)
    _gui_scope: AbstractContextManager[dict[str, str]] | None = field(
        default=None, init=False, repr=False
    )
    _env: dict[str, str] | None = field(default=None, init=False, repr=False)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        scope = self._gui_scope
        self._gui_scope = None
        if scope is not None:
            scope.__exit__(exc_type, exc, traceback)

    def close(self) -> None:
        self.__exit__(None, None, None)

    def _prepare(self) -> tuple[incus.Container, ResolvedUser, dict[str, str]]:
        if self._container is None:
            user = config.resolve_user(self.resolved.flavor)
            container = _converged_container(
                self.project_dir,
                self.resolved,
                self.create_missing,
                self.converge_changed,
            )
            self._container = container
            self._user = user
            _record_invocation(container)
            user_env = _start_user_session(container, user)
            scope = gui_support.session(container, user, enabled=self.gui)
            gui_env = scope.__enter__()
            self._gui_scope = scope
            self._env = self.variables | user_env | gui_env
        assert self._user is not None
        assert self._env is not None
        return self._container, self._user, self._env

    def capture(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        container, user, env = self._prepare()
        return container.capture_command(user.uid, user.gid, self.cwd, command, env=env)

    def execute(self, command: list[str]) -> int:
        container, user, env = self._prepare()
        returncode = container.exec_command(
            user.uid, user.gid, self.cwd, command, env=env
        )
        _record_invocation(container)
        return returncode


@dataclass(frozen=True)
class _PreparedRun:
    invocation: _ContainerInvocation
    project_dir: Path
    cwd: Path
    name: str
    args: tuple[str, ...]
    command: list[str]


@dataclass(frozen=True)
class _Shortcut:
    target: str
    prepared_run: _PreparedRun | None = None

    def close(self) -> None:
        if self.prepared_run is not None:
            self.prepared_run.invocation.close()


_prepared_run: ContextVar[_PreparedRun | None] = ContextVar(
    "ask_prepared_run", default=None
)


@contextmanager
def _activate_shortcut(shortcut: _Shortcut) -> Iterator[None]:
    token = _prepared_run.set(shortcut.prepared_run)
    try:
        yield
    finally:
        _prepared_run.reset(token)
        shortcut.close()


def _take_prepared_run(
    project_dir: Path, cwd: Path, name: str, args: tuple[str, ...]
) -> _PreparedRun | None:
    prepared = _prepared_run.get()
    if prepared is None or (
        prepared.project_dir,
        prepared.cwd,
        prepared.name,
        prepared.args,
    ) != (project_dir, cwd, name, args):
        return None
    _prepared_run.set(None)
    return prepared


def _resolve_run_target(
    resolved: manifest.ResolvedManifest,
    name: str,
    args: tuple[str, ...],
    project_dir: Path,
    capture: CaptureCommand,
) -> list[str] | None:
    if name in resolved.scripts:
        return shlex.split(resolved.scripts[name]) + list(args)
    for runner in resolved.tool_runners:
        command = runner.resolve(name, args, project_dir, capture)
        if command is not None:
            return command
    return None


def resolve_shortcut(name: str, args: Sequence[str] = ()) -> _Shortcut | None:
    cwd = Path.cwd()
    project_dir = validation.find_project_dir(cwd)
    resolved = _resolve_project(project_dir)
    agent_match = resolved.resolve_agent(name) is not None
    ide_match = ides.resolve_name(name) is not None
    invocation = _ContainerInvocation(project_dir, resolved, cwd, resolved.instance_env)
    try:
        command = _resolve_run_target(
            resolved, name, tuple(args), project_dir, invocation.capture
        )
    except BaseException:
        invocation.close()
        raise
    matches = [
        command
        for command, matched in (
            ("agent", agent_match),
            ("ide", ide_match),
            ("run", command is not None),
        )
        if matched
    ]
    if len(matches) == 1:
        target = matches[0]
        if target == "run" and command is not None and name not in resolved.scripts:
            return _Shortcut(
                target,
                _PreparedRun(invocation, project_dir, cwd, name, tuple(args), command),
            )
        invocation.close()
        return _Shortcut(target)
    invocation.close()
    if not matches:
        return None
    raise AskError(
        f"Ambigous command {name!r}; use "
        + " or ".join(f"`ask {command} {name}`" for command in matches)
        + "."
    )


def run(
    name: Annotated[str, Parameter(help="Script or tool runner recipe name.")],
    *args: Annotated[
        str,
        Parameter(
            name="ARGS", help="Arguments appended to the script or recipe command."
        ),
    ],
    gui: Gui = False,
    create_missing: CreateMissing = False,
    converge_changed: ConvergeChanged = None,
) -> None:
    """Run a script or tool runner recipe defined by the project."""

    cwd = Path.cwd()
    project_dir = validation.find_project_dir(cwd)
    prepared = _take_prepared_run(project_dir, cwd, name, args)
    if prepared is not None:
        sys.exit(prepared.invocation.execute(prepared.command))

    resolved = _resolve_project(project_dir)
    invocation = _ContainerInvocation(
        project_dir,
        resolved,
        cwd,
        resolved.instance_env,
        gui,
        create_missing,
        converge_changed,
    )
    with invocation:
        command = _resolve_run_target(
            resolved, name, args, project_dir, invocation.capture
        )
        if command is None:
            raise AskError(f"Script '{name}' is not defined in ask.toml.")
        returncode = invocation.execute(command)
    sys.exit(returncode)


def exec(
    *command: Annotated[
        str,
        Parameter(name="COMMAND", help="Command and arguments to run."),
    ],
    gui: Gui = False,
    create_missing: CreateMissing = False,
    converge_changed: ConvergeChanged = None,
) -> None:
    """Run a command in the project's container."""

    cwd = Path.cwd()
    project_dir = validation.find_project_dir(cwd)
    resolved = _resolve_project(project_dir)
    _exec_in_container(
        project_dir,
        resolved,
        list(command),
        cwd,
        resolved.instance_env,
        gui,
        create_missing,
        converge_changed,
    )


def destroy() -> None:
    """Delete the project's container and its configuration."""

    project_dir = validation.find_project_dir(Path.cwd())
    container_name = slug.slugify(project_dir.name)
    container = incus.Container(container_name)
    snapshot = container.snapshot()
    if snapshot is None:
        raise incus.ContainerNotFoundError(f"No container named {container_name!r}.")
    if snapshot.is_running():
        container.stop()
    container.delete()


def stop() -> None:
    """Stop the project's container now instead of waiting for idle shutdown."""

    project_dir = validation.find_project_dir(Path.cwd())
    container_name = slug.slugify(project_dir.name)
    container = incus.Container(container_name)
    snapshot = container.snapshot()
    if snapshot is None:
        raise incus.ContainerNotFoundError(
            f"No container named {container_name!r}. Run `ask create` first."
        )
    if snapshot.is_running():
        container.stop()


def restart() -> None:
    """Restart the project's container."""

    project_dir = validation.find_project_dir(Path.cwd())
    container_name = slug.slugify(project_dir.name)
    container = incus.Container(container_name)
    snapshot = container.snapshot()
    if snapshot is None:
        raise incus.ContainerNotFoundError(
            f"No container named {container_name!r}. Run `ask create` first."
        )
    if snapshot.is_running():
        container.restart()
    else:
        container.start()


def rename(
    old: Annotated[str, Parameter(help="Current project directory name.")],
    new: Annotated[str, Parameter(help="New project directory name.")],
) -> None:
    """Rename the project's directory and its container."""

    cwd = Path.cwd()
    old_dir = cwd / old
    new_dir = cwd / new
    old_exists = old_dir.exists()
    new_exists = new_dir.exists()
    if not old_exists and not new_exists:
        raise AskError(f"Neither {old_dir} nor {new_dir} exists.")
    if old_exists and new_exists:
        raise AskError(f"Cannot rename {old_dir} to {new_dir}: target already exists.")
    if old_exists:
        old_dir.rename(new_dir)
    old_container = incus.Container(slug.slugify(old))
    snapshot = old_container.snapshot()
    if snapshot is None:
        raise incus.ContainerNotFoundError(f"No container named {slug.slugify(old)!r}.")
    if snapshot.is_running():
        old_container.stop()
    old_container.rename(slug.slugify(new))
    incus.Container(slug.slugify(new)).move_bind_mount(old_dir, new_dir)


def _confirm(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() in ("", "y", "yes")


def _running_container(
    project_dir: Path, create_missing: bool
) -> tuple[incus.Container, incus.InstanceSnapshot | None]:
    container_name = slug.slugify(project_dir.name)
    container = incus.Container(container_name)
    snapshot = container.snapshot()
    if snapshot is None:
        if not create_missing and not _confirm(
            f"No container named {container_name!r} exists. Create it now? [Y/n] "
        ):
            raise incus.ContainerNotFoundError(
                f"No container named {container_name!r}. Run `ask create` first."
            )
        logger.debug("container %r does not exist; creating it", container_name)
        create()
        return container, None
    if not snapshot.is_running():
        logger.debug("starting stopped container %r", container_name)
        container.start()
    else:
        logger.debug("container %r is already running", container_name)
    _record_invocation(container)
    return container, snapshot


def _configuration_changed(
    snapshot: incus.InstanceSnapshot, resolved: manifest.ResolvedManifest
) -> bool:
    if snapshot is None:
        return False
    configuration = convergence.effective_configuration(resolved)
    current = convergence.fingerprint(configuration)
    converged = snapshot.converged_fingerprint()
    changed = converged != current
    logger.debug(
        "container converged fingerprint %s, current %s: configuration %s",
        converged,
        current,
        "changed" if changed else "unchanged",
    )
    return changed


def _convergence_is_stale(snapshot: incus.InstanceSnapshot) -> bool:
    converged_at = snapshot.converged_at()
    if converged_at is None:
        return False
    stale = datetime.now(UTC) - converged_at > _CONVERGENCE_MAX_AGE
    logger.debug(
        "container converged at %s: convergence %s",
        converged_at.isoformat(),
        "stale" if stale else "fresh",
    )
    return stale


def _should_converge_stale(converge_changed: bool | None) -> bool:
    if converge_changed is not None:
        return converge_changed
    if not sys.stdin.isatty():
        print(STALE_WARNING, file=sys.stderr)
        return False
    return _confirm(STALE_PROMPT)


def _should_converge(converge_changed: bool | None) -> bool:
    if converge_changed is not None:
        return converge_changed
    if not sys.stdin.isatty():
        print(CHANGED_WARNING, file=sys.stderr)
        return False
    return _confirm(CHANGED_PROMPT)


def _converged_container(
    project_dir: Path,
    resolved: manifest.ResolvedManifest,
    create_missing: bool,
    converge_changed: bool | None,
) -> incus.Container:
    container, snapshot = _running_container(project_dir, create_missing)
    with _keep_invocation_fresh(container):
        freshly_created = snapshot is None
        if not freshly_created:
            assert snapshot is not None
            if _configuration_changed(snapshot, resolved):
                if _should_converge(converge_changed):
                    logger.debug("converging container %r", container.name)
                    converge()
                else:
                    logger.debug("skipping convergence of container %r", container.name)
            elif _convergence_is_stale(snapshot):
                if _should_converge_stale(converge_changed):
                    logger.debug("converging stale container %r", container.name)
                    converge()
                else:
                    logger.debug(
                        "skipping convergence of stale container %r", container.name
                    )
    return container


def _exec_in_container(
    project_dir: Path,
    resolved: manifest.ResolvedManifest,
    command: list[str],
    cwd: Path,
    variables: dict[str, str],
    gui: bool,
    create_missing: bool,
    converge_changed: bool | None,
    required_binary: str | None = None,
    required_agent: str | None = None,
) -> None:
    user = config.resolve_user(resolved.flavor)
    container = _converged_container(
        project_dir, resolved, create_missing, converge_changed
    )
    if required_binary is not None and not container.is_installed(required_binary):
        agent_name = required_agent or required_binary
        enabled = (
            required_agent in resolved.agent_names
            if required_agent is not None
            else required_binary in resolved.agent_names
        )
        if enabled:
            raise agents.AgentError(
                f"Agent {agent_name!r} is not installed in the ask. "
                "Converge the ask to install it: `ask converge`."
            )
        raise agents.AgentError(
            f"Agent {agent_name!r} is not enabled in the flavour layers "
            "that apply to this project."
        )
    _record_invocation(container)
    user_env = _start_user_session(container, user)
    with gui_support.session(container, user, enabled=gui) as gui_env:
        returncode = container.exec_command(
            user.uid,
            user.gid,
            cwd,
            command,
            env=variables | user_env | gui_env,
        )
    _record_invocation(container)
    sys.exit(returncode)


def _start_user_session(
    container: incus.Container, user: ResolvedUser
) -> dict[str, str]:
    container.start_user_manager(user.uid)
    return home_env(user) | user_session.env(user)


def _record_invocation(container: incus.Container) -> None:
    container.set_invocation_at(datetime.now(UTC))


def _refresh_invocations(container: incus.Container, stop: threading.Event) -> None:
    while not stop.wait(_INVOCATION_REFRESH_INTERVAL):
        try:
            _record_invocation(container)
        except AskError:
            return


@contextmanager
def _keep_invocation_fresh(container: incus.Container) -> Iterator[None]:
    stop = threading.Event()
    thread = threading.Thread(
        target=_refresh_invocations, args=(container, stop), daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
