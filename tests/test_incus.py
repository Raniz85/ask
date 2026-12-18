import json
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from ask.incus import (
    Container,
    ConvergedState,
    Fingerprint,
    IncusError,
    InstanceSnapshot,
    Mount,
    _diff_devices,
    _incus,
    device_name_for,
    ensure_storage_volume,
    image_for,
    known_distributions,
    list_asks,
    stale_packages,
    volume_device_name_for,
)


def test_image_for_known_distribution_returns_image_alias() -> None:
    # given the "arch" distribution
    # when resolving its Incus image alias
    image = image_for("arch")

    # then the known archlinux image alias is returned
    assert image == "images:archlinux/current"


def test_image_for_debian_returns_the_debian_image_alias() -> None:
    # given the "debian" distribution
    # when resolving its Incus image alias
    image = image_for("debian")

    # then the known debian image alias is returned
    assert image == "images:debian/13"


def test_known_distributions_lists_every_distribution_with_an_image() -> None:
    # given the distributions ask has Incus images for
    # when listing the known distributions
    distributions = known_distributions()

    # then every distribution with an image is listed, sorted by name
    assert distributions == ["arch", "debian"]


def test_image_for_unknown_distribution_raises() -> None:
    # given a distribution with no known Incus image alias
    # when resolving its Incus image alias
    # then a clear error is raised
    with pytest.raises(ValueError, match="nonexistent"):
        image_for("nonexistent")


def test_container_create_launches_image_with_common_config() -> None:
    # given a mocked subprocess.run and volume helpers
    with (
        patch("ask.incus.subprocess.run") as run,
        patch("ask.incus.ensure_storage_volume"),
        patch("ask.incus.Container.attach_volume"),
    ):
        # when creating a container for the "debian" distribution named "my-project"
        container = Container.create("my-project", "debian")

    # then incus is invoked to launch the matching image under that name, with
    # the common container configuration applied, and a Container for it is
    # returned
    run.assert_called_once_with(
        [
            "incus",
            "launch",
            "images:debian/13",
            "my-project",
            "--config",
            "security.nesting=true",
            "--config",
            "security.privileged=false",
            "--config",
            "user.ask.created=true",
        ],
        check=True,
    )
    assert container == Container("my-project")


def test_container_create_attaches_the_shared_pacman_cache_on_arch() -> None:
    # given mocked subprocess.run and volume helpers
    with (
        patch("ask.incus.subprocess.run") as run,
        patch("ask.incus.ensure_storage_volume") as ensure_volume,
        patch("ask.incus.Container.attach_volume") as attach_volume,
    ):
        # when creating a container for the "arch" distribution
        Container.create("my-project", "arch")

    # then the shared pacman cache volume is ensured and attached permanently,
    # at pacman's stock cache directory
    run.assert_called_once_with(
        [
            "incus",
            "launch",
            "images:archlinux/current",
            "my-project",
            "--config",
            "security.nesting=true",
            "--config",
            "security.privileged=false",
            "--config",
            "user.ask.created=true",
        ],
        check=True,
    )
    ensure_volume.assert_called_once_with("default", "ask-pacman")
    attach_volume.assert_called_once_with(
        "default", "ask-pacman", "pacman-cache", Path("/var/cache/pacman/pkg")
    )


def test_container_create_attaches_the_shared_apt_cache_on_debian() -> None:
    # given mocked subprocess.run and volume helpers
    with (
        patch("ask.incus.subprocess.run"),
        patch("ask.incus.ensure_storage_volume") as ensure_volume,
        patch("ask.incus.Container.attach_volume") as attach_volume,
    ):
        # when creating a container for the "debian" distribution
        Container.create("my-project", "debian")

    # then the shared apt archive volume is ensured and attached permanently,
    # at apt's stock archives directory
    ensure_volume.assert_called_once_with("default", "ask-apt")
    attach_volume.assert_called_once_with(
        "default", "ask-apt", "apt-cache", Path("/var/cache/apt/archives")
    )


def test_device_name_for_produces_a_stable_slug_from_the_path() -> None:
    # given a mount path
    # when deriving its device name
    # then the same path always produces the same, filesystem-path-free name,
    # prefixed "bind-" by default
    assert (
        device_name_for(Path("/home/raniz/.cache/uv")) == "bind--home-raniz--cache-uv"
    )


def test_device_name_for_uses_the_given_prefix() -> None:
    # given a mount path and a custom device-name prefix
    # when deriving its device name
    # then the slug is prefixed with the given prefix instead of "bind"
    assert (
        device_name_for(Path("/home/raniz/.wayland-socket"), prefix="gui")
        == "gui--home-raniz--wayland-socket"
    )


def _list_devices_result(
    *names: str,
    container_name: str = "my-project",
    devices: dict[str, dict[str, object]] | None = None,
) -> subprocess.CompletedProcess:
    device_map = {name: {"type": "disk"} for name in names} | (devices or {})
    return subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout=json.dumps(
            [
                {
                    "name": container_name,
                    "devices": device_map,
                }
            ]
        ),
    )


def test_diff_devices_adds_mounts_not_yet_present() -> None:
    # given no existing devices, and two desired mounts
    to_remove, to_add = _diff_devices(
        {},
        {
            "bind--project": Mount(
                host_path=Path("/project"), container_path=Path("/project")
            ),
            "bind--extra": Mount(
                host_path=Path("/extra"), container_path=Path("/extra")
            ),
        },
    )

    # then both desired devices are reported for addition, and nothing for removal
    assert to_remove == set()
    assert to_add == {
        "bind--project": Mount(
            host_path=Path("/project"), container_path=Path("/project")
        ),
        "bind--extra": Mount(host_path=Path("/extra"), container_path=Path("/extra")),
    }


def test_diff_devices_does_not_re_add_an_already_present_device() -> None:
    # given a device that already exists, matching the one desired mount
    to_remove, to_add = _diff_devices(
        {"bind--project": {"type": "disk"}},
        {
            "bind--project": Mount(
                host_path=Path("/project"), container_path=Path("/project")
            )
        },
    )

    # then nothing is reported for addition or removal
    assert to_remove == set()
    assert to_add == {}


def test_diff_devices_removes_devices_no_longer_desired() -> None:
    # given an existing device that is no longer desired
    to_remove, to_add = _diff_devices({"bind--stale": {"type": "disk"}}, {})

    # then it is reported for removal, and nothing for addition
    assert to_remove == {"bind--stale"}
    assert to_add == {}


def test_converge_adds_devices_for_mounts_not_yet_present() -> None:
    # given a container with no existing bind-mount devices, and two desired
    # mounts whose host and container paths are the same
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result()

        # when converging
        container.converge(
            [
                Mount(host_path=Path("/project"), container_path=Path("/project")),
                Mount(host_path=Path("/extra"), container_path=Path("/extra")),
            ]
        )

    # then a shifted disk device is added for each desired mount
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "bind--project",
            "disk",
            "source=/project",
            "path=/project",
            "shift=true",
        ],
        check=True,
    )
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "bind--extra",
            "disk",
            "source=/extra",
            "path=/extra",
            "shift=true",
        ],
        check=True,
    )


def test_converge_adds_a_writable_device_with_differing_host_and_container_paths() -> (
    None
):
    # given a container with no existing devices, and a desired mount whose
    # host and container paths differ (e.g. agent state shared from a
    # differently-named host user)
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result()

        # when converging
        container.converge(
            [
                Mount(
                    host_path=Path("/home/raniz/.claude.json"),
                    container_path=Path("/home/other/.claude.json"),
                )
            ]
        )

    # then a shifted, writable disk device is added, named after the
    # container path
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "bind--home-other--claude-json",
            "disk",
            "source=/home/raniz/.claude.json",
            "path=/home/other/.claude.json",
            "shift=true",
        ],
        check=True,
    )


def test_converge_adds_a_readonly_device_when_requested() -> None:
    # given a container with no existing devices, and a desired read-only
    # mount (e.g. a shell rc file)
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result()

        # when converging
        container.converge(
            [
                Mount(
                    host_path=Path("/home/raniz/.zshrc"),
                    container_path=Path("/home/other/.zshrc"),
                    readonly=True,
                )
            ]
        )

    # then a shifted, read-only disk device is added
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "bind--home-other--zshrc",
            "disk",
            "source=/home/raniz/.zshrc",
            "path=/home/other/.zshrc",
            "shift=true",
            "readonly=true",
        ],
        check=True,
    )


def test_converge_does_not_re_add_an_already_present_device() -> None:
    # given a container that already has the device for the desired mount
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("bind--project")

        # when converging on that same mount
        container.converge(
            [Mount(host_path=Path("/project"), container_path=Path("/project"))]
        )

    # then no "config device add" call is made
    add_calls = [c for c in run.call_args_list if "add" in c.args[0]]
    assert add_calls == []


def test_converge_replaces_a_readonly_device_with_a_writable_mount() -> None:
    # given an existing bind device whose JSON readonly option is a string
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result(
            devices={
                "bind--project": {"type": "disk", "readonly": "true"},
            }
        )

        # when the desired mount is writable so the agent can re-authenticate
        container.converge(
            [Mount(host_path=Path("/project"), container_path=Path("/project"))]
        )

    # then the stale read-only device is replaced by a writable one
    run.assert_any_call(
        ["incus", "config", "device", "remove", "my-project", "bind--project"],
        check=True,
    )
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "bind--project",
            "disk",
            "source=/project",
            "path=/project",
            "shift=true",
        ],
        check=True,
    )


def test_converge_replaces_a_writable_device_with_a_readonly_mount() -> None:
    # given an existing bind device whose JSON readonly option is false
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result(
            devices={
                "bind--project": {"type": "disk", "readonly": False},
            }
        )

        # when the desired mount becomes read-only
        container.converge(
            [
                Mount(
                    host_path=Path("/project"),
                    container_path=Path("/project"),
                    readonly=True,
                )
            ]
        )

    # then the writable device is replaced by a read-only one
    run.assert_any_call(
        ["incus", "config", "device", "remove", "my-project", "bind--project"],
        check=True,
    )
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "bind--project",
            "disk",
            "source=/project",
            "path=/project",
            "shift=true",
            "readonly=true",
        ],
        check=True,
    )


@pytest.mark.parametrize(
    ("recorded", "desired_readonly"),
    [(True, True), ("true", True), (False, False), ("false", False)],
)
def test_converge_leaves_a_device_with_matching_readonly_option_unchanged(
    recorded: bool | str, desired_readonly: bool
) -> None:
    # given an existing device whose boolean or string readonly value matches
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result(
            devices={
                "bind--project": {"type": "disk", "readonly": recorded},
            }
        )

        # when converging on the same mount and readonly setting
        container.converge(
            [
                Mount(
                    host_path=Path("/project"),
                    container_path=Path("/project"),
                    readonly=desired_readonly,
                )
            ]
        )

    # then the device is neither removed nor re-added
    device_changes = [
        c for c in run.call_args_list if {"add", "remove"} & set(c.args[0])
    ]
    assert device_changes == []


def test_converge_removes_bind_devices_no_longer_desired() -> None:
    # given a container with a bind-mount device for a mount that is no longer configured
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("bind--stale")

        # when converging with no desired mounts
        container.converge([])

    # then the stale device is removed
    run.assert_any_call(
        ["incus", "config", "device", "remove", "my-project", "bind--stale"], check=True
    )


def test_converge_leaves_unrelated_devices_alone() -> None:
    # given a container with devices unrelated to bind-mount management (e.g.
    # from the profile, such as "root" or "eth0")
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "eth0", "shellrc")

        # when converging with no desired mounts
        container.converge([])

    # then no "config device remove" call is made for them
    remove_calls = [c for c in run.call_args_list if "remove" in c.args[0]]
    assert remove_calls == []


def test_get_managed_packages_returns_empty_list_when_unset() -> None:
    # given a container with no previously tracked packages
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="\n"
        )

        # when reading the previously managed packages
        packages = container.get_managed_packages()

    # then there are none
    assert packages == []


def test_get_managed_packages_returns_the_tracked_packages() -> None:
    # given a container with previously tracked packages
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="zsh,python\n"
        )

        # when reading the previously managed packages
        packages = container.get_managed_packages()

    # then the tracked packages are returned
    assert packages == ["zsh", "python"]
    run.assert_called_once_with(
        ["incus", "config", "get", "my-project", "user.ask.packages"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_set_managed_packages_stores_the_given_packages() -> None:
    # given a list of packages to track
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when storing them as managed
        container.set_managed_packages(["zsh", "python"])

    # then they are stored, comma-separated, under the custom config key
    run.assert_called_once_with(
        ["incus", "config", "set", "my-project", "user.ask.packages=zsh,python"],
        check=True,
    )


def test_set_managed_packages_stores_an_empty_value_for_no_packages() -> None:
    # given no packages to track
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when storing them as managed
        container.set_managed_packages([])

    # then the custom config key is cleared
    run.assert_called_once_with(
        ["incus", "config", "set", "my-project", "user.ask.packages="],
        check=True,
    )


def test_get_managed_extensions_returns_empty_list_when_unset() -> None:
    # given a container with no previously tracked extensions
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="\n"
        )

        # when reading the previously managed extensions
        extensions = container.get_managed_extensions()

    # then there are none
    assert extensions == []


def test_get_managed_extensions_returns_the_tracked_extensions() -> None:
    # given a container with previously tracked extensions
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="pi:@foo/bar,oh-my-pi:npm:@baz/qux\n"
        )

        # when reading the previously managed extensions
        extensions = container.get_managed_extensions()

    # then the tracked extensions are returned
    assert extensions == ["pi:@foo/bar", "oh-my-pi:npm:@baz/qux"]
    run.assert_called_once_with(
        ["incus", "config", "get", "my-project", "user.ask.extensions"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_set_managed_extensions_stores_the_given_extensions() -> None:
    # given a list of extensions to track
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when storing them as managed
        container.set_managed_extensions(["pi:@foo/bar"])

    # then they are stored, comma-separated, under the custom config key
    run.assert_called_once_with(
        ["incus", "config", "set", "my-project", "user.ask.extensions=pi:@foo/bar"],
        check=True,
    )


def test_set_managed_extensions_stores_an_empty_value_for_no_extensions() -> None:
    # given no extensions to track
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when storing them as managed
        container.set_managed_extensions([])

    # then the custom config key is cleared
    run.assert_called_once_with(
        ["incus", "config", "set", "my-project", "user.ask.extensions="],
        check=True,
    )


def test_get_managed_files_returns_empty_list_when_unset() -> None:
    # given a container with no previously tracked files
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="\n"
        )

        # when reading the previously managed files
        files = container.get_managed_files()

    # then there are none
    assert files == []


def test_get_managed_files_returns_the_tracked_files() -> None:
    # given a container with previously tracked files
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="/etc/motd,/home/raniz/.profile\n"
        )

        # when reading the previously managed files
        files = container.get_managed_files()

    # then the tracked paths are returned
    assert files == ["/etc/motd", "/home/raniz/.profile"]
    run.assert_called_once_with(
        ["incus", "config", "get", "my-project", "user.ask.files"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_set_managed_files_stores_the_given_files() -> None:
    # given a list of file paths to track
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when storing them as managed
        container.set_managed_files(["/etc/motd", "/home/raniz/.profile"])

    # then they are stored, comma-separated, under the custom config key
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "set",
            "my-project",
            "user.ask.files=/etc/motd,/home/raniz/.profile",
        ],
        check=True,
    )


def test_set_managed_files_stores_an_empty_value_for_no_files() -> None:
    # given no files to track
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when storing them as managed
        container.set_managed_files([])

    # then the custom config key is cleared
    run.assert_called_once_with(
        ["incus", "config", "set", "my-project", "user.ask.files="],
        check=True,
    )


def test_add_gui_device_adds_a_shifted_disk_device_with_the_gui_prefix() -> None:
    # given a container and a gui mount
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when adding the gui device
        container.add_gui_device(
            Mount(
                host_path=Path("/run/user/1000/wayland-0"),
                container_path=Path("/home/raniz/.wayland-socket"),
            )
        )

    # then a shifted disk device is added, named with the "gui-" prefix
    # rather than "bind-"
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "gui--home-raniz--wayland-socket",
            "disk",
            "source=/run/user/1000/wayland-0",
            "path=/home/raniz/.wayland-socket",
            "shift=true",
        ],
        check=True,
    )


def test_remove_gui_device_removes_the_gui_prefixed_device() -> None:
    # given a container and the gui mount it currently has attached
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when removing the gui device
        container.remove_gui_device(
            Mount(
                host_path=Path("/run/user/1000/wayland-0"),
                container_path=Path("/home/raniz/.wayland-socket"),
            )
        )

    # then the "gui-" prefixed device is removed
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "device",
            "remove",
            "my-project",
            "gui--home-raniz--wayland-socket",
        ],
        check=True,
    )


def test_converge_leaves_a_gui_device_alone() -> None:
    # given a container with a gui-prefixed device attached (from an active
    # --gui session), and no bind mounts desired
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("gui--home-raniz--wayland-socket")

        # when converging
        container.converge([])

    # then the gui device is left alone - converge's bind-mount
    # reconciliation only ever sees "bind-" prefixed devices
    remove_calls = [c for c in run.call_args_list if "remove" in c.args[0]]
    assert remove_calls == []


def _instances_result(*instances: dict) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=[], returncode=0, stdout=json.dumps(list(instances))
    )


def test_snapshot_lists_the_container_in_a_single_call() -> None:
    # given a container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _instances_result()

        # when taking a snapshot of it
        container.snapshot()

    # then instances matching its name are listed, in the current project and
    # with their configuration, in one call
    run.assert_called_once_with(
        ["incus", "list", "my-project", "--format", "json"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_snapshot_returns_none_for_a_container_that_does_not_exist() -> None:
    # given only a container whose name merely starts with the project's name
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _instances_result(
            {"name": "my-project-2", "status": "Running", "config": {}}
        )

        # when taking a snapshot of the project's container
        snapshot = container.snapshot()

    # then there is none
    assert snapshot is None


def test_snapshot_returns_the_status_and_config_of_the_named_container() -> None:
    # given the project's container among other containers
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _instances_result(
            {"name": "other", "status": "Running", "config": {"a": "b"}},
            {
                "name": "my-project",
                "status": "Stopped",
                "config": {"user.ask.packages": "zsh"},
            },
        )

        # when taking a snapshot of the project's container
        snapshot = container.snapshot()

    # then its own status and config are captured
    assert snapshot == InstanceSnapshot(
        status="Stopped", config={"user.ask.packages": "zsh"}
    )


def test_snapshot_is_running_for_a_running_container() -> None:
    # given a snapshot of a running container
    snapshot = InstanceSnapshot(status="Running", config={})

    # when checking whether it is running
    running = snapshot.is_running()

    # then it is
    assert running is True


def test_snapshot_is_not_running_for_a_stopped_container() -> None:
    # given a snapshot of a stopped container
    snapshot = InstanceSnapshot(status="Stopped", config={})

    # when checking whether it is running
    running = snapshot.is_running()

    # then it is not
    assert running is False


def test_converged_fingerprint_is_none_when_never_converged() -> None:
    # given a snapshot of a container without any recorded convergence
    snapshot = InstanceSnapshot(status="Running", config={})

    # when reading the fingerprint of the last convergence
    fingerprint = snapshot.converged_fingerprint()

    # then there is none
    assert fingerprint is None


def test_converged_fingerprint_is_none_when_partially_recorded() -> None:
    # given a snapshot with only the version of the last convergence recorded
    snapshot = InstanceSnapshot(
        status="Running", config={"user.ask.converged.version": "0.1.0"}
    )

    # when reading the fingerprint of the last convergence
    fingerprint = snapshot.converged_fingerprint()

    # then there is none
    assert fingerprint is None


def test_converged_fingerprint_is_the_recorded_version_and_hash() -> None:
    # given a snapshot with a recorded convergence
    snapshot = InstanceSnapshot(
        status="Running",
        config={
            "user.ask.converged.version": "0.1.0",
            "user.ask.converged.hash": "abc123",
        },
    )

    # when reading the fingerprint of the last convergence
    fingerprint = snapshot.converged_fingerprint()

    # then the recorded version and hash are returned
    assert fingerprint == Fingerprint(version="0.1.0", config_hash="abc123")


def test_converged_at_is_none_when_never_recorded() -> None:
    # given a snapshot of a container without a recorded convergence time
    snapshot = InstanceSnapshot(status="Running", config={})

    # when reading the time of the last convergence
    converged_at = snapshot.converged_at()

    # then there is none
    assert converged_at is None


def test_converged_at_is_none_when_not_a_timestamp() -> None:
    # given a snapshot with an unreadable convergence time
    snapshot = InstanceSnapshot(
        status="Running", config={"user.ask.converged.at": "not a timestamp"}
    )

    # when reading the time of the last convergence
    converged_at = snapshot.converged_at()

    # then there is none
    assert converged_at is None


def test_converged_at_is_the_recorded_time() -> None:
    # given a snapshot with a recorded convergence time
    recorded = datetime(2026, 11, 9, 12, 30, tzinfo=UTC)
    snapshot = InstanceSnapshot(
        status="Running",
        config={"user.ask.converged.at": recorded.isoformat()},
    )

    # when reading the time of the last convergence
    converged_at = snapshot.converged_at()

    # then the recorded time is returned
    assert converged_at == recorded


def test_set_converged_state_stores_every_part_of_the_state_at_once() -> None:
    # given the state of a convergence
    container = Container("my-project")
    state = ConvergedState(
        fingerprint=Fingerprint(version="0.1.0", config_hash="abc123"),
        configuration='{"distribution":"arch"}',
        at=datetime(2026, 11, 9, 12, 30, tzinfo=UTC),
    )
    with patch("ask.incus.subprocess.run") as run:
        # when storing it
        container.set_converged_state(state)

    # then every part is stored under its own config key in a single call
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "set",
            "my-project",
            "user.ask.converged.version=0.1.0",
            "user.ask.converged.hash=abc123",
            'user.ask.converged.configuration={"distribution":"arch"}',
            "user.ask.converged.at=2026-11-09T12:30:00+00:00",
        ],
        check=True,
    )


def test_get_gui_session_count_returns_zero_when_unset() -> None:
    # given a container with no previously tracked gui session count
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="\n"
        )

        # when reading the gui session count
        count = container.get_gui_session_count()

    # then it is zero
    assert count == 0


def test_get_gui_session_count_returns_the_tracked_count() -> None:
    # given a container with a previously tracked gui session count
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="2\n"
        )

        # when reading the gui session count
        count = container.get_gui_session_count()

    # then the tracked count is returned
    assert count == 2
    run.assert_called_once_with(
        ["incus", "config", "get", "my-project", "user.ask.gui_sessions"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_set_gui_session_count_stores_the_given_count() -> None:
    # given a gui session count to track
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when storing it
        container.set_gui_session_count(1)

    # then it is stored under the custom config key
    run.assert_called_once_with(
        ["incus", "config", "set", "my-project", "user.ask.gui_sessions=1"],
        check=True,
    )


def test_exec_command_runs_the_command_as_the_given_user_and_cwd() -> None:
    # given a command to run inside the container, as a specific uid/gid and
    # working directory
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)

        # when executing it
        container.exec_command(1000, 1000, Path("/home/raniz/src/ask"), ["ls", "-la"])

    # then incus exec is invoked targeting that user, group and working
    # directory, with the command passed through after "--"
    run.assert_called_once_with(
        [
            "incus",
            "exec",
            "my-project",
            "--user",
            "1000",
            "--group",
            "1000",
            "--cwd",
            "/home/raniz/src/ask",
            "--",
            "ls",
            "-la",
        ],
        check=False,
    )


def test_exec_command_passes_extra_environment_variables() -> None:
    # given a command to run inside the container, with extra environment
    # variables to set for it
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)

        # when executing it
        container.exec_command(
            1000,
            1000,
            Path("/project"),
            ["ls"],
            env={"SSH_TTY": "/dev/pts/0", "SSH_CLIENT": "127.0.0.1 1 22"},
        )

    # then each variable is passed to incus exec as a "--env" flag, before
    # the "--" separating the command
    run.assert_called_once_with(
        [
            "incus",
            "exec",
            "my-project",
            "--user",
            "1000",
            "--group",
            "1000",
            "--cwd",
            "/project",
            "--env",
            "SSH_TTY=/dev/pts/0",
            "--env",
            "SSH_CLIENT=127.0.0.1 1 22",
            "--",
            "ls",
        ],
        check=False,
    )


def test_exec_command_does_not_capture_or_check_the_result() -> None:
    # given a command to run inside the container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)

        # when executing it
        container.exec_command(1000, 1000, Path("/project"), ["true"])

    # then stdio is left to inherit the caller's (no output capturing), and
    # a non-zero exit is not treated as an error (no check=True)
    _, kwargs = run.call_args
    assert (
        kwargs["check"] is False
    )  # Explicitly document that exec_command does not raise on non-zero exit codes
    assert "capture_output" not in kwargs
    assert "stdout" not in kwargs
    assert "stderr" not in kwargs
    assert "stdin" not in kwargs


def test_exec_command_disables_stdin_when_not_interactive() -> None:
    # given a non-interactive command to run inside the container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=0)

        # when executing it
        container.exec_command(
            1000, 1000, Path("/project"), ["true"], interactive=False
        )

    # then incus does not forward the caller's stdin to it
    assert "--disable-stdin" in run.call_args.args[0]


def test_exec_command_returns_the_commands_exit_code() -> None:
    # given a command that exits non-zero inside the container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(args=[], returncode=7)

        # when executing it
        returncode = container.exec_command(1000, 1000, Path("/project"), ["false"])

    # then the command's exit code is returned, without raising
    assert returncode == 7


def test_capture_command_binds_identity_cwd_and_environment() -> None:
    # given a command to discover recipes as a specific user in a child cwd
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="build\n", stderr=""
        )

        # when capturing its output
        result = container.capture_command(
            1000,
            2000,
            Path("/project/child"),
            ["just", "--summary"],
            env={"LANG": "C.UTF-8"},
        )

    # then incus exec uses the same identity binding without inherited stdio
    run.assert_called_once_with(
        [
            "incus",
            "exec",
            "my-project",
            "--user",
            "1000",
            "--group",
            "2000",
            "--cwd",
            "/project/child",
            "--env",
            "LANG=C.UTF-8",
            "--disable-stdin",
            "--",
            "just",
            "--summary",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.stdout == "build\n"


def test_capture_command_returns_a_guest_failure_status() -> None:
    # given a guest discovery command that exits with its own status
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="no justfile"
        )

        # when capturing the result
        result = container.capture_command(1000, 1000, Path("/project"), ["just"])

    # then the guest status is returned for the runner to interpret
    assert result.returncode == 1


def test_capture_command_raises_for_an_infrastructure_failure() -> None:
    # given an Incus exec failure without a guest command exit status
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=255, stdout="", stderr="daemon disconnected"
        )

        # when capturing the result
        with pytest.raises(IncusError, match="daemon disconnected"):
            container.capture_command(1000, 1000, Path("/project"), ["just"])


def test_start_starts_the_named_container() -> None:
    # given a container to start
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when starting it
        container.start()

    # then incus is invoked to start the named container
    run.assert_called_once_with(["incus", "start", "my-project"], check=True)


def test_restart_restarts_the_named_container() -> None:
    # given a container to restart
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when restarting it
        container.restart()

    # then incus is invoked to restart the named container
    run.assert_called_once_with(["incus", "restart", "my-project"], check=True)


def test_stop_stops_the_named_container() -> None:
    # given a container to stop
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when stopping it
        container.stop()

    # then incus is invoked to stop the named container
    run.assert_called_once_with(["incus", "stop", "my-project"], check=True)


def test_delete_deletes_the_named_container() -> None:
    # given a container to delete
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when deleting it
        container.delete()

    # then incus is invoked to delete the named container
    run.assert_called_once_with(["incus", "delete", "my-project"], check=True)


def test_stale_packages_returns_managed_packages_no_longer_desired() -> None:
    # given a set of previously managed packages, some no longer desired
    # when computing which are stale
    stale = stale_packages(["project-pkg", "bash", "old-pkg"], ["project-pkg", "bash"])

    # then the undesired ones are returned
    assert stale == ["old-pkg"]


def test_stale_packages_returns_nothing_when_all_are_still_desired() -> None:
    # given a set of previously managed packages that are all still desired
    # when computing which are stale
    stale = stale_packages(["project-pkg", "bash"], ["project-pkg", "bash"])

    # then nothing is stale
    assert stale == []


def test_stale_packages_returns_everything_when_none_are_still_desired() -> None:
    # given a set of previously managed packages, none of which are desired
    # anymore
    # when computing which are stale
    stale = stale_packages(["old-pkg", "other-old-pkg"], [])

    # then all of them are stale, sorted
    assert stale == ["old-pkg", "other-old-pkg"]


def test_stale_packages_returns_nothing_for_empty_inputs() -> None:
    # given no previously managed packages and nothing desired
    # when computing which are stale
    stale = stale_packages([], [])

    # then nothing is stale
    assert stale == []


def test_run_command_runs_the_given_command_capturing_output() -> None:
    # given a command to run inside the container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="hello\n", stderr=""
        )

        # when running it
        result = container.run_command(["pacman", "-Qq", "paru"])

    # then incus exec is invoked with the command, capturing output and
    # disabling stdin rather than inheriting the caller's stdio
    run.assert_called_once_with(
        [
            "incus",
            "exec",
            "my-project",
            "--disable-stdin",
            "--",
            "pacman",
            "-Qq",
            "paru",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.stdout == "hello\n"


def test_start_user_manager_starts_the_users_systemd_manager() -> None:
    # given a container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )

        # when starting the systemd manager of the user with uid 1000
        container.start_user_manager(1000)

    # then its unit is started as root, without the caller's stdin, waiting
    # until it is up
    run.assert_called_once_with(
        [
            "incus",
            "exec",
            "my-project",
            "--disable-stdin",
            "--",
            "systemctl",
            "start",
            "user@1000.service",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_start_user_manager_reports_a_failure_to_start() -> None:
    # given a container whose user manager fails to start
    container = Container("my-project")
    with (
        patch(
            "ask.incus.subprocess.run",
            side_effect=subprocess.CalledProcessError(
                1, ["incus"], stderr="Job for user@1000.service failed."
            ),
        ),
        pytest.raises(IncusError) as error,
    ):
        # when starting it
        container.start_user_manager(1000)

    # then the failure is reported with what systemctl said
    assert "Job for user@1000.service failed." in str(error.value)


def test_run_command_does_not_raise_on_a_non_zero_exit() -> None:
    # given a command that exits non-zero inside the container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr=""
        )

        # when running it
        result = container.run_command(["pacman", "-Qq", "missing"])

    # then the non-zero exit is returned rather than raised
    assert result.returncode == 1


def test_is_installed_checks_the_binary_on_the_containers_path() -> None:
    # given a container's PATH check that succeeds
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="/usr/bin/claude\n", stderr=""
        )

        # when checking whether a binary is installed
        installed = container.is_installed("claude")

    # then the check runs `command -v` inside the container without stdin
    assert installed is True
    run.assert_called_once_with(
        [
            "incus",
            "exec",
            "my-project",
            "--disable-stdin",
            "--",
            "sh",
            "-c",
            "command -v claude",
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_is_installed_reports_a_missing_binary() -> None:
    # given a container where the binary is not on PATH
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr=""
        )

        # when checking whether the binary is installed
        installed = container.is_installed("claude")

    # then it reports the binary as missing
    assert installed is False


def test_incus_commands_report_a_missing_incus_binary() -> None:
    # given a system without the incus command
    container = Container("my-project")
    with (
        patch("ask.incus.subprocess.run", side_effect=FileNotFoundError("incus")),
        pytest.raises(IncusError) as error,
    ):
        # when running an incus command
        container.start()

    # then the error says incus could not be found
    assert str(error.value) == (
        "The incus command was not found. Is Incus installed and on PATH?"
    )


def test_failing_incus_commands_report_the_command_and_exit_status() -> None:
    # given an incus command that fails, with its output shown on the terminal
    container = Container("my-project")
    failure = subprocess.CalledProcessError(1, ["incus", "start", "my-project"])
    with (
        patch("ask.incus.subprocess.run", side_effect=failure),
        pytest.raises(IncusError) as error,
    ):
        # when running it
        container.start()

    # then the error names the command and its exit status
    assert str(error.value) == "`incus start my-project` failed with exit status 1."


def test_failing_captured_incus_commands_include_the_captured_error_output() -> None:
    # given an incus command whose output is captured that fails
    container = Container("my-project")
    failure = subprocess.CalledProcessError(
        1,
        ["incus", "config", "get", "my-project", "user.ask.packages"],
        stderr="Error: Instance not found\n",
    )
    with (
        patch("ask.incus.subprocess.run", side_effect=failure),
        pytest.raises(IncusError) as error,
    ):
        # when running it
        container.get_managed_packages()

    # then the error names the command and its exit status, followed by what
    # incus printed on stderr
    assert str(error.value) == (
        "`incus config get my-project user.ask.packages` failed with exit status 1"
        ": Error: Instance not found"
    )


def _list_volumes_result(*names: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=[], returncode=0, stdout="".join(f"{n}\n" for n in names)
    )


def test_ensure_storage_volume_creates_a_missing_custom_volume() -> None:
    # given a storage pool without the named custom volume
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_volumes_result("other-volume")

        # when ensuring the volume exists
        ensure_storage_volume("default", "ask-paru")

    # then the custom volumes in the pool are listed, and the volume is created
    assert [c.args[0] for c in run.call_args_list] == [
        [
            "incus",
            "storage",
            "volume",
            "list",
            "default",
            "type=custom",
            "--format",
            "csv",
            "--columns",
            "n",
        ],
        ["incus", "storage", "volume", "create", "default", "ask-paru"],
    ]


def test_ensure_storage_volume_does_not_recreate_an_existing_volume() -> None:
    # given a storage pool that already has the named custom volume
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_volumes_result("ask-paru")

        # when ensuring the volume exists
        ensure_storage_volume("default", "ask-paru")

    # then no "storage volume create" call is made
    create_calls = [c for c in run.call_args_list if "create" in c.args[0]]
    assert create_calls == []


def test_attach_volume_attaches_the_volume_under_the_given_device_name() -> None:
    # given a container without the volume's device
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "eth0")

        # when attaching a custom volume at a path
        container.attach_volume(
            "default", "ask-paru", "paru-cache", Path("/home/aur/.cache/paru")
        )

    # then the volume is attached at that path under the given device name
    run.assert_called_with(
        [
            "incus",
            "storage",
            "volume",
            "attach",
            "default",
            "ask-paru",
            "my-project",
            "paru-cache",
            "/home/aur/.cache/paru",
        ],
        check=True,
    )


def test_attach_volume_does_not_reattach_an_already_attached_volume() -> None:
    # given a container that already has the volume's device
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "paru-cache")

        # when attaching the custom volume again
        container.attach_volume(
            "default", "ask-paru", "paru-cache", Path("/home/aur/.cache/paru")
        )

    # then no "storage volume attach" call is made
    attach_calls = [c for c in run.call_args_list if "attach" in c.args[0]]
    assert attach_calls == []


def test_device_names_are_read_from_the_instance_json_listing() -> None:
    # given a container whose devices are listed in the JSON instance
    # listing ("incus config device list" renders a table on recent Incus
    # versions, so its default output cannot be parsed as bare names)
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "pacman-cache")

        # when listing the container's device names
        names = container._device_names()

    # then they come from the "devices" map of `incus list --format json`
    assert names == {"root", "pacman-cache"}
    run.assert_any_call(
        ["incus", "list", "my-project", "--format", "json"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_device_names_are_empty_when_the_container_is_not_listed() -> None:
    # given no instance in the JSON listing (e.g. the container was deleted)
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="[]"
        )

        # when listing the container's device names
        names = container._device_names()

    # then there are none
    assert names == set()


def test_device_names_are_listed_once_until_the_containers_devices_change() -> None:
    # given a container whose device names are read twice
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root")

        assert container._device_names() == {"root"}
        assert container._device_names() == {"root"}

        # then the JSON listing was fetched only once
        list_calls = [c for c in run.call_args_list if "list" in c.args[0]]
        assert len(list_calls) == 1

        # when a volume is attached and the listing now includes its device
        run.return_value = _list_devices_result("root", "pacman-cache")
        container.attach_volume(
            "default", "ask-pacman", "pacman-cache", Path("/var/cache/pacman/pkg")
        )

        # then the device names are re-fetched after the change
        assert container._device_names() == {"root", "pacman-cache"}
        list_calls = [c for c in run.call_args_list if "list" in c.args[0]]
        assert len(list_calls) == 2


def test_converge_refreshes_the_device_listing_after_changing_devices() -> None:
    # given a container converged with a new bind mount
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result()
        container.converge(
            [Mount(host_path=Path("/project"), container_path=Path("/project"))]
        )

        # when the device listing is read again after the listing grew
        run.return_value = _list_devices_result("bind--project")
        assert container._device_names() == {"bind--project"}

    # then the listing was re-fetched once for the post-converge read
    list_calls = [c for c in run.call_args_list if "list" in c.args[0]]
    assert len(list_calls) == 2


def test_get_trusted_config_digest_returns_none_when_unset() -> None:
    # given a container on which no mise config was ever trusted
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="\n"
        )

        # when reading the trusted mise config digest
        digest = container.get_trusted_config_digest("mise")

    # then there is none
    assert digest is None


def test_get_trusted_config_digest_returns_the_recorded_digest() -> None:
    # given a container on which a mise config was trusted
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="abc123\n"
        )

        # when reading the trusted mise config digest
        digest = container.get_trusted_config_digest("mise")

    # then the recorded digest is read from the tool manager's config key
    assert digest == "abc123"
    run.assert_called_once_with(
        ["incus", "config", "get", "my-project", "user.ask.mise.trusted"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_set_trusted_config_digest_stores_the_digest() -> None:
    # given a digest of trusted mise config files
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when recording it
        container.set_trusted_config_digest("mise", "abc123")

    # then it is stored under the tool manager's config key
    run.assert_called_once_with(
        ["incus", "config", "set", "my-project", "user.ask.mise.trusted=abc123"],
        check=True,
    )


def test_set_path_prefix_puts_the_entries_before_the_default_path() -> None:
    # given directories to put on the PATH of commands run in the container
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when setting them as the PATH prefix
        container.set_path_prefix([Path("/home/raniz/.local/share/mise/shims")])

    # then the container's PATH is those directories followed by incus' default
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "set",
            "my-project",
            "environment.PATH=/home/raniz/.local/share/mise/shims:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        ],
        check=True,
    )


def test_set_path_prefix_restores_the_default_path_without_entries() -> None:
    # given no directories to put on the PATH
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when setting them as the PATH prefix
        container.set_path_prefix([])

    # then the container's PATH is incus' default
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "set",
            "my-project",
            "environment.PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        ],
        check=True,
    )


def test_set_invocation_at_stores_the_timestamp_under_a_user_key() -> None:
    # given a container and a point in time
    container = Container("my-project")
    at = datetime(2026, 11, 9, 12, 30, tzinfo=UTC)
    with patch("ask.incus.subprocess.run") as run:
        # when recording an invocation at that time
        container.set_invocation_at(at)

    # then the timestamp is stored as ISO 8601 under a user.* config key,
    # like the other Ask metadata on the container
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "set",
            "my-project",
            "user.ask.invocation.at=2026-11-09T12:30:00+00:00",
        ],
        check=True,
    )


def test_incus_logs_each_executed_command_at_debug_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # given a mocked subprocess.run
    with (
        patch("ask.incus.subprocess.run"),
        caplog.at_level(logging.DEBUG, logger="ask.incus"),
    ):
        # when an incus command is executed
        _incus(["incus", "list", "my-project", "--format", "json"], capture=True)

    # then the full command line is logged at debug level
    assert "incus list my-project --format json" in caplog.text


def test_exec_command_logs_the_executed_command_at_debug_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # given a mocked subprocess.run and a container
    container = Container("my-project")
    with (
        patch("ask.incus.subprocess.run") as run,
        caplog.at_level(logging.DEBUG, logger="ask.incus"),
    ):
        run.return_value.returncode = 0
        # when executing a command in the container
        container.exec_command(1000, 1000, Path("/project"), ["make", "test"])

    # then the full incus exec command line is logged at debug level
    assert "incus exec my-project" in caplog.text
    assert "make test" in caplog.text


def test_run_command_logs_the_executed_command_at_debug_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # given a mocked subprocess.run and a container
    container = Container("my-project")
    with (
        patch("ask.incus.subprocess.run"),
        caplog.at_level(logging.DEBUG, logger="ask.incus"),
    ):
        # when running a command in the container
        container.run_command(["id", "-u"])

    # then the full incus exec command line is logged at debug level
    assert "incus exec my-project" in caplog.text
    assert "id -u" in caplog.text


def test_rename_renames_the_named_container() -> None:
    # given a container to rename
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        # when renaming it
        container.rename("renamed-project")

    # then incus is invoked to rename the container
    run.assert_called_once_with(
        ["incus", "rename", "my-project", "renamed-project"], check=True
    )


def test_move_bind_mount_replaces_the_device_for_the_old_path_with_one_for_the_new(
    tmp_path: Path,
) -> None:
    # given a container with a bind-mount device for the old project path
    old_path = tmp_path / "old-project"
    new_path = tmp_path / "new-project"
    container = Container("new-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result(
            device_name_for(old_path), container_name="new-project"
        )

        # when moving the bind mount to the new path
        container.move_bind_mount(old_path, new_path)

    # then the old device is removed and a shifted disk device is added for the
    # new path, mounted at the same path inside the container
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "remove",
            "new-project",
            device_name_for(old_path),
        ],
        check=True,
    )
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "new-project",
            device_name_for(new_path),
            "disk",
            f"source={new_path}",
            f"path={new_path}",
            "shift=true",
        ],
        check=True,
    )


def test_move_bind_mount_adds_the_device_when_the_old_one_is_absent(
    tmp_path: Path,
) -> None:
    # given a container without a bind-mount device for the old path
    old_path = tmp_path / "old-project"
    new_path = tmp_path / "new-project"
    container = Container("new-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result(container_name="new-project")

        # when moving the bind mount to the new path
        container.move_bind_mount(old_path, new_path)

    # then no device is removed, only the new device is added
    remove_calls = [c for c in run.call_args_list if "remove" in c.args[0]]
    assert remove_calls == []
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "new-project",
            device_name_for(new_path),
            "disk",
            f"source={new_path}",
            f"path={new_path}",
            "shift=true",
        ],
        check=True,
    )


def test_list_asks_returns_only_containers_marked_as_asks() -> None:
    # given several incus containers, only some of them created by ask
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _instances_result(
            {
                "name": "my-project",
                "status": "Running",
                "config": {"user.ask.converged.at": "2026-11-26T10:00:00+00:00"},
            },
            {"name": "unrelated", "status": "Stopped", "config": {}},
            {
                "name": "other-project",
                "status": "Stopped",
                "config": {"user.ask.packages": "git"},
            },
        )

        # when listing the known asks
        asks = list_asks()

    # then only the ask-created containers are returned, with status and config
    run.assert_called_once_with(
        ["incus", "list", "--format", "json"],
        check=True,
        capture_output=True,
        text=True,
    )
    names = [name for name, _ in asks]
    assert names == ["my-project", "other-project"]
    assert asks[0] == (
        "my-project",
        InstanceSnapshot(
            status="Running",
            config={"user.ask.converged.at": "2026-11-26T10:00:00+00:00"},
        ),
    )
    assert asks[1] == (
        "other-project",
        InstanceSnapshot(status="Stopped", config={"user.ask.packages": "git"}),
    )


def test_list_asks_returns_nothing_when_no_container_is_an_ask() -> None:
    # given incus containers none of them created by ask
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _instances_result(
            {"name": "unrelated", "status": "Running", "config": {}},
        )

        # when listing the known asks
        asks = list_asks()

    # then there are none
    assert asks == []


def test_list_asks_captures_the_creation_time_of_each_ask() -> None:
    # given an ask container with a recorded creation time
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _instances_result(
            {
                "name": "my-project",
                "status": "Running",
                "config": {"user.ask.created": "true"},
                "created_at": "2026-11-20T08:30:00.123456789+00:00",
            },
        )

        # when listing the known asks
        asks = list_asks()

    # then the creation time is captured on the snapshot
    assert asks[0][1].created_at == "2026-11-20T08:30:00.123456789+00:00"


def test_snapshot_captures_the_creation_time() -> None:
    # given a container with a recorded creation time
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _instances_result(
            {
                "name": "my-project",
                "status": "Stopped",
                "config": {},
                "created_at": "2026-11-20T08:30:00+00:00",
            },
        )

        # when taking a snapshot of it
        snapshot = container.snapshot()

    # then the creation time is captured too
    assert snapshot is not None
    assert snapshot.created_at == "2026-11-20T08:30:00+00:00"


def test_set_project_path_stores_the_path_under_a_user_key() -> None:
    # given a container and the project directory it belongs to
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )

        # when recording the project path
        container.set_project_path(Path("/home/raniz/src/my-project"))

    # then it is stored as container config under an ask key
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "set",
            "my-project",
            "user.ask.project=/home/raniz/src/my-project",
        ],
        check=True,
    )


def test_project_path_reads_the_recorded_path() -> None:
    # given a snapshot with a recorded project path
    snapshot = InstanceSnapshot(
        status="Running", config={"user.ask.project": "/home/raniz/src/my-project"}
    )

    # then the project path is read from the config
    assert snapshot.project_path() == Path("/home/raniz/src/my-project")


def test_project_path_is_none_when_never_recorded() -> None:
    # given a snapshot without any recorded project path
    snapshot = InstanceSnapshot(status="Running", config={})

    # then there is no project path
    assert snapshot.project_path() is None


def test_last_invocation_reads_the_recorded_time() -> None:
    # given a snapshot with a recorded invocation time
    snapshot = InstanceSnapshot(
        status="Running",
        config={"user.ask.invocation.at": "2026-11-26T09:15:00+00:00"},
    )

    # then the last invocation time is parsed from the config
    assert snapshot.last_invocation() == datetime(2026, 11, 26, 9, 15, tzinfo=UTC)


def test_last_invocation_is_none_when_never_recorded() -> None:
    # given a snapshot without any recorded invocation time
    snapshot = InstanceSnapshot(status="Running", config={})

    # then there is no last invocation
    assert snapshot.last_invocation() is None


def test_last_invocation_is_none_when_not_a_timestamp() -> None:
    # given a snapshot with an unreadable invocation time
    snapshot = InstanceSnapshot(
        status="Running", config={"user.ask.invocation.at": "not-a-time"}
    )

    # then there is no last invocation
    assert snapshot.last_invocation() is None


def test_flavour_reads_the_recorded_flavour() -> None:
    # given a snapshot with a recorded flavour and layers
    snapshot = InstanceSnapshot(
        status="Running",
        config={
            "user.ask.flavour": "arch",
            "user.ask.layers": "base,work",
        },
    )

    # then the flavour name and layer names are exposed
    assert snapshot.flavour() == "arch"
    assert snapshot.layers() == ["base", "work"]


def test_flavour_and_layers_are_none_when_never_recorded() -> None:
    # given a snapshot without recorded flavour metadata
    snapshot = InstanceSnapshot(status="Running", config={})

    # then there is no flavour and no layers
    assert snapshot.flavour() is None
    assert snapshot.layers() == []


def test_set_flavour_stores_the_flavour_and_layers_under_user_keys() -> None:
    # given a container, a flavour name and its active layers
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )

        # when recording the flavour metadata
        container.set_flavour("arch", ["base", "work"])

    # then both are stored as container config under ask keys, in one call
    run.assert_called_once_with(
        [
            "incus",
            "config",
            "set",
            "my-project",
            "user.ask.flavour=arch",
            "user.ask.layers=base,work",
        ],
        check=True,
    )


def test_volume_device_name_for_produces_a_stable_slug_from_volume_and_target() -> None:
    # given a volume name and a target path
    # when deriving its device name
    # then the same pair always produces the same, filesystem-path-free name,
    # prefixed "volume-"
    assert (
        volume_device_name_for("__my-project__data", Path("/home/raniz/data"))
        == "volume-__my-project__data-home-raniz-data"
    )


def test_converge_volumes_creates_and_attaches_a_missing_volume() -> None:
    # given a container with no volume devices, and a desired volume
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "eth0")

        # when converging the volume mount
        container.converge_volumes(
            "default", [("__my-project__data", Path("/data"), False)]
        )

    # then the custom volume is created in the pool, then attached at the
    # target under a device name derived from the volume and target
    run.assert_any_call(
        ["incus", "storage", "volume", "create", "default", "__my-project__data"],
        check=True,
    )
    run.assert_any_call(
        [
            "incus",
            "storage",
            "volume",
            "attach",
            "default",
            "__my-project__data",
            "my-project",
            "volume-__my-project__data-data",
            "/data",
        ],
        check=True,
    )


def test_converge_volumes_passes_initial_copy_to_volume_device() -> None:
    # given a container with no volume devices, and a desired volume with
    # initial_copy enabled
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root")

        # when converging the volume mount
        container.converge_volumes("default", [("seeded", Path("/data"), True)])

    # then the volume is created normally and attached with initial.copy=true
    run.assert_any_call(
        ["incus", "storage", "volume", "create", "default", "seeded"],
        check=True,
    )
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "add",
            "my-project",
            "volume-seeded-data",
            "disk",
            "pool=default",
            "source=seeded",
            "path=/data",
            "initial.copy=true",
        ],
        check=True,
    )
    run.assert_any_call(["incus", "stop", "my-project"], check=True)
    run.assert_any_call(["incus", "start", "my-project"], check=True)


def test_converge_volumes_restarts_after_initial_copy_attachment_fails() -> None:
    # given a container whose initial-copy volume device cannot be attached
    container = Container("my-project")
    with (
        patch("ask.incus.subprocess.run") as run,
        patch("ask.incus.ensure_storage_volume"),
        patch.object(Container, "attach_volume", side_effect=IncusError("failed")),
        patch.object(Container, "stop") as stop,
        patch.object(Container, "start") as start,
    ):
        run.return_value = _list_devices_result("root")

        # when converging the volume mount
        with pytest.raises(IncusError, match="failed"):
            container.converge_volumes("default", [("seeded", Path("/data"), True)])

    # then the container is restarted even though attachment failed
    stop.assert_called_once_with()
    start.assert_called_once_with()


def test_converge_volumes_does_not_recreate_an_existing_volume() -> None:
    # given a pool that already has the desired custom volume
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.side_effect = [
            _list_devices_result("root"),
            _list_volumes_result("shared-data"),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ]

        # when converging the global volume mount
        container.converge_volumes("default", [("shared-data", Path("/shared"), False)])

    # then no "storage volume create" call is made, only the attach
    create_calls = [c for c in run.call_args_list if "create" in c.args[0]]
    attach_calls = [c for c in run.call_args_list if "attach" in c.args[0]]
    assert create_calls == []
    assert len(attach_calls) == 1


def test_converge_volumes_does_not_reattach_an_already_attached_volume() -> None:
    # given a container that already has the volume's device
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "volume-shared-data-shared")

        # when converging the same volume mount again
        container.converge_volumes("default", [("shared-data", Path("/shared"), False)])

    # then no attach or create call is made
    attach_calls = [c for c in run.call_args_list if "attach" in c.args[0]]
    create_calls = [c for c in run.call_args_list if "create" in c.args[0]]
    assert attach_calls == []
    assert create_calls == []


def test_converge_volumes_detaches_volume_devices_no_longer_desired() -> None:
    # given a container with a stale ask-managed volume device
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "volume--old-data-data")

        # when converging without any volumes
        container.converge_volumes("default", [])

    # then the stale volume device is removed
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "remove",
            "my-project",
            "volume--old-data-data",
        ],
        check=True,
    )


def test_converge_volumes_leaves_non_volume_devices_alone() -> None:
    # given a container with profile devices and a pacman cache volume device
    # (not ask-managed with the "volume-" prefix)
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root", "eth0", "pacman-cache")

        # when converging without volumes
        container.converge_volumes("default", [])

    # then no device is removed
    remove_calls = [c for c in run.call_args_list if "remove" in c.args[0]]
    assert remove_calls == []


def test_detach_volume_removes_an_existing_device() -> None:
    # given a container with the volume device attached
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("volume-data-data")

        # when detaching it
        container.detach_volume("volume-data-data")

    # then the device is removed
    run.assert_any_call(
        [
            "incus",
            "config",
            "device",
            "remove",
            "my-project",
            "volume-data-data",
        ],
        check=True,
    )


def test_detach_volume_does_nothing_when_the_device_is_absent() -> None:
    # given a container without the volume device
    container = Container("my-project")
    with patch("ask.incus.subprocess.run") as run:
        run.return_value = _list_devices_result("root")

        # when detaching it
        container.detach_volume("volume-data-data")

    # then no removal happens
    remove_calls = [c for c in run.call_args_list if "remove" in c.args[0]]
    assert remove_calls == []
