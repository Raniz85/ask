from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field, StrictStr
from pydantic_core import PydanticCustomError

from ask import agent, env, ide, tool_manager, tool_runner
from ask.agent import Agent
from ask.config import (
    BASE_LAYER,
    BindMount,
    BindMounts,
    Flavor,
    HomePath,
    Layer,
    ManagedFile,
    Services,
    Volume,
    Volumes,
    _parse_services,
    _validate,
    read_toml,
    resolve_taskfile_paths,
)
from ask.env import Env
from ask.incus import Mount
from ask.removal import is_removal, removals
from ask.schema import FORBID_UNKNOWN_KEYS
from ask.tool_manager import Mise
from ask.tool_runner import ToolRunner
from ask.user import ResolvedUser


def _validate_scripts(
    scripts: dict[StrictStr, StrictStr],
) -> dict[StrictStr, StrictStr]:
    for name, command in scripts.items():
        if not name.strip():
            raise PydanticCustomError(
                "empty_script_name",
                "script name cannot be empty",
            )
        if not command.strip():
            raise PydanticCustomError(
                "empty_script_command",
                "script command cannot be empty for script '{name}'",
                {"name": name},
            )
    return scripts


@dataclass
class Manifest:
    __pydantic_config__ = FORBID_UNKNOWN_KEYS
    packages: Annotated[
        list[StrictStr],
        Field(
            description="Packages to install; `aur:` prefix installs from the AUR, a `-` prefix removes a package set in a lower layer."
        ),
    ] = field(default_factory=list)
    bind_mounts: Annotated[
        BindMounts,
        Field(
            description="Host paths to bind-mount into the container; either a path, mounted at the same path, or a bind mount table. `~` expands to the home directory."
        ),
    ] = field(default_factory=list)
    volumes: Annotated[
        Volumes,
        Field(
            description="Incus storage volumes to attach into the container; each is a `[[volumes]]` table with a `name` and a `target`."
        ),
    ] = field(default_factory=list)
    services: Annotated[
        Services,
        BeforeValidator(_parse_services),
        Field(
            description="systemd units to manage; keys are unit names (the `.service` suffix is optional), values are `enabled`, `disabled`, or `masked`. Per-user units nest under the reserved `user` table (`[services.user]`). Manifest services take precedence over flavour layers."
        ),
    ] = field(default_factory=Services)
    tool_managers: Annotated[
        list[Annotated[StrictStr, AfterValidator(tool_manager.check_name)]],
        Field(
            description="Tool managers to provision the project's tools with, e.g. `mise`."
        ),
    ] = field(default_factory=list)
    tool_runners: Annotated[
        list[Annotated[StrictStr, AfterValidator(tool_runner.check_name)]],
        Field(
            description="Tool runners to resolve `ask run <name>` targets with; known runners are `just`, `make`, and `task`."
        ),
    ] = field(default_factory=list)
    scripts: Annotated[
        dict[StrictStr, StrictStr],
        AfterValidator(_validate_scripts),
        Field(
            description="Shell scripts exposed as `ask run <name>`; keys are names, values are shell commands."
        ),
    ] = field(default_factory=dict)
    env: Annotated[
        Env,
        Field(
            description="Environment variables to set; `false` unsets the variable instead."
        ),
    ] = field(default_factory=dict)
    taskfiles: Annotated[
        list[HomePath],
        Field(
            description="Extra pyinfra taskfiles to run last during converge; paths are relative to this file."
        ),
    ] = field(default_factory=list)
    files: Annotated[
        list[ManagedFile],
        Field(
            description="Files to write in the container; entries override flavour layers for the same path."
        ),
    ] = field(default_factory=list)


def load(path: Path) -> Manifest:
    data = read_toml(path)
    m = _validate(path, data, Manifest)
    m.taskfiles = resolve_taskfile_paths(path, m.taskfiles)
    return m


@dataclass(frozen=True)
class VolumeMount:
    """A resolved storage volume: its Incus volume name, the container path
    it mounts at, and whether to seed initial content on first creation."""

    volume: str
    target: Path
    initial_copy: bool


def volume_name_for(ask_name: str, volume: Volume) -> str:
    """Global volumes keep their name, local ones are prefixed with the ask's name."""
    if volume.shared:
        return volume.name
    return f"__{ask_name}__{volume.name}"


@dataclass
class LayerMatch:
    """The `when` conditions that made a layer apply; a layer without `when` has no match."""

    files: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


@dataclass
class _MergedAgent:
    name: str
    type: str | None = None
    options: dict[str, bool] = field(default_factory=dict)
    extensions: list[str] = field(default_factory=list)
    envs: list[Env] = field(default_factory=list)
    command: list[str] | None = None


@dataclass
class ResolvedManifest:
    manifest: Manifest
    flavor: Flavor
    flavor_name: str
    project_dir: Path

    def _match(self, layer: Layer) -> LayerMatch | None:
        if layer.when is None:
            return None
        return LayerMatch(
            files=[
                file_name
                for file_name in layer.when.files
                if (self.project_dir / file_name).exists()
            ],
            paths=[
                pattern
                for pattern in layer.when.path
                if self.project_dir.full_match(pattern)
            ],
        )

    def _applies(self, layer: Layer) -> bool:
        match = self._match(layer)
        return match is None or bool(match.files or match.paths)

    @property
    def layer_matches(self) -> dict[str, LayerMatch | None]:
        return {
            name: self._match(self.flavor.layers[name]) for name in self.layer_names
        }

    @property
    def layer_names(self) -> list[str]:
        base = [name for name in self.flavor.layers if name == BASE_LAYER]
        others = sorted(
            (
                name
                for name, layer in self.flavor.layers.items()
                if name != BASE_LAYER and self._applies(layer)
            ),
            key=lambda name: self.flavor.layers[name].order,
        )
        return base + others

    def _flavor_layers(self) -> list[Layer]:
        return [self.flavor.layers[name] for name in self.layer_names]

    def _configured_layers(self) -> list[Layer | Manifest]:
        return [*self._flavor_layers(), self.manifest]

    @property
    def bind_mounts(self) -> list[BindMount]:
        mounts: list[BindMount] = []
        for layer in self._configured_layers():
            mounts += layer.bind_mounts
        return list(dict.fromkeys(mounts))

    def bind_mounts_for(self, user: ResolvedUser) -> list[Mount]:
        return [
            mount.mount_for(user)
            for mount in self.bind_mounts
            if mount.required or mount.source.exists()
        ]

    @property
    def volumes(self) -> list[Volume]:
        volumes: list[Volume] = []
        for layer in self._configured_layers():
            volumes += layer.volumes
        return list(dict.fromkeys(volumes))

    def volumes_for(self, user: ResolvedUser, ask_name: str) -> list[VolumeMount]:
        def resolve(volume: Volume) -> VolumeMount:
            target = volume.target
            if target.parts[0] == "~":
                target = Path(f"/home/{user.name}", *target.parts[1:])
            return VolumeMount(
                volume=volume_name_for(ask_name, volume),
                target=target,
                initial_copy=volume.initial_copy,
            )

        return [resolve(volume) for volume in self.volumes]

    @property
    def taskfiles(self) -> list[Path]:
        taskfiles: list[Path] = []
        for layer in self._configured_layers():
            taskfiles += layer.taskfiles
        return list(dict.fromkeys(taskfiles))

    @property
    def files(self) -> list[ManagedFile]:
        merged: dict[Path, ManagedFile] = {}
        for layer in self._configured_layers():
            for file in layer.files:
                merged[file.path] = file
        return list(merged.values())

    @property
    def packages(self) -> list[str]:
        packages: list[str] = []
        for layer in self._configured_layers():
            removed = removals(layer.packages)
            packages = [p for p in packages if p not in removed]
            packages += [p for p in layer.packages if not is_removal(p)]
        return list(dict.fromkeys(packages))

    def merged_agents(self) -> list[_MergedAgent]:
        merged: dict[str, _MergedAgent] = {}
        for layer in self._flavor_layers():
            for name, settings in layer.agents.entries.items():
                if not settings.enabled:
                    merged.pop(name, None)
                    continue
                entry = merged.setdefault(name, _MergedAgent(name))
                if settings.type is not None:
                    entry.type = settings.type
                entry.options.update(settings.options)
                entry.extensions = list(
                    dict.fromkeys([*entry.extensions, *settings.extensions])
                )
                entry.envs.append(settings.env)
                if settings.command is not None:
                    entry.command = settings.command
        return list(merged.values())

    @property
    def agent_names(self) -> list[str]:
        return [entry.name for entry in self.merged_agents()]

    def _custom_agent_type(self, name: str) -> str | None:
        for layer in reversed(self._flavor_layers()):
            settings = layer.agents.entries.get(name)
            if settings is not None and settings.type is not None:
                return settings.type
        return None

    def _entry_base_name(self, entry: _MergedAgent) -> str:
        return entry.type or self._custom_agent_type(entry.name) or entry.name

    @property
    def agent_base_names(self) -> set[str]:
        return {self._entry_base_name(entry) for entry in self.merged_agents()}

    def resolve_agent(self, name: str) -> Agent | None:
        entry = next(
            (entry for entry in self.merged_agents() if entry.name == name), None
        )
        if entry is not None:
            base_name = self._entry_base_name(entry)
            if base_name != name:
                return agent.resolve_custom(name, base_name)
            return agent.resolve(name)
        return agent.resolve_name(name)

    @property
    def default_agent(self) -> str | None:
        defaults = [
            layer.agents.default
            for layer in self._flavor_layers()
            if layer.agents.default is not None
        ]
        if not defaults:
            return next(iter(self.agent_names), None)
        if defaults[-1] not in self.agent_names:
            raise agent.AgentError(
                f"The default agent {defaults[-1]!r} is not enabled in the flavour "
                "layers that apply to this project."
            )
        return defaults[-1]

    @property
    def instance_env(self) -> dict[str, str]:
        return env.merge(layer.env for layer in self._configured_layers())

    def agent_command(self, name: str, args: tuple[str, ...]) -> list[str]:
        entry = next(
            (entry for entry in self.merged_agents() if entry.name == name), None
        )
        command = entry.command if entry is not None else None
        if command is None:
            command = next(
                (
                    layer.agents.command
                    for layer in reversed(self._flavor_layers())
                    if layer.agents.command is not None
                ),
                None,
            )
        if command is None:
            command = ["${agent_binary}"]
        resolved_agent = self.resolve_agent(name)
        if resolved_agent is None:
            raise agent.AgentError(f"Unknown agent {name!r}.")
        binary = resolved_agent.binary
        return [part.replace("${agent_binary}", binary) for part in command] + list(
            args
        )

    def agent_env(self, name: str) -> dict[str, str]:
        own_envs = next(
            (entry.envs for entry in self.merged_agents() if entry.name == name), []
        )
        return env.merge(
            [
                *(layer.env for layer in self._configured_layers()),
                *(layer.agents.env for layer in self._flavor_layers()),
                *own_envs,
            ]
        )

    @property
    def agents(self) -> list[Agent]:
        resolved_agents = []
        for name in self.agent_names:
            resolved_agent = self.resolve_agent(name)
            assert resolved_agent is not None
            resolved_agents.append(resolved_agent)
        return resolved_agents

    @property
    def agent_extensions(self) -> dict[str, list[str]]:
        extensions: dict[str, list[str]] = {}
        for entry in self.merged_agents():
            if (
                self._entry_base_name(entry) in agent.EXTENSIONS_AGENTS
                and entry.extensions
            ):
                extensions[entry.name] = entry.extensions
        return extensions

    def agent_extension_tracking_key(self, name: str) -> str:
        entry = next(
            (entry for entry in self.merged_agents() if entry.name == name), None
        )
        if entry is not None:
            base_name = self._entry_base_name(entry)
            if base_name != name:
                return f"{name}@{base_name}"
        return name

    @property
    def tool_managers(self) -> list[Mise]:
        names = dict.fromkeys(self.manifest.tool_managers)
        return [tool_manager.resolve(name) for name in names]

    @property
    def tool_runners(self) -> list[ToolRunner]:
        names = dict.fromkeys(self.manifest.tool_runners)
        return [tool_runner.resolve(name) for name in names]

    @property
    def services(self) -> Services:
        system: dict[str, str] = {}
        user: dict[str, str] = {}
        for layer in self._flavor_layers():
            system.update(layer.services.system)
            user.update(layer.services.user)
        # Manifest services take precedence over layer services
        system.update(self.manifest.services.system)
        user.update(self.manifest.services.user)
        return Services(system=system, user=user)

    @property
    def scripts(self) -> dict[str, str]:
        return self.manifest.scripts

    def agent_mounts(self, user: ResolvedUser) -> list[Mount]:
        mounts: list[Mount] = []
        for entry in self.merged_agents():
            resolved_agent = self.resolve_agent(entry.name)
            assert resolved_agent is not None
            mounts += resolved_agent.mounts_for(user, entry.options)
        return mounts

    @property
    def ide_names(self) -> list[str]:
        names: list[str] = []
        for layer in self._flavor_layers():
            names += layer.ides
        return list(dict.fromkeys(names))

    @property
    def ides(self) -> list[ide.Ide]:
        return [ide.resolve(name) for name in self.ide_names]

    def ide_mounts(self, user: ResolvedUser) -> list[Mount]:
        mounts: list[Mount] = []
        for resolved_ide in self.ides:
            mounts += resolved_ide.mounts_for(user)
        return mounts
