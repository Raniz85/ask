import json
import logging
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ask.errors import AskError

logger = logging.getLogger(__name__)

_IMAGE_ALIASES = {
    "arch": "images:archlinux/current",
    "debian": "images:debian/13",
}

_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_COMMON_CONFIG = {
    "security.nesting": "true",
    "security.privileged": "false",
}

_ASK_MARKER_CONFIG_KEY = "user.ask.created"
_PROJECT_PATH_CONFIG_KEY = "user.ask.project"
_FLAVOUR_CONFIG_KEY = "user.ask.flavour"
_LAYERS_CONFIG_KEY = "user.ask.layers"
_MANAGED_PACKAGES_CONFIG_KEY = "user.ask.packages"
_MANAGED_EXTENSIONS_CONFIG_KEY = "user.ask.extensions"
_MANAGED_FILES_CONFIG_KEY = "user.ask.files"
_GUI_SESSIONS_CONFIG_KEY = "user.ask.gui_sessions"
_CONVERGED_VERSION_CONFIG_KEY = "user.ask.converged.version"
_CONVERGED_HASH_CONFIG_KEY = "user.ask.converged.hash"
_CONVERGED_CONFIGURATION_CONFIG_KEY = "user.ask.converged.configuration"
_CONVERGED_AT_CONFIG_KEY = "user.ask.converged.at"
# Public because the in-instance idle watcher reads the same key through the
# in-instance Incus socket; see ask.idle.
INVOCATION_AT_CONFIG_KEY = "user.ask.invocation.at"


def _trusted_config_key(tool_manager: str) -> str:
    return f"user.ask.{tool_manager}.trusted"


class IncusError(AskError):
    pass


class ContainerNotFoundError(AskError):
    pass


class ContainerExistsError(AskError):
    pass


def _failure_message(error: subprocess.CalledProcessError) -> str:
    message = f"`{shlex.join(error.cmd)}` failed with exit status {error.returncode}"
    if error.stderr:
        return f"{message}: {error.stderr.strip()}"
    return f"{message}."


def _incus(
    command: list[str], capture: bool = False
) -> subprocess.CompletedProcess[str]:
    logger.debug("executing %s", shlex.join(command))
    try:
        if capture:
            return subprocess.run(command, check=True, capture_output=True, text=True)
        subprocess.run(command, check=True)
        return subprocess.CompletedProcess(command, returncode=0, stdout="", stderr="")
    except FileNotFoundError as error:
        raise IncusError(
            "The incus command was not found. Is Incus installed and on PATH?"
        ) from error
    except subprocess.CalledProcessError as error:
        raise IncusError(_failure_message(error)) from error


def known_distributions() -> list[str]:
    return sorted(_IMAGE_ALIASES)


def image_for(distribution: str) -> str:
    try:
        return _IMAGE_ALIASES[distribution]
    except KeyError:
        raise ValueError(
            f"no known Incus image for distribution {distribution!r}"
        ) from None


def device_name_for(path: Path, prefix: str = "bind") -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]", "-", str(path))
    return f"{prefix}-{slug}"


@dataclass(frozen=True)
class Mount:
    host_path: Path
    container_path: Path
    readonly: bool = False


@dataclass(frozen=True)
class Fingerprint:
    version: str
    config_hash: str


@dataclass(frozen=True)
class ConvergedState:
    fingerprint: Fingerprint
    configuration: str
    at: datetime


@dataclass(frozen=True)
class InstanceSnapshot:
    status: str
    config: dict[str, str]
    created_at: str = ""

    def is_running(self) -> bool:
        return self.status == "Running"

    def converged_fingerprint(self) -> Fingerprint | None:
        version = self.config.get(_CONVERGED_VERSION_CONFIG_KEY)
        config_hash = self.config.get(_CONVERGED_HASH_CONFIG_KEY)
        if not version or not config_hash:
            return None
        return Fingerprint(version=version, config_hash=config_hash)

    def converged_at(self) -> datetime | None:
        recorded = self.config.get(_CONVERGED_AT_CONFIG_KEY)
        if not recorded:
            return None
        try:
            return datetime.fromisoformat(recorded)
        except ValueError:
            return None

    def last_invocation(self) -> datetime | None:
        recorded = self.config.get(INVOCATION_AT_CONFIG_KEY)
        if not recorded:
            return None
        try:
            return datetime.fromisoformat(recorded)
        except ValueError:
            return None

    def project_path(self) -> Path | None:
        recorded = self.config.get(_PROJECT_PATH_CONFIG_KEY)
        return Path(recorded) if recorded else None

    def flavour(self) -> str | None:
        return self.config.get(_FLAVOUR_CONFIG_KEY) or None

    def layers(self) -> list[str]:
        recorded = self.config.get(_LAYERS_CONFIG_KEY)
        return recorded.split(",") if recorded else []


def list_asks() -> list[tuple[str, InstanceSnapshot]]:
    """List all Incus containers created by ask, as (name, snapshot) pairs.

    A container counts as an ask only if it carries ask's own ``user.ask.*``
    configuration; plain Incus containers are not asks.
    """
    result = _incus(["incus", "list", "--format", "json"], capture=True)
    asks = []
    for instance in json.loads(result.stdout):
        config = instance.get("config") or {}
        if any(key.startswith("user.ask.") for key in config):
            asks.append(
                (
                    instance["name"],
                    InstanceSnapshot(
                        status=instance["status"],
                        config=config,
                        created_at=instance.get("created_at") or "",
                    ),
                )
            )
    return sorted(asks, key=lambda ask: ask[0])


def _device_is_readonly(device: dict[str, object]) -> bool:
    value = device.get("readonly", False)
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _diff_devices(
    existing: dict[str, dict[str, object]], desired: dict[str, Mount]
) -> tuple[set[str], dict[str, Mount]]:
    to_remove = {
        device_name
        for device_name, device in existing.items()
        if device_name not in desired
        or _device_is_readonly(device) != desired[device_name].readonly
    }
    to_add = {
        device_name: mount
        for device_name, mount in desired.items()
        if device_name not in existing or device_name in to_remove
    }
    return to_remove, to_add


def stale_packages(managed: list[str], desired: list[str]) -> list[str]:
    return sorted(set(managed) - set(desired))


def _add_disk_device(container_name: str, device_name: str, mount: Mount) -> None:
    command = [
        "incus",
        "config",
        "device",
        "add",
        container_name,
        device_name,
        "disk",
        f"source={mount.host_path}",
        f"path={mount.container_path}",
        "shift=true",
    ]
    if mount.readonly:
        command.append("readonly=true")
    _incus(command)


def ensure_storage_volume(pool: str, volume: str) -> None:
    result = _incus(
        [
            "incus",
            "storage",
            "volume",
            "list",
            pool,
            "type=custom",
            "--format",
            "csv",
            "--columns",
            "n",
        ],
        capture=True,
    )
    if volume not in result.stdout.splitlines():
        _incus(["incus", "storage", "volume", "create", pool, volume])


def volume_device_name_for(volume: str, target: Path) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]", "-", f"{volume}{target}")
    return f"volume-{slug}"


def _remove_device(container_name: str, device_name: str) -> None:
    _incus(
        ["incus", "config", "device", "remove", container_name, device_name],
    )


@dataclass(frozen=True)
class Container:
    name: str
    # device map from the instance's JSON listing, fetched once per container
    # and dropped whenever the container's devices change
    _devices: dict[str, dict[str, object]] | None = field(
        default=None, compare=False, repr=False
    )

    @staticmethod
    def create(name: str, distribution: str) -> "Container":
        command = ["incus", "launch", image_for(distribution), name]
        for key, value in _COMMON_CONFIG.items():
            command += ["--config", f"{key}={value}"]
        command += ["--config", f"{_ASK_MARKER_CONFIG_KEY}=true"]
        _incus(command)
        container = Container(name)
        # the shared package cache volume is attached at creation, not only
        # on converge, so the package cache is populated permanently
        if distribution == "arch":
            ensure_storage_volume("default", "ask-pacman")
            container.attach_volume(
                "default", "ask-pacman", "pacman-cache", Path("/var/cache/pacman/pkg")
            )
        elif distribution == "debian":
            ensure_storage_volume("default", "ask-apt")
            container.attach_volume(
                "default", "ask-apt", "apt-cache", Path("/var/cache/apt/archives")
            )
        return container

    def snapshot(self) -> InstanceSnapshot | None:
        result = _incus(["incus", "list", self.name, "--format", "json"], capture=True)
        for instance in json.loads(result.stdout):
            if instance["name"] == self.name:
                return InstanceSnapshot(
                    status=instance["status"],
                    config=instance["config"],
                    created_at=instance.get("created_at") or "",
                )
        return None

    def start(self) -> None:
        _incus(["incus", "start", self.name])

    def restart(self) -> None:
        _incus(["incus", "restart", self.name])

    def stop(self) -> None:
        _incus(["incus", "stop", self.name])

    def delete(self) -> None:
        _incus(["incus", "delete", self.name])

    def rename(self, new_name: str) -> None:
        _incus(["incus", "rename", self.name, new_name])

    def move_bind_mount(self, old_path: Path, new_path: Path) -> None:
        old_device = device_name_for(old_path)
        if old_device in self._device_names():
            _remove_device(self.name, old_device)
        _add_disk_device(
            self.name,
            device_name_for(new_path),
            Mount(host_path=new_path, container_path=new_path),
        )
        self._devices_changed()

    def run_command(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        full_command = ["incus", "exec", self.name, "--disable-stdin", "--", *command]
        logger.debug("executing %s", shlex.join(full_command))
        return subprocess.run(
            full_command,
            check=False,
            capture_output=True,
            text=True,
        )

    def is_installed(self, binary: str) -> bool:
        # `command -v` resolves through the container's PATH, which includes
        # tool-manager shim directories, so it matches how the binary would
        # be found when executed
        result = self.run_command(["sh", "-c", f"command -v {shlex.quote(binary)}"])
        return result.returncode == 0

    def start_user_manager(self, uid: int) -> None:
        _incus(
            [
                "incus",
                "exec",
                self.name,
                "--disable-stdin",
                "--",
                "systemctl",
                "start",
                f"user@{uid}.service",
            ],
            capture=True,
        )

    def _exec_argv(
        self,
        uid: int,
        gid: int,
        cwd: Path,
        command: list[str],
        env: dict[str, str] | None,
        interactive: bool,
    ) -> list[str]:
        env_args = [
            arg
            for key, value in (env or {}).items()
            for arg in ("--env", f"{key}={value}")
        ]
        return [
            "incus",
            "exec",
            self.name,
            "--user",
            str(uid),
            "--group",
            str(gid),
            "--cwd",
            str(cwd),
            *env_args,
            *([] if interactive else ["--disable-stdin"]),
            "--",
            *command,
        ]

    def capture_command(
        self,
        uid: int,
        gid: int,
        cwd: Path,
        command: list[str],
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        full_command = self._exec_argv(uid, gid, cwd, command, env, interactive=False)
        logger.debug("executing %s", shlex.join(full_command))
        try:
            result = subprocess.run(
                full_command,
                check=False,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError as missing_error:
            raise IncusError(
                "The incus command was not found. Is Incus installed and on PATH?"
            ) from missing_error
        if result.returncode == 255:
            failure = subprocess.CalledProcessError(
                result.returncode,
                full_command,
                output=result.stdout,
                stderr=result.stderr,
            )
            raise IncusError(_failure_message(failure)) from failure
        return result

    def exec_command(
        self,
        uid: int,
        gid: int,
        cwd: Path,
        command: list[str],
        env: dict[str, str] | None = None,
        interactive: bool = True,
    ) -> int:
        full_command = self._exec_argv(uid, gid, cwd, command, env, interactive)
        logger.debug("executing %s", shlex.join(full_command))
        result = subprocess.run(
            full_command,
            check=False,
        )
        return result.returncode

    def _device_map(self) -> dict[str, dict[str, object]]:
        # `incus config device list` renders a table (not bare names) on
        # recent Incus versions, so read the device map from the instance's
        # JSON listing instead, which is stable across versions; the listing
        # is fetched once and reused until the container's devices change
        devices = self._devices
        if devices is None:
            result = _incus(
                ["incus", "list", self.name, "--format", "json"], capture=True
            )
            devices = {}
            for instance in json.loads(result.stdout):
                if instance["name"] == self.name:
                    devices = instance.get("devices") or {}
                    break
            object.__setattr__(self, "_devices", devices)
        return devices

    def _device_names(self) -> set[str]:
        return set(self._device_map())

    def _devices_changed(self) -> None:
        object.__setattr__(self, "_devices", None)

    def _bind_devices(self) -> dict[str, dict[str, object]]:
        return {
            name: device
            for name, device in self._device_map().items()
            if name.startswith("bind-")
        }

    def get_managed_packages(self) -> list[str]:
        result = _incus(
            ["incus", "config", "get", self.name, _MANAGED_PACKAGES_CONFIG_KEY],
            capture=True,
        )
        value = result.stdout.strip()
        return value.split(",") if value else []

    def get_managed_extensions(self) -> list[str]:
        result = _incus(
            ["incus", "config", "get", self.name, _MANAGED_EXTENSIONS_CONFIG_KEY],
            capture=True,
        )
        value = result.stdout.strip()
        return value.split(",") if value else []

    def set_managed_extensions(self, extensions: list[str]) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_MANAGED_EXTENSIONS_CONFIG_KEY}={','.join(extensions)}",
            ],
        )

    def set_managed_packages(self, packages: list[str]) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_MANAGED_PACKAGES_CONFIG_KEY}={','.join(packages)}",
            ],
        )

    def get_managed_files(self) -> list[str]:
        result = _incus(
            ["incus", "config", "get", self.name, _MANAGED_FILES_CONFIG_KEY],
            capture=True,
        )
        value = result.stdout.strip()
        return value.split(",") if value else []

    def set_managed_files(self, files: list[str]) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_MANAGED_FILES_CONFIG_KEY}={','.join(files)}",
            ],
        )

    def set_converged_state(self, state: ConvergedState) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_CONVERGED_VERSION_CONFIG_KEY}={state.fingerprint.version}",
                f"{_CONVERGED_HASH_CONFIG_KEY}={state.fingerprint.config_hash}",
                f"{_CONVERGED_CONFIGURATION_CONFIG_KEY}={state.configuration}",
                f"{_CONVERGED_AT_CONFIG_KEY}={state.at.isoformat()}",
            ],
        )

    def set_project_path(self, path: Path) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_PROJECT_PATH_CONFIG_KEY}={path}",
            ],
        )

    def set_invocation_at(self, at: datetime) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{INVOCATION_AT_CONFIG_KEY}={at.isoformat()}",
            ],
        )

    def set_flavour(self, name: str, layers: list[str]) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_FLAVOUR_CONFIG_KEY}={name}",
                f"{_LAYERS_CONFIG_KEY}={','.join(layers)}",
            ],
        )

    def get_trusted_config_digest(self, tool_manager: str) -> str | None:
        result = _incus(
            ["incus", "config", "get", self.name, _trusted_config_key(tool_manager)],
            capture=True,
        )
        return result.stdout.strip() or None

    def set_trusted_config_digest(self, tool_manager: str, digest: str) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_trusted_config_key(tool_manager)}={digest}",
            ],
        )

    def set_path_prefix(self, entries: list[Path]) -> None:
        path = ":".join([*map(str, entries), _DEFAULT_PATH])
        _incus(["incus", "config", "set", self.name, f"environment.PATH={path}"])

    def get_gui_session_count(self) -> int:
        result = _incus(
            ["incus", "config", "get", self.name, _GUI_SESSIONS_CONFIG_KEY],
            capture=True,
        )
        value = result.stdout.strip()
        return int(value) if value else 0

    def set_gui_session_count(self, count: int) -> None:
        _incus(
            [
                "incus",
                "config",
                "set",
                self.name,
                f"{_GUI_SESSIONS_CONFIG_KEY}={count}",
            ],
        )

    def add_gui_device(self, mount: Mount) -> None:
        device_name = device_name_for(mount.container_path, prefix="gui")
        _add_disk_device(self.name, device_name, mount)
        self._devices_changed()

    def remove_gui_device(self, mount: Mount) -> None:
        device_name = device_name_for(mount.container_path, prefix="gui")
        _remove_device(self.name, device_name)
        self._devices_changed()

    def attach_volume(
        self,
        pool: str,
        volume: str,
        device_name: str,
        path: Path,
        initial_copy: bool = False,
    ) -> None:
        if device_name in self._device_names():
            return
        if initial_copy:
            command = [
                "incus",
                "config",
                "device",
                "add",
                self.name,
                device_name,
                "disk",
                f"pool={pool}",
                f"source={volume}",
                f"path={path}",
                "initial.copy=true",
            ]
        else:
            command = [
                "incus",
                "storage",
                "volume",
                "attach",
                pool,
                volume,
                self.name,
                device_name,
                str(path),
            ]
        _incus(command)
        self._devices_changed()

    def detach_volume(self, device_name: str) -> None:
        if device_name not in self._device_names():
            return
        _remove_device(self.name, device_name)
        self._devices_changed()

    def _volume_devices(self) -> set[str]:
        return {d for d in self._device_names() if d.startswith("volume-")}

    def converge_volumes(
        self, pool: str, volumes: list[tuple[str, Path, bool]]
    ) -> None:
        """Attach every desired volume, creating it if needed, and detach
        ask-managed volume devices that are no longer desired."""
        desired = {
            volume_device_name_for(volume, target): (volume, target, initial_copy)
            for volume, target, initial_copy in volumes
        }
        existing = self._volume_devices()
        to_remove = existing - desired.keys()
        to_add = {
            device_name: desired[device_name]
            for device_name in desired.keys() - existing
        }
        for device_name in to_remove:
            self.detach_volume(device_name)

        # Converge runs with a running container. Incus requires devices with
        # initial.copy to be added while the container is stopped.
        restart = any(initial_copy for _, _, initial_copy in to_add.values())
        if restart:
            self.stop()
        try:
            for device_name, (volume, target, initial_copy) in to_add.items():
                ensure_storage_volume(pool, volume)
                self.attach_volume(
                    pool, volume, device_name, target, initial_copy=initial_copy
                )
        finally:
            if restart:
                self.start()

    def converge(self, mounts: list[Mount]) -> None:
        desired = {device_name_for(mount.container_path): mount for mount in mounts}
        existing = self._bind_devices()
        to_remove, to_add = _diff_devices(existing, desired)

        for device_name in to_remove:
            _remove_device(self.name, device_name)

        for device_name, mount in to_add.items():
            _add_disk_device(self.name, device_name, mount)

        if to_remove or to_add:
            self._devices_changed()
