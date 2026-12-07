import io
import json
import logging
import shlex
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyinfra.api import Config as PyinfraConfig
from pyinfra.api import Inventory, State
from pyinfra.api.connect import connect_all
from pyinfra.api.exceptions import PyinfraError
from pyinfra.api.operation import add_op
from pyinfra.api.operations import run_ops
from pyinfra.api.output import set_echo
from pyinfra.context import ctx_config, ctx_host, ctx_state
from pyinfra.operations import apt, files, pacman, server, systemd

from ask import env, idle, incus
from ask.agent import AptRepository
from ask.config import ManagedFile, Services
from ask.errors import AskError
from ask.ide import Ide, JetbrainsIde, Vscode, Zed
from ask.tool_manager import config_digest
from ask.user import ResolvedUser, home_env

logger = logging.getLogger(__name__)


class ProvisioningError(AskError):
    pass


def _echo(message: object = "", *, err: bool = False, **_kwargs: Any) -> None:
    print(message, file=sys.stderr if err else sys.stdout)


set_echo(_echo)

_PACKAGE_OPERATIONS: dict[str, Callable[..., Any]] = {
    "arch": pacman.packages,
    "debian": apt.packages,
}


def _package_operation_for(distribution: str) -> Callable[..., Any]:
    try:
        return _PACKAGE_OPERATIONS[distribution]
    except KeyError:
        raise ValueError(
            f"no known package operation for distribution {distribution!r}"
        ) from None


_AUR_PREFIX = "aur:"


def split_aur_packages(packages: list[str]) -> tuple[list[str], list[str]]:
    official = [p for p in packages if not p.startswith(_AUR_PREFIX)]
    aur = [p.removeprefix(_AUR_PREFIX) for p in packages if p.startswith(_AUR_PREFIX)]
    return official, aur


_NPM_PREFIX = "npm:"
_PIPX_PREFIX = "pipx:"


def _split_prefixed(packages: list[str], prefix: str) -> tuple[list[str], list[str]]:
    rest = [p for p in packages if not p.startswith(prefix)]
    prefixed = [p.removeprefix(prefix) for p in packages if p.startswith(prefix)]
    return rest, prefixed


def split_npm_packages(packages: list[str]) -> tuple[list[str], list[str]]:
    return _split_prefixed(packages, _NPM_PREFIX)


def with_npm_prefix(packages: list[str]) -> list[str]:
    return [f"{_NPM_PREFIX}{package}" for package in packages]


def split_pipx_packages(packages: list[str]) -> tuple[list[str], list[str]]:
    return _split_prefixed(packages, _PIPX_PREFIX)


def with_pipx_prefix(packages: list[str]) -> list[str]:
    return [f"{_PIPX_PREFIX}{package}" for package in packages]


def _ancestors_under_home(path: Path, home: Path) -> list[Path]:
    if path == home or home not in path.parents:
        return []
    ancestors = []
    current = path.parent
    while current != home:
        ancestors.append(current)
        current = current.parent
    return ancestors


def _exec_taskfile(state: State, taskfile: Path) -> None:
    """Execute a pyinfra taskfile against every active host of the state."""
    logger.debug("running taskfile %s", taskfile)
    try:
        source = taskfile.read_text(encoding="utf-8")
    except OSError as error:
        raise ProvisioningError(
            f"cannot read taskfile {taskfile}: {error.strerror}"
        ) from None
    code = compile(source, str(taskfile), "exec")
    for host in state.inventory.get_active_hosts():
        with (
            ctx_state.use(state),
            ctx_config.use(state.config.copy()),
            ctx_host.use(host),
        ):
            try:
                exec(code, {"__file__": str(taskfile)})  # noqa: S102 - taskfiles are trusted user code by design
            except PyinfraError:
                raise
            except Exception as error:
                raise ProvisioningError(
                    f"taskfile {taskfile} failed: {error}"
                ) from error


@dataclass(frozen=True)
class Provisioner:
    container: incus.Container

    @contextmanager
    def session(self) -> Iterator[State]:
        logger.debug(
            "opening provisioning session for container %r", self.container.name
        )
        inventory = Inventory(([f"@incus/{self.container.name}"], {}))
        state = State(inventory, PyinfraConfig())
        state.print_output = True
        state.print_input = True
        try:
            connect_all(state)
            yield state
            run_ops(state)
        except PyinfraError as error:
            raise ProvisioningError(
                f"Provisioning container {self.container.name!r} failed: {error}"
            ) from error

    def provision_user(self, user: ResolvedUser) -> None:
        logger.debug("provisioning user %r (uid %s)", user.name, user.uid)
        with self.session() as state:
            add_op(state, server.group, group=user.group_name, gid=user.gid)
            add_op(
                state,
                server.user,
                user=user.name,
                uid=user.uid,
                group=user.group_name,
                groups=user.extra_groups,
                shell=f"/bin/{user.shell}",
                create_home=True,
            )

    def provision_packages(self, distribution: str, packages: list[str]) -> None:
        logger.debug("installing packages on %s: %s", distribution, ", ".join(packages))
        operation = _package_operation_for(distribution)
        with self.session() as state:
            add_op(state, operation, packages=packages, update=True, upgrade=True)

    def refresh_signing_keys(self, distribution: str) -> None:
        if distribution != "arch":
            # apt keys are installed per-repository with signed-by
            return
        logger.debug("refreshing the arch signing keys in %r", self.container.name)
        # refresh the sync databases so the check below sees the current
        # repository state, then ask pacman whether archlinux-keyring is
        # actually outdated: when it is current, refreshing the keys is a no-op
        self._run_keyring_command(["pacman", "-Sy", "--noconfirm"])
        check = self.container.run_command(["pacman", "-Qu", "archlinux-keyring"])
        if check.returncode != 0:
            logger.debug(
                "archlinux-keyring is up to date in %r, skipping the key refresh",
                self.container.name,
            )
            return
        # the image's keyring may not trust the key signing the new keyring
        # package; sync the master key signatures over WKD (HTTPS, unlike the
        # HKP keyservers pacman-key --refresh-keys uses, which can stall)
        # under a timeout so a blocked network fails fast instead of hanging
        # converge, then reinstall archlinux-keyring so pacman can verify it
        # before the full system upgrade runs
        for command in (
            ["timeout", "300", "archlinux-keyring-wkd-sync"],
            ["pacman", "-Sy", "--noconfirm", "archlinux-keyring"],
        ):
            self._run_keyring_command(command)

    def _run_keyring_command(self, command: list[str]) -> None:
        result = self.container.run_command(command)
        if result.returncode != 0:
            output = (result.stderr or result.stdout).strip()
            raise ProvisioningError(
                f"Refreshing the signing keys failed: "
                f"`{shlex.join(command)}` exited with status "
                f"{result.returncode}" + (f":\n{output}" if output else ".")
            )

    def share_pacman_cache(self) -> None:
        incus.ensure_storage_volume(_PACMAN_CACHE_POOL, _PACMAN_CACHE_VOLUME)
        self.container.attach_volume(
            _PACMAN_CACHE_POOL,
            _PACMAN_CACHE_VOLUME,
            _PACMAN_CACHE_DEVICE,
            _PACMAN_CACHE_DIR,
        )
        with self.session() as state:
            # keep Arch's stock world-writable mode: pacman's downloads run as
            # the unprivileged alpm user and must be able to write to the
            # shared volume
            add_op(state, files.directory, path=str(_PACMAN_CACHE_DIR), mode="1777")
            # -Sc keeps archives still in the sync repos instead of archives
            # still installed locally: this container must not delete entries
            # only another container has installed; the directive must sit in
            # [options] — appending it at the end of the file would place it
            # in the last repo section, where pacman ignores it with a warning
            add_op(
                state,
                server.shell,
                commands=[
                    "sed -i -e '/^\\[options\\]/,/^\\[/{s/^#\\?CleanMethod.*/CleanMethod = KeepCurrent/}' /etc/pacman.conf",
                    "grep -q '^CleanMethod = KeepCurrent' /etc/pacman.conf || sed -i '/^\\[options\\]/a CleanMethod = KeepCurrent' /etc/pacman.conf",
                ],
            )

    def clean_pacman_cache(self) -> None:
        # -Sc frees old versions the sync repos no longer list; archives
        # still current stay, whoever has them installed
        result = self.container.run_command(["pacman", "-Sc", "--noconfirm"])
        if result.returncode != 0:
            raise ProvisioningError(
                "Cleaning the shared pacman cache failed with exit status "
                f"{result.returncode}."
            )

    def share_apt_cache(self) -> None:
        incus.ensure_storage_volume(_APT_CACHE_POOL, _APT_CACHE_VOLUME)
        self.container.attach_volume(
            _APT_CACHE_POOL,
            _APT_CACHE_VOLUME,
            _APT_CACHE_DEVICE,
            _APT_CACHE_DIR,
        )

    def clean_apt_cache(self) -> None:
        # autoclean keeps archives still listed in the repo indexes — the
        # apt analogue of pacman's KeepCurrent — and prunes old versions,
        # which no container can still install
        result = self.container.run_command(["apt-get", "autoclean"])
        if result.returncode != 0:
            raise ProvisioningError(
                "Cleaning the shared apt cache failed with exit status "
                f"{result.returncode}."
            )

    def remove_packages(self, distribution: str, packages: list[str]) -> None:
        logger.debug("removing packages from %s: %s", distribution, ", ".join(packages))
        operation = _package_operation_for(distribution)
        with self.session() as state:
            add_op(state, operation, packages=packages, present=False)

    def provision_pi(self) -> None:
        logger.debug("installing pi in container %r", self.container.name)
        _run_checked(
            self.container, 0, 0, Path("/tmp"), ["sh", "-c", _PI_INSTALL_SCRIPT]
        )

    def provision_oh_my_pi(self) -> None:
        logger.debug("installing oh-my-pi in container %r", self.container.name)
        _run_checked(
            self.container, 0, 0, Path("/tmp"), ["sh", "-c", _OMP_INSTALL_SCRIPT]
        )

    def provision_xwayland_satellite(self) -> None:
        logger.debug(
            "installing xwayland-satellite in container %r", self.container.name
        )
        _run_checked(
            self.container,
            0,
            0,
            Path("/tmp"),
            ["sh", "-c", _SATELLITE_INSTALL_SCRIPT],
        )

    def provision_ide(self, ide: Ide) -> None:
        logger.debug("installing ide %r in container %r", ide.name, self.container.name)
        _run_checked(
            self.container, 0, 0, Path("/tmp"), ["sh", "-c", _ide_install_script(ide)]
        )

    def provision_npm_packages(self, packages: list[str]) -> None:
        if not packages:
            return
        logger.debug("installing npm packages in %r: %s", self.container.name, packages)
        _run_checked(
            self.container,
            0,
            0,
            Path("/tmp"),
            ["npm", "install", "-g", *packages],
        )

    def remove_npm_packages(self, packages: list[str]) -> None:
        if not packages:
            return
        logger.debug("removing npm packages from %r: %s", self.container.name, packages)
        _run_checked(
            self.container,
            0,
            0,
            Path("/tmp"),
            ["npm", "uninstall", "-g", *packages],
        )

    def provision_pipx_packages(self, packages: list[str]) -> None:
        for package in packages:
            logger.debug(
                "installing pipx package %r in %r", package, self.container.name
            )
            _run_checked(
                self.container,
                0,
                0,
                Path("/tmp"),
                ["pipx", "install", "--global", package],
            )

    def remove_pipx_packages(self, packages: list[str]) -> None:
        for package in packages:
            logger.debug(
                "removing pipx package %r from %r", package, self.container.name
            )
            _run_checked(
                self.container,
                0,
                0,
                Path("/tmp"),
                ["pipx", "uninstall", "--global", package],
            )

    def provision_apt_repository(self, repository: AptRepository) -> None:
        logger.debug(
            "adding apt repository %r in container %r",
            repository.filename,
            self.container.name,
        )
        with self.session() as state:
            _add_apt_repository_ops(state, repository)

    def provision_mise(self) -> None:
        logger.debug("installing mise in container %r", self.container.name)
        with self.session() as state:
            _add_apt_repository_ops(state, _MISE_APT_REPOSITORY)
            add_op(state, apt.packages, packages=["mise"], update=True)

    def provision_pi_extensions(
        self, user: ResolvedUser, extensions: list[str], binary: str = "pi"
    ) -> None:
        if not extensions:
            return
        home = Path(f"/home/{user.name}")
        for extension in extensions:
            _run_checked(
                self.container,
                user.uid,
                user.gid,
                home,
                [binary, "install", extension],
                env=home_env(user),
            )

    def remove_pi_extensions(
        self, user: ResolvedUser, extensions: list[str], binary: str = "pi"
    ) -> None:
        if not extensions:
            return
        home = Path(f"/home/{user.name}")
        for extension in extensions:
            command = (
                [
                    "omp",
                    "plugin",
                    "uninstall",
                    _omp_plugin_name(self.container, user, extension),
                ]
                if binary == "omp"
                else [binary, "remove", extension]
            )
            _run_checked(
                self.container,
                user.uid,
                user.gid,
                home,
                command,
                env=home_env(user),
            )

    def fix_bind_mount_ownership(
        self, bind_mounts: list[Path], user: ResolvedUser
    ) -> None:
        home = Path(f"/home/{user.name}")
        ancestors: set[Path] = set()
        for mount in bind_mounts:
            ancestors.update(_ancestors_under_home(mount, home))

        if not ancestors:
            return

        with self.session() as state:
            for ancestor in sorted(ancestors):
                add_op(
                    state,
                    files.directory,
                    path=str(ancestor),
                    user=user.name,
                    group=user.group_name,
                )

    def provision_services(self, services: Services, user: ResolvedUser) -> None:
        logger.debug("provisioning services: %s", services)
        with self.session() as state:
            for service, state_desired in services.system.items():
                self._add_service_op(state, service, state_desired)
            # user units are managed in the user's own systemd session, which
            # provision_user_session (linger) keeps running
            for service, state_desired in services.user.items():
                self._add_service_op(
                    state,
                    service,
                    state_desired,
                    user_mode=True,
                    user_name=user.name,
                )

    def _add_service_op(
        self, state: State, service: str, state_desired: str, **kwargs: Any
    ) -> None:
        if state_desired == "enabled":
            add_op(
                state,
                systemd.service,
                service=service,
                enabled=True,
                running=True,
                **kwargs,
            )
        elif state_desired == "disabled":
            add_op(
                state,
                systemd.service,
                service=service,
                enabled=False,
                running=False,
                **kwargs,
            )
        elif state_desired == "masked":
            add_op(
                state,
                systemd.service,
                service=service,
                masked=True,
                running=False,
                **kwargs,
            )

    def provision_instance_env(self, variables: dict[str, str]) -> None:
        logger.debug(
            "provisioning instance environment variables: %s", sorted(variables)
        )
        with self.session() as state:
            add_op(
                state,
                files.put,
                src=io.StringIO(env.profile_script(variables)),
                dest=str(env.PROFILE_PATH),
                user="root",
                group="root",
                mode="644",
            )

    def provision_user_session(self, user: ResolvedUser) -> None:
        logger.debug("enabling lingering for user %r", user.name)
        with self.session() as state:
            add_op(
                state,
                server.shell,
                commands=[f"loginctl enable-linger {shlex.quote(user.name)}"],
            )

    def provision_idle_shutdown(self, distribution: str, user: ResolvedUser) -> None:
        logger.debug("provisioning idle shutdown for user %r", user.name)
        operation = _package_operation_for(distribution)
        with self.session() as state:
            add_op(state, operation, packages=idle.WATCH_PACKAGES)
            add_op(
                state,
                files.put,
                src=io.StringIO(idle.shutdown_script(user)),
                dest=str(idle.SCRIPT_PATH),
                user="root",
                group="root",
                mode="755",
            )
            add_op(
                state,
                files.put,
                src=io.StringIO(idle.service_unit()),
                dest=str(idle.SERVICE_UNIT_PATH),
                user="root",
                group="root",
                mode="644",
            )
            add_op(
                state,
                files.put,
                src=io.StringIO(idle.timer_unit()),
                dest=str(idle.TIMER_UNIT_PATH),
                user="root",
                group="root",
                mode="644",
            )
            add_op(state, systemd.daemon_reload)
            add_op(
                state,
                systemd.service,
                service=idle.TIMER_NAME,
                enabled=True,
                running=True,
            )

    def provision_taskfiles(self, taskfiles: list[Path]) -> None:
        if not taskfiles:
            return
        logger.debug(
            "running custom taskfiles on container %r: %s",
            self.container.name,
            ", ".join(str(taskfile) for taskfile in taskfiles),
        )
        with self.session() as state:
            for taskfile in taskfiles:
                _exec_taskfile(state, taskfile)

    def provision_files(
        self, managed_files: list[ManagedFile], user: ResolvedUser
    ) -> None:
        if not managed_files:
            return
        logger.debug(
            "writing files on container %r: %s",
            self.container.name,
            ", ".join(str(file.path) for file in managed_files),
        )
        with self.session() as state:
            home = Path(f"/home/{user.name}")
            # parents of home files up to the home itself are created owned
            # by the user, so files.put (running as root) can write into them
            ancestors: set[Path] = set()
            for file in managed_files:
                ancestors.update(_ancestors_under_home(file.path, home))
            for ancestor in sorted(ancestors):
                add_op(
                    state,
                    files.directory,
                    path=str(ancestor),
                    user=user.name,
                    group=user.group_name,
                )
            for file in managed_files:
                kwargs: dict[str, Any] = {}
                if file.mode is not None:
                    # pyinfra reads an int mode as its octal digits, so pass
                    # the "0o..." string form: 0o400 must not chmod 256
                    kwargs["mode"] = f"0o{file.mode:03o}"
                if home in file.path.parents:
                    # files under the user's home belong to that user and its
                    # group unless the entry says otherwise
                    kwargs["user"] = file.user if file.user is not None else user.name
                    kwargs["group"] = (
                        file.group if file.group is not None else user.group_name
                    )
                else:
                    if file.user is not None:
                        kwargs["user"] = file.user
                    if file.group is not None:
                        kwargs["group"] = file.group
                add_op(
                    state,
                    files.put,
                    src=io.StringIO(file.content),
                    dest=str(file.path),
                    **kwargs,
                )

    def remove_files(self, paths: list[Path]) -> None:
        if not paths:
            return
        logger.debug(
            "removing files from container %r: %s",
            self.container.name,
            ", ".join(str(path) for path in paths),
        )
        with self.session() as state:
            for path in paths:
                add_op(state, files.file, path=str(path), present=False)


_OMP_RELEASE_BASE = "https://github.com/can1357/oh-my-pi/releases/latest/download"

# Debian ships no omp package, so install oh-my-pi's standalone binary,
# checksum-verified against the release.
_OMP_INSTALL_SCRIPT = f"""set -eu
command -v omp >/dev/null 2>&1 && exit 0
case "$(uname -m)" in
  x86_64) asset=omp-linux-x64 ;;
  aarch64|arm64) asset=omp-linux-arm64 ;;
  *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL "{_OMP_RELEASE_BASE}/SHA256SUMS.txt" -o "$tmp/SHA256SUMS.txt"
curl -fsSL "{_OMP_RELEASE_BASE}/$asset" -o "$tmp/$asset"
cd "$tmp"
grep -F "$asset" SHA256SUMS.txt | sha256sum -c -
install -m 0755 "$asset" /usr/local/bin/omp
"""

_JETBRAINS_RELEASES_API = (
    "https://data.services.jetbrains.com/products/releases"
    "?code={code}&latest=true&type=release"
)

_VSCODE_TARBALL_URL = "https://update.code.visualstudio.com/latest/linux-x64/stable"
_ZED_TARBALL_URL = (
    "https://github.com/zed-industries/zed/releases/latest/download"
    "/zed-linux-x86_64.tar.gz"
)


def _ide_install_script(ide: Ide) -> str:
    # Debian ships no JetBrains, VS Code, or Zed packages, so download the
    # latest release tarball and link its launcher into PATH. JetBrains
    # launchers are bin/<name>.sh (or bin/<name>); VS Code and Zed ship
    # bin/<name> directly.
    if isinstance(ide, JetbrainsIde):
        # the releases API returns JSON; extract the x86_64 tarball link
        fetch = f"""url=$(curl -fsSL "{_JETBRAINS_RELEASES_API.format(code=ide.code)}" \\
  | tr ',' '\\n' \\
  | grep -o 'https://download\\.jetbrains\\.com/[^"]*\\.tar\\.gz' \\
  | grep -v aarch64 \\
  | head -n 1)"""
    elif isinstance(ide, (Vscode, Zed)):
        # the download URL redirects directly to the tarball
        url = _VSCODE_TARBALL_URL if isinstance(ide, Vscode) else _ZED_TARBALL_URL
        fetch = f'url="{url}"'
    else:
        raise TypeError(f"no download source for ide {ide.name!r}")
    return f"""set -eu
command -v {ide.binary} >/dev/null 2>&1 && exit 0
{fetch}
test -n "$url"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL "$url" -o "$tmp/ide.tar.gz"
mkdir -p /opt
tar -xzf "$tmp/ide.tar.gz" -C /opt
launcher=$(ls /opt/*/bin/{ide.binary}.sh /opt/*/bin/{ide.binary} 2>/dev/null | head -n 1)
test -n "$launcher"
ln -sf "$launcher" /usr/local/bin/{ide.binary}
"""


_PI_RELEASE_BASE = "https://github.com/earendil-works/pi/releases/latest/download"

# Debian ships no pi package and its Node.js is too old for pi's npm package,
# so install pi's standalone binary, checksum-verified against the release.
_PI_INSTALL_SCRIPT = f"""set -eu
command -v pi >/dev/null 2>&1 && exit 0
case "$(uname -m)" in
  x86_64) asset=pi-linux-x64.tar.gz ;;
  aarch64|arm64) asset=pi-linux-arm64.tar.gz ;;
  *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL "{_PI_RELEASE_BASE}/SHA256SUMS" -o "$tmp/SHA256SUMS"
curl -fsSL "{_PI_RELEASE_BASE}/$asset" -o "$tmp/$asset"
cd "$tmp"
grep -F "$asset" SHA256SUMS | sha256sum -c -
tar -xzf "$asset"
install -m 0755 pi/pi /usr/local/bin/pi
"""


_SATELLITE_TAGS_API = "https://api.github.com/repos/Supreeeme/xwayland-satellite/tags"
_SATELLITE_BUILD_DEPS = "cargo clang libclang-dev libxcb1-dev libxcb-cursor-dev"

# Debian ships no xwayland-satellite package and its releases carry no
# binaries, so install the Xwayland runtime and build the latest release from
# source; build deps are removed afterwards so they stay out of the container.
_SATELLITE_INSTALL_SCRIPT = f"""set -eu
command -v xwayland-satellite >/dev/null 2>&1 && exit 0
tag=$(curl -fsSL "{_SATELLITE_TAGS_API}" | grep -o '"name": *"[^"]*"' | head -n 1 | cut -d'"' -f4)
test -n "$tag"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL "https://github.com/Supreeeme/xwayland-satellite/archive/$tag.tar.gz" -o "$tmp/src.tar.gz"
tar -xzf "$tmp/src.tar.gz" -C "$tmp"
cd "$tmp"/xwayland-satellite-*
apt-get update -qq
apt-get install -y -qq {_SATELLITE_BUILD_DEPS} xwayland
cargo build --release --locked
install -m 0755 target/release/xwayland-satellite /usr/local/bin/xwayland-satellite
apt-get purge -y -qq {_SATELLITE_BUILD_DEPS}
apt-get autoremove -y -qq
"""


def _add_apt_repository_ops(state: State, repository: AptRepository) -> None:
    add_op(
        state,
        files.directory,
        path=str(Path(repository.keyring_path).parent),
        user="root",
        group="root",
        mode="755",
    )
    add_op(
        state,
        files.download,
        src=repository.key_url,
        dest=repository.keyring_path,
        user="root",
        group="root",
        mode="644",
    )
    add_op(state, apt.repo, src=repository.repo, filename=repository.filename)


# Debian has no mise package; add mise's signed apt repository instead.
_MISE_APT_REPOSITORY = AptRepository(
    key_url="https://mise.jdx.dev/gpg-key.pub",
    keyring_path="/etc/apt/keyrings/mise-archive-keyring.asc",
    repo="deb [signed-by=/etc/apt/keyrings/mise-archive-keyring.asc] "
    "https://mise.jdx.dev/deb stable main",
    filename="mise",
)


def _run_checked(
    container: incus.Container,
    uid: int,
    gid: int,
    cwd: Path,
    command: list[str],
    env: dict[str, str] | None = None,
    interactive: bool = False,
) -> None:
    returncode = container.exec_command(
        uid, gid, cwd, command, env=env, interactive=interactive
    )
    if returncode != 0:
        raise ProvisioningError(
            f"`{shlex.join(command)}` failed in container "
            f"{container.name!r} with exit status {returncode}."
        )


def _omp_plugin_name(
    container: incus.Container, user: ResolvedUser, source: str
) -> str:
    # omp records installed plugins by name in ~/.omp/plugins/package.json,
    # mapping plugin name to install source; `omp plugin uninstall` wants
    # that name, not the source
    unprefixed = source.removeprefix("npm:")
    base, sep, tail = unprefixed.rpartition("@")
    # strip an explicit version, keeping the scope of a scoped name
    name = base if sep and "/" not in tail else unprefixed
    result = container.run_command(
        ["cat", str(Path(f"/home/{user.name}") / ".omp/plugins/package.json")]
    )
    try:
        dependencies = json.loads(result.stdout)["dependencies"]
        return next(
            k for k, recorded in dependencies.items() if k == name or recorded == source
        )
    except (json.JSONDecodeError, KeyError, StopIteration, TypeError):
        # shortcut: omp's plugin store is gone (fresh home) or the source is
        # a local path (linked plugins are not recorded in package.json),
        # when to upgrade: also read omp-plugins.lock.json
        return name


_AUR_BUILD_USER = "aur"
_AUR_BUILD_ID = 900
_AUR_SUDOERS_PATH = "/etc/sudoers.d/ask-aur"
_AUR_BUILD_HOME = Path(f"/home/{_AUR_BUILD_USER}")
_PARU_CACHE_DIR = _AUR_BUILD_HOME / ".cache" / "paru"
_PARU_CACHE_POOL = "default"
_PARU_CACHE_VOLUME = "ask-paru"
_PARU_CACHE_DEVICE = "paru-cache"
_PARU_BIN_REPO = "https://aur.archlinux.org/paru-bin.git"
_PARU_BIN_CLONE = _PARU_CACHE_DIR / "clone" / "paru-bin"
_PACMAN_CACHE_DIR = Path("/var/cache/pacman/pkg")
_PACMAN_CACHE_POOL = "default"
_PACMAN_CACHE_VOLUME = "ask-pacman"
_PACMAN_CACHE_DEVICE = "pacman-cache"
_APT_CACHE_DIR = Path("/var/cache/apt/archives")
_APT_CACHE_POOL = "default"
_APT_CACHE_VOLUME = "ask-apt"
_APT_CACHE_DEVICE = "apt-cache"
_AUR_SEEN_REF = "AUR_SEEN"


@dataclass(frozen=True)
class AurBuilder:
    container: incus.Container

    def provision_builder(self) -> None:
        with Provisioner(self.container).session() as state:
            add_op(
                state,
                server.group,
                group=_AUR_BUILD_USER,
                gid=_AUR_BUILD_ID,
                system=True,
            )
            add_op(
                state,
                server.user,
                user=_AUR_BUILD_USER,
                uid=_AUR_BUILD_ID,
                group=_AUR_BUILD_USER,
                system=True,
                shell="/usr/bin/nologin",
                create_home=True,
            )
            add_op(state, pacman.packages, packages=["base-devel", "git"], update=True)
            add_op(
                state,
                files.put,
                src=io.StringIO(
                    f"{_AUR_BUILD_USER} ALL=(root) NOPASSWD: /usr/bin/pacman *\n"
                ),
                dest=_AUR_SUDOERS_PATH,
                user="root",
                group="root",
                mode="440",
            )

    def share_paru_cache(self) -> None:
        incus.ensure_storage_volume(_PARU_CACHE_POOL, _PARU_CACHE_VOLUME)
        self.container.attach_volume(
            _PARU_CACHE_POOL, _PARU_CACHE_VOLUME, _PARU_CACHE_DEVICE, _PARU_CACHE_DIR
        )
        with Provisioner(self.container).session() as state:
            for directory in (_PARU_CACHE_DIR.parent, _PARU_CACHE_DIR):
                add_op(
                    state,
                    files.directory,
                    path=str(directory),
                    user=_AUR_BUILD_USER,
                    group=_AUR_BUILD_USER,
                )

    def _builder_ids(self) -> tuple[int, int]:
        uid = int(self.container.run_command(["id", "-u", _AUR_BUILD_USER]).stdout)
        gid = int(self.container.run_command(["id", "-g", _AUR_BUILD_USER]).stdout)
        return uid, gid

    def _run_as_builder(
        self,
        uid: int,
        gid: int,
        cwd: Path,
        command: list[str],
        interactive: bool = False,
    ) -> None:
        _run_checked(self.container, uid, gid, cwd, command, interactive=interactive)

    def _builder_git_ref(self, ref: str) -> str | None:
        result = self.container.run_command(
            [
                "runuser",
                "-u",
                _AUR_BUILD_USER,
                "--",
                "git",
                "-C",
                str(_PARU_BIN_CLONE),
                "rev-parse",
                "--verify",
                "--quiet",
                ref,
            ]
        )
        return result.stdout.strip() if result.returncode == 0 else None

    def _fetch_paru_bin(self, uid: int, gid: int) -> None:
        clone_exists = self.container.run_command(
            ["test", "-d", str(_PARU_BIN_CLONE / ".git")]
        ).returncode
        if clone_exists == 0:
            self._run_as_builder(
                uid, gid, _PARU_BIN_CLONE, ["git", "pull", "--ff-only"]
            )
        else:
            self._run_as_builder(
                uid,
                gid,
                _AUR_BUILD_HOME,
                ["git", "clone", _PARU_BIN_REPO, str(_PARU_BIN_CLONE)],
            )

    def _review_paru_bin(self, uid: int, gid: int) -> None:
        seen = self._builder_git_ref(_AUR_SEEN_REF)
        if seen is not None and seen == self._builder_git_ref("HEAD"):
            return

        if not sys.stdin.isatty():
            raise ProvisioningError(
                "The paru-bin PKGBUILD has not been reviewed. "
                "Run `ask converge` from a terminal to review it."
            )

        if seen is None:
            review = ["cat", "PKGBUILD"]
        else:
            review = ["git", "--no-pager", "diff", _AUR_SEEN_REF, "HEAD"]
        self._run_as_builder(uid, gid, _PARU_BIN_CLONE, review)

        answer = input("Proceed with building paru-bin from the PKGBUILD above? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            raise ProvisioningError(
                "The paru build was declined. Cannot install AUR packages."
            )
        self._run_as_builder(
            uid, gid, _PARU_BIN_CLONE, ["git", "update-ref", _AUR_SEEN_REF, "HEAD"]
        )

    def ensure_paru(self) -> None:
        already_installed = self.container.run_command(
            ["pacman", "-Qq", "paru"]
        ).returncode
        if already_installed == 0:
            return

        uid, gid = self._builder_ids()
        self._fetch_paru_bin(uid, gid)
        self._review_paru_bin(uid, gid)
        self._run_as_builder(
            uid, gid, _PARU_BIN_CLONE, ["makepkg", "-si", "--noconfirm"]
        )

    def install_packages(self, distribution: str, packages: list[str]) -> None:
        if not packages:
            return
        if distribution != "arch":
            raise ValueError(f"AUR packages are not supported on {distribution!r}")
        logger.debug("installing AUR packages: %s", ", ".join(packages))

        self.provision_builder()
        self.share_paru_cache()
        self.ensure_paru()

        uid, gid = self._builder_ids()
        self._run_as_builder(
            uid,
            gid,
            _AUR_BUILD_HOME,
            ["paru", "-S", "--needed", *packages],
            interactive=True,
        )


_MISE = "mise"


@dataclass(frozen=True)
class MiseProvisioner:
    container: incus.Container

    def trust(
        self, project_dir: Path, user: ResolvedUser, config_files: list[Path]
    ) -> None:
        digest = config_digest(project_dir, config_files)
        if self.container.get_trusted_config_digest(_MISE) == digest:
            return
        if not sys.stdin.isatty():
            raise ProvisioningError(
                "The mise config has not been reviewed. "
                "Run `ask converge` from a terminal to review it."
            )

        for config_file in config_files:
            print(f"==> {config_file} <==")
            print((project_dir / config_file).read_text())
        answer = input("Trust the mise config above and install its tools? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            raise ProvisioningError(
                "The mise config was declined. Cannot install its tools."
            )

        for config_file in config_files:
            _run_checked(
                self.container,
                user.uid,
                user.gid,
                project_dir,
                ["mise", "trust", str(project_dir / config_file)],
                env=home_env(user),
            )
        self.container.set_trusted_config_digest(_MISE, digest)

    def install(self, project_dir: Path, user: ResolvedUser) -> None:
        _run_checked(
            self.container,
            user.uid,
            user.gid,
            project_dir,
            ["mise", "install"],
            env=home_env(user),
        )
