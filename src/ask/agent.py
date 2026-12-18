from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated

from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    StrictBool,
    StrictStr,
    ValidationInfo,
)
from pydantic_core import PydanticCustomError

from ask.env import Env
from ask.errors import AskError
from ask.incus import Mount
from ask.module import resolve_packages
from ask.problems import unknown_name, unknown_options
from ask.schema import FORBID_UNKNOWN_KEYS
from ask.user import ResolvedUser


class AgentError(AskError):
    pass


@dataclass(frozen=True)
class AptRepository:
    key_url: str
    keyring_path: str
    repo: str
    filename: str


@dataclass(frozen=True)
class Agent:
    name: str
    packages: dict[str, list[str]] = field(default_factory=dict)
    apt_repositories: list[AptRepository] = field(default_factory=list)
    agent_instructions_key: str = "agents_md"
    agent_instructions_path: str | None = None
    auth_paths: list[str] = field(default_factory=list)
    skills_paths: list[str] = field(default_factory=list)
    config_paths: list[str] = field(default_factory=list)
    aliases: tuple[str, ...] = ()
    binary_override: str | None = None
    agent_instructions_aliases: tuple[str, ...] = ()

    @property
    def binary(self) -> str:
        return self.binary_override or self.name

    def packages_for(self, distribution: str) -> list[str]:
        return resolve_packages(self.packages, distribution)

    def apt_repositories_for(self, distribution: str) -> list[AptRepository]:
        return self.apt_repositories if distribution == "debian" else []

    def option_keys(self) -> set[str]:
        keys = {"auth", "skills", "config"}
        if self.agent_instructions_path is not None:
            keys.add(self.agent_instructions_key)
            keys.update(self.agent_instructions_aliases)
        return keys

    def candidate_mounts(
        self, user: ResolvedUser, options: dict[str, bool] | None = None
    ) -> list[Mount]:
        options = options or {}
        # (state path, readonly); auth paths hold credentials, so they are
        # mounted read-only to keep anything in the container from modifying
        # them on the host
        state_paths: list[tuple[str, bool]] = []
        instructions_enabled = options.get(self.agent_instructions_key, True)
        for alias in self.agent_instructions_aliases:
            if alias in options:
                instructions_enabled = options[alias]
        if self.agent_instructions_path is not None and instructions_enabled:
            state_paths.append((self.agent_instructions_path, False))
        if options.get("auth", True):
            state_paths += [(path, True) for path in self.auth_paths]
        if options.get("skills", True):
            state_paths += [(path, False) for path in self.skills_paths]
        if options.get("config", True):
            state_paths += [(path, False) for path in self.config_paths]
        return [
            Mount(
                host_path=Path.home() / state_path,
                container_path=Path(f"/home/{user.name}") / state_path,
                readonly=readonly,
            )
            for state_path, readonly in state_paths
        ]

    def mounts_for(
        self, user: ResolvedUser, options: dict[str, bool] | None = None
    ) -> list[Mount]:
        return [
            mount
            for mount in self.candidate_mounts(user, options)
            if mount.host_path.exists()
        ]


@dataclass(frozen=True)
class Claude(Agent):
    name: str = "claude"
    packages: dict[str, list[str]] = field(
        default_factory=lambda: {
            "arch": ["aur:claude-code"],
            "debian": ["claude-code"],
        }
    )
    # Anthropic publishes an official signed apt repository; use its latest
    # channel, matching the @latest npm install it replaces
    apt_repositories: list[AptRepository] = field(
        default_factory=lambda: [
            AptRepository(
                key_url="https://downloads.claude.ai/keys/claude-code.asc",
                keyring_path="/etc/apt/keyrings/claude-code.asc",
                repo="deb [signed-by=/etc/apt/keyrings/claude-code.asc] "
                "https://downloads.claude.ai/claude-code/apt/latest latest main",
                filename="claude-code",
            )
        ]
    )
    agent_instructions_key: str = "claude_md"
    agent_instructions_path: str = ".claude/CLAUDE.md"
    auth_paths: list[str] = field(default_factory=lambda: [".claude/.credentials.json"])
    skills_paths: list[str] = field(default_factory=lambda: [".claude/skills"])
    config_paths: list[str] = field(
        default_factory=lambda: [".claude.json", ".claude/settings.json"]
    )


@dataclass(frozen=True)
class OpenCode(Agent):
    name: str = "opencode"
    packages: dict[str, list[str]] = field(
        default_factory=lambda: {
            "arch": ["opencode"],
            "debian": ["nodejs", "npm", "npm:opencode-ai"],
        }
    )
    agent_instructions_key: str = "agents_md"
    agent_instructions_path: str = ".config/opencode/AGENTS.md"
    auth_paths: list[str] = field(
        default_factory=lambda: [".local/share/opencode/auth.json"]
    )
    skills_paths: list[str] = field(default_factory=lambda: [".config/opencode/skills"])
    config_paths: list[str] = field(
        default_factory=lambda: [
            ".config/opencode/opencode.jsonc",
            ".config/opencode/cli.json",
        ]
    )


@dataclass(frozen=True)
class Codex(Agent):
    name: str = "codex"
    packages: dict[str, list[str]] = field(
        default_factory=lambda: {
            "arch": ["openai-codex"],
            "debian": ["nodejs", "npm", "npm:@openai/codex"],
        }
    )
    agent_instructions_key: str = "agents_md"
    agent_instructions_path: str = ".codex/AGENTS.md"
    auth_paths: list[str] = field(default_factory=lambda: [".codex/auth.json"])
    skills_paths: list[str] = field(default_factory=lambda: [".codex/skills"])
    config_paths: list[str] = field(default_factory=lambda: [".codex/config.toml"])


@dataclass(frozen=True)
class Pi(Agent):
    name: str = "pi"
    packages: dict[str, list[str]] = field(
        default_factory=lambda: {
            "arch": ["aur:pi"],
            # curl fetches the standalone binary; npm runs `pi install npm:<ext>`
            "debian": ["curl", "nodejs", "npm"],
        }
    )
    agent_instructions_key: str = "system_md"
    agent_instructions_path: str = ".pi/agent/SYSTEM.md"
    auth_paths: list[str] = field(default_factory=lambda: [".pi/agent/auth.json"])
    skills_paths: list[str] = field(default_factory=lambda: [".pi/agent/skills"])
    config_paths: list[str] = field(
        default_factory=lambda: [
            ".pi/agent/settings.json",
            ".pi/agent/mcp.json",
            ".pi/agent/models.json",
        ]
    )


@dataclass(frozen=True)
class OhMyPi(Agent):
    name: str = "oh-my-pi"

    @property
    def binary(self) -> str:
        return "omp"

    packages: dict[str, list[str]] = field(
        default_factory=lambda: {
            "arch": ["aur:oh-my-pi-bin"],
            # curl fetches the standalone binary from GitHub releases
            "debian": ["curl"],
        }
    )
    agent_instructions_key: str = "agents_md"
    agent_instructions_path: str = ".omp/agent/AGENTS.md"
    # omp stores credentials in its WAL-mode SQLite database; the -wal and -shm
    # sidecars must be mounted too or recent logins are invisible inside
    auth_paths: list[str] = field(
        default_factory=lambda: [
            ".omp/agent/agent.db",
            ".omp/agent/agent.db-wal",
            ".omp/agent/agent.db-shm",
        ]
    )
    skills_paths: list[str] = field(default_factory=lambda: [".omp/agent/skills"])
    # model role choices live in config.yml; the model registry is a WAL-mode
    # SQLite db, so its -wal/-shm sidecars must be mounted alongside
    config_paths: list[str] = field(
        default_factory=lambda: [
            ".omp/agent/config.yml",
            ".omp/agent/models.db",
            ".omp/agent/models.db-wal",
            ".omp/agent/models.db-shm",
        ]
    )
    aliases: tuple[str, ...] = ("omp",)


@dataclass(frozen=True)
class MistralVibe(Agent):
    name: str = "mistral-vibe"

    @property
    def binary(self) -> str:
        return "vibe"

    packages: dict[str, list[str]] = field(
        default_factory=lambda: {
            # the AUR package pulls in Vibe's Python dependencies as system
            # packages; pipx keeps them in an isolated environment
            "arch": ["python-pipx", "pipx:mistral-vibe"],
            "debian": ["pipx", "pipx:mistral-vibe"],
        }
    )
    agent_instructions_key: str = "agents_md"
    agent_instructions_path: str = ".vibe/AGENTS.md"
    auth_paths: list[str] = field(default_factory=lambda: [".vibe/.env"])
    skills_paths: list[str] = field(default_factory=lambda: [".vibe/skills"])
    config_paths: list[str] = field(
        default_factory=lambda: [
            ".vibe/config.toml",
            ".vibe/agents",
            ".vibe/prompts",
        ]
    )
    aliases: tuple[str, ...] = ("vibe",)


_AGENTS: dict[str, Agent] = {
    "claude": Claude(),
    "opencode": OpenCode(),
    "codex": Codex(),
    "pi": Pi(),
    "oh-my-pi": OhMyPi(),
    "mistral-vibe": MistralVibe(),
}


def known_names() -> list[str]:
    return sorted(_AGENTS)


def resolve(name: str) -> Agent:
    try:
        return _AGENTS[name]
    except KeyError:
        raise ValueError(f"no known agent named {name!r}") from None


def resolve_custom(name: str, base_name: str) -> Agent:
    base = resolve(base_name)
    aliases = base.agent_instructions_aliases
    if (
        base.agent_instructions_path is not None
        and base.agent_instructions_key != "agents_md"
    ):
        aliases = (*aliases, "agents_md")
    return replace(
        base,
        name=name,
        binary_override=base.binary,
        agent_instructions_aliases=aliases,
    )


# Aliases resolve on the command line only; configuration uses canonical names
_ALIASES: dict[str, str] = {
    alias: name for name, agent in _AGENTS.items() for alias in agent.aliases
}


def resolve_name(name: str) -> Agent | None:
    return _AGENTS.get(_ALIASES.get(name, name))


def known_with_aliases() -> list[str]:
    return [
        f"{name} (aliases: {', '.join(agent.aliases)})" if agent.aliases else name
        for name, agent in sorted(_AGENTS.items())
    ]


def _check_name(name: str, info: ValidationInfo) -> str:
    custom_names = (info.context or {}).get("custom_agent_names", set())
    if name not in _AGENTS and name not in custom_names:
        raise unknown_name("agent", name, known_names())
    return name


AgentName = Annotated[StrictStr, AfterValidator(_check_name)]


def _check_type(name: str) -> str:
    if name not in _AGENTS:
        raise unknown_name("agent", name, known_names())
    return name


AgentType = Annotated[StrictStr, AfterValidator(_check_type)]


@dataclass
class AgentSettings:
    __pydantic_config__ = FORBID_UNKNOWN_KEYS
    enabled: Annotated[
        StrictBool,
        Field(
            description="Whether the agent is installed; `false` removes an agent enabled in a lower layer."
        ),
    ] = True
    type: Annotated[
        AgentType | None,
        Field(
            description="Base agent type for a custom agent; required when the entry name is not a supported agent."
        ),
    ] = None
    options: Annotated[
        dict[str, StrictBool],
        Field(
            description="Per-agent options, e.g. `auth = false` skips mounting the agent's credentials."
        ),
    ] = field(default_factory=dict)
    extensions: Annotated[
        list[StrictStr],
        Field(
            description="Extensions for the agent to install; only `pi` and `oh-my-pi` support extensions. Extensions removed from the configuration are uninstalled on converge."
        ),
    ] = field(default_factory=list)
    env: Annotated[
        Env,
        Field(
            description="Environment variables for this agent; `false` unsets the variable."
        ),
    ] = field(default_factory=dict)
    command: Annotated[
        list[StrictStr] | None,
        Field(
            description="Command template for this agent; `${agent_binary}` is replaced with the agent's binary and command-line arguments are appended. Defaults to [`${agent_binary}`]."
        ),
    ] = None


_ENV = "env"
_EXTENSIONS = "extensions"
_COMMAND = "command"
_TYPE = "type"

# pi and oh-my-pi are the agents whose extensions ask provisions
EXTENSIONS_AGENTS = {"pi", "oh-my-pi"}


def _to_settings(value: object) -> object:
    if isinstance(value, bool):
        return {"enabled": value}
    if isinstance(value, dict):
        env = {_ENV: value[_ENV]} if _ENV in value else {}
        extensions = {_EXTENSIONS: value[_EXTENSIONS]} if _EXTENSIONS in value else {}
        command = {_COMMAND: value[_COMMAND]} if _COMMAND in value else {}
        agent_type = {_TYPE: value[_TYPE]} if _TYPE in value else {}
        options = {
            key: option
            for key, option in value.items()
            if key not in (_ENV, _EXTENSIONS, _COMMAND, _TYPE)
        }
        return {"options": options} | agent_type | env | extensions | command
    raise PydanticCustomError(
        "bool_or_table", "Input should be a valid boolean or table"
    )


def _base_name(name: str, settings: AgentSettings, custom_types: dict[str, str]) -> str:
    if settings.type is not None:
        return settings.type
    if name in _AGENTS:
        return name
    return custom_types.get(name, name)


def _check_options(
    entries: dict[str, AgentSettings], info: ValidationInfo
) -> dict[str, AgentSettings]:
    custom_types = (info.context or {}).get("custom_agent_types", {})
    for name, settings in entries.items():
        base_name = _base_name(name, settings, custom_types)
        if base_name not in _AGENTS:
            raise unknown_name("agent", name, known_names())
        if name in _AGENTS and settings.type in (None, name):
            option_keys = _AGENTS[name].option_keys()
        else:
            option_keys = resolve_custom(name, base_name).option_keys()
        unknown = sorted(key for key in settings.options if key not in option_keys)
        if unknown:
            raise unknown_options("agent", name, unknown, option_keys)
    return entries


def _check_extensions(
    entries: dict[str, AgentSettings], info: ValidationInfo
) -> dict[str, AgentSettings]:
    custom_types = (info.context or {}).get("custom_agent_types", {})
    for name, settings in entries.items():
        base_name = _base_name(name, settings, custom_types)
        if base_name not in EXTENSIONS_AGENTS and settings.extensions:
            raise PydanticCustomError(
                "unsupported_extensions",
                "extensions are only supported for the pi and oh-my-pi agents, "
                "not {name}",
                {"name": repr(name)},
            )
    return entries


ENTRIES = "entries"


@dataclass
class AgentTable:
    __pydantic_config__ = FORBID_UNKNOWN_KEYS
    default: Annotated[
        AgentName | None,
        Field(
            description="Agent launched by bare `ask agent`; defaults to the first enabled agent."
        ),
    ] = None
    env: Annotated[
        Env,
        Field(description="Environment variables shared by all agents in the layer."),
    ] = field(default_factory=dict)
    command: Annotated[
        list[StrictStr] | None,
        Field(
            description="Command template shared by all agents in the layer; `${agent_binary}` is replaced with each agent's binary and command-line arguments are appended. Defaults to [`${agent_binary}`]."
        ),
    ] = None
    entries: Annotated[
        dict[AgentName, Annotated[AgentSettings, BeforeValidator(_to_settings)]],
        AfterValidator(_check_options),
        AfterValidator(_check_extensions),
        Field(
            description="Agent name to settings; each value may also be a bare `true`/`false` for defaults."
        ),
    ] = field(default_factory=dict)


_RESERVED_KEYS = {"default", _ENV, _COMMAND}


def to_table(value: object) -> object:
    if not isinstance(value, dict):
        raise PydanticCustomError("table", "Input should be a valid table")
    reserved = {key: value[key] for key in _RESERVED_KEYS if key in value}
    entries = {
        name: settings for name, settings in value.items() if name not in _RESERVED_KEYS
    }
    return reserved | {ENTRIES: entries}
