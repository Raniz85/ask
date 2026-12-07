import io
import json
import logging
import subprocess
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import ANY, MagicMock, call, patch

import pytest
from pyinfra.api.exceptions import PyinfraError
from pyinfra.api.output import echo
from pyinfra.operations import apt, files, pacman, server, systemd

from ask import idle
from ask.agent import AptRepository
from ask.config import ManagedFile, Services
from ask.env import profile_script
from ask.incus import Container
from ask.provision import (
    AurBuilder,
    MiseProvisioner,
    Provisioner,
    ProvisioningError,
    _ancestors_under_home,
    split_aur_packages,
    split_npm_packages,
    split_pipx_packages,
    with_npm_prefix,
    with_pipx_prefix,
)
from ask.tool_manager import config_digest
from ask.user import ResolvedUser


def test_provision_user_targets_the_container_via_the_incus_connector() -> None:
    # given a resolved user, and a provisioner targeting a named container
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    provisioner = Provisioner(Container("my-project"))

    # when provisioning that user
    with (
        patch("ask.provision.Inventory") as inventory_cls,
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_user(user)

    # then the inventory targets that container through the incus connector,
    # and a pyinfra state is built from it
    inventory_cls.assert_called_once_with((["@incus/my-project"], {}))
    state_cls.assert_called_once_with(inventory_cls.return_value, ANY)


def test_provision_user_connects_before_running_operations() -> None:
    # given a resolved user, and a provisioner
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    provisioner = Provisioner(Container("my-project"))

    # when provisioning that user
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all") as connect_all,
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops") as run_ops,
    ):
        provisioner.provision_user(user)

    # then the state is connected before operations are run
    connect_all.assert_called_once_with(state_cls.return_value)
    run_ops.assert_called_once_with(state_cls.return_value)


_SERVICES_USER = ResolvedUser(
    name="raniz",
    uid=1000,
    shell="zsh",
    group_name="raniz",
    gid=1000,
    extra_groups=[],
)


def test_provision_services_enabled(tmp_path: Path) -> None:
    # given a provisioner and system services to enable
    provisioner = Provisioner(Container("my-project"))
    services = Services(system={"sshd.service": "enabled"})

    # when provisioning those services
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_services(services, _SERVICES_USER)

    # then the systemd operation is called with enabled=True and running=True
    state_cls.return_value.print_output = True
    state_cls.return_value.print_input = True
    add_op.assert_called_once_with(
        state_cls.return_value,
        systemd.service,
        service="sshd.service",
        enabled=True,
        running=True,
    )


def test_provision_services_disabled(tmp_path: Path) -> None:
    # given a provisioner and system services to disable
    provisioner = Provisioner(Container("my-project"))
    services = Services(system={"sshd.service": "disabled"})

    # when provisioning those services
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_services(services, _SERVICES_USER)

    # then the systemd operation is called with enabled=False and running=False
    state_cls.return_value.print_output = True
    state_cls.return_value.print_input = True
    add_op.assert_called_once_with(
        state_cls.return_value,
        systemd.service,
        service="sshd.service",
        enabled=False,
        running=False,
    )


def test_provision_services_masked(tmp_path: Path) -> None:
    # given a provisioner and system services to mask
    provisioner = Provisioner(Container("my-project"))
    services = Services(system={"sshd.service": "masked"})

    # when provisioning those services
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_services(services, _SERVICES_USER)

    # then the systemd operation is called with masked=True and running=False
    state_cls.return_value.print_output = True
    state_cls.return_value.print_input = True
    add_op.assert_called_once_with(
        state_cls.return_value,
        systemd.service,
        service="sshd.service",
        masked=True,
        running=False,
    )


def test_provision_services_multiple(tmp_path: Path) -> None:
    # given a provisioner and multiple system services
    provisioner = Provisioner(Container("my-project"))
    services = Services(
        system={
            "sshd.service": "enabled",
            "man-db.timer": "disabled",
            "cronie.service": "masked",
        }
    )

    # when provisioning those services
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_services(services, _SERVICES_USER)

    # then the systemd operations are called with the correct parameters
    state_cls.return_value.print_output = True
    state_cls.return_value.print_input = True
    calls = [
        call(
            state_cls.return_value,
            systemd.service,
            service="sshd.service",
            enabled=True,
            running=True,
        ),
        call(
            state_cls.return_value,
            systemd.service,
            service="man-db.timer",
            enabled=False,
            running=False,
        ),
        call(
            state_cls.return_value,
            systemd.service,
            service="cronie.service",
            masked=True,
            running=False,
        ),
    ]
    add_op.assert_has_calls(calls, any_order=True)


def test_provision_services_user_units_run_in_the_users_systemd_session(
    tmp_path: Path,
) -> None:
    # given a provisioner and per-user services to enable
    provisioner = Provisioner(Container("my-project"))
    services = Services(user={"podman.socket": "enabled"})

    # when provisioning those services
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_services(services, _SERVICES_USER)

    # then the systemd operation targets the user's session (systemctl --user)
    state_cls.return_value.print_output = True
    state_cls.return_value.print_input = True
    add_op.assert_called_once_with(
        state_cls.return_value,
        systemd.service,
        service="podman.socket",
        enabled=True,
        running=True,
        user_mode=True,
        user_name="raniz",
    )


def test_provision_services_mixes_system_and_user_units(tmp_path: Path) -> None:
    # given a provisioner and both system and per-user services
    provisioner = Provisioner(Container("my-project"))
    services = Services(
        system={"sshd.service": "enabled"}, user={"waybar.service": "disabled"}
    )

    # when provisioning those services
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_services(services, _SERVICES_USER)

    # then the system unit gets a plain systemctl op, the user unit a --user one
    state_cls.return_value.print_output = True
    state_cls.return_value.print_input = True
    add_op.assert_has_calls(
        [
            call(
                state_cls.return_value,
                systemd.service,
                service="sshd.service",
                enabled=True,
                running=True,
            ),
            call(
                state_cls.return_value,
                systemd.service,
                service="waybar.service",
                enabled=False,
                running=False,
                user_mode=True,
                user_name="raniz",
            ),
        ],
        any_order=True,
    )


def test_provision_user_enables_output_printing() -> None:
    # given a resolved user, and a provisioner
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    provisioner = Provisioner(Container("my-project"))
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_user(user)

    # then the state is configured to print command output and input as it runs
    state = state_cls.return_value
    assert state.print_output is True
    assert state.print_input is True


def test_provision_user_ensures_the_users_group() -> None:
    # given a resolved user with its own group, and a provisioner
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    provisioner = Provisioner(Container("my-project"))

    # when provisioning that user
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_user(user)

    # then the group is ensured with the resolved name and gid
    add_op.assert_any_call(
        state_cls.return_value, server.group, group="raniz", gid=1000
    )


def test_provision_user_ensures_the_user() -> None:
    # given a fully resolved user, including extra groups, and a provisioner
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=["wheel"],
    )
    provisioner = Provisioner(Container("my-project"))

    # when provisioning that user
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_user(user)

    # then the user is ensured with the resolved name, uid, primary group,
    # extra groups and a home directory, with the shell resolved to a full path
    add_op.assert_any_call(
        state_cls.return_value,
        server.user,
        user="raniz",
        uid=1000,
        group="raniz",
        groups=["wheel"],
        shell="/bin/zsh",
        create_home=True,
    )


def test_provision_packages_installs_packages_via_the_distribution_operation() -> None:
    # given a provisioner, and a list of packages to install on arch
    provisioner = Provisioner(Container("my-project"))

    # when provisioning packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_packages("arch", ["zsh", "python"])

    # then the arch package operation is used to ensure the packages are
    # present, syncing the package database and upgrading all packages first
    add_op.assert_any_call(
        state_cls.return_value,
        pacman.packages,
        packages=["zsh", "python"],
        update=True,
        upgrade=True,
    )


def test_provision_packages_connects_before_running_operations() -> None:
    # given a provisioner, and a list of packages to install on arch
    provisioner = Provisioner(Container("my-project"))

    # when provisioning packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all") as connect_all,
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops") as run_ops,
    ):
        provisioner.provision_packages("arch", ["zsh"])

    # then the state is connected before operations are run
    connect_all.assert_called_once_with(state_cls.return_value)
    run_ops.assert_called_once_with(state_cls.return_value)


def test_provision_packages_enables_output_printing() -> None:
    # given a provisioner, and a list of packages to install on arch
    provisioner = Provisioner(Container("my-project"))

    # when provisioning packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_packages("arch", ["zsh"])

    # then the state is configured to print command output and input as it runs
    state = state_cls.return_value
    assert state.print_output is True
    assert state.print_input is True


def test_provision_packages_installs_packages_on_debian_via_apt() -> None:
    # given a provisioner, and a list of packages to install on debian
    provisioner = Provisioner(Container("my-project"))

    # when provisioning packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_packages("debian", ["zsh", "python"])

    # then the debian package operation is used to ensure the packages are
    # present, syncing the package database and upgrading all packages first
    add_op.assert_any_call(
        state_cls.return_value,
        apt.packages,
        packages=["zsh", "python"],
        update=True,
        upgrade=True,
    )


def test_provision_packages_raises_for_an_unsupported_distribution() -> None:
    # given a provisioner, and a distribution with no known package operation
    provisioner = Provisioner(Container("my-project"))

    # when provisioning packages
    # then a clear error is raised
    with pytest.raises(ValueError, match="gentoo"):
        provisioner.provision_packages("gentoo", ["zsh"])


def test_refresh_arch_signing_keys_refreshes_the_keyring() -> None:
    # given a provisioner on an arch container with an outdated keyring
    provisioner = Provisioner(Container("my-project"))

    # when the signing keys are refreshed
    with patch.object(
        Container,
        "run_command",
        side_effect=[
            _completed(0),  # pacman -Sy: sync databases
            _completed(
                0, "archlinux-keyring 20251025-1 -> 20251209-1\n"
            ),  # -Qu: outdated
            _completed(0),  # wkd-sync
            _completed(0),  # reinstall archlinux-keyring
        ],
    ) as run_command:
        provisioner.refresh_signing_keys("arch")

    # then fresh master key signatures are synced over WKD (HTTPS, fast)
    # under a timeout so a stalled keyserver cannot hang converge, and only
    # then is the keyring package reinstalled, so pacman can verify it
    # against the refreshed trust path before any other package install
    assert [c.args[0] for c in run_command.call_args_list] == [
        ["pacman", "-Sy", "--noconfirm"],
        ["pacman", "-Qu", "archlinux-keyring"],
        ["timeout", "300", "archlinux-keyring-wkd-sync"],
        ["pacman", "-Sy", "--noconfirm", "archlinux-keyring"],
    ]


def test_refresh_signing_keys_is_a_no_op_when_the_keyring_is_current() -> None:
    # given a provisioner on an arch container whose keyring is up to date
    provisioner = Provisioner(Container("my-project"))

    # when the signing keys are refreshed
    with patch.object(
        Container,
        "run_command",
        side_effect=[
            _completed(0),  # pacman -Sy: sync databases
            _completed(1),  # pacman -Qu: nothing to upgrade
        ],
    ) as run_command:
        provisioner.refresh_signing_keys("arch")

    # then no key refresh runs: the slow WKD sync and reinstall are skipped
    assert [c.args[0] for c in run_command.call_args_list] == [
        ["pacman", "-Sy", "--noconfirm"],
        ["pacman", "-Qu", "archlinux-keyring"],
    ]


def test_refresh_signing_keys_does_nothing_on_debian() -> None:
    # given a provisioner on a debian container
    provisioner = Provisioner(Container("my-project"))

    # when refreshing the signing keys
    with patch.object(Container, "run_command") as run_command:
        provisioner.refresh_signing_keys("debian")

    # then no command runs: apt keys are managed per-repository
    run_command.assert_not_called()


def test_refresh_signing_keys_raises_when_the_refresh_fails() -> None:
    # given an arch container whose keyring refresh fails
    provisioner = Provisioner(Container("my-project"))

    # when refreshing the signing keys
    # then a provisioning error is raised
    with (
        patch.object(
            Container,
            "run_command",
            side_effect=[
                _completed(0),  # pacman -Sy
                _completed(0, "archlinux-keyring 20251025-1 -> 20251209-1\n"),  # -Qu
                _completed(1),  # wkd-sync
            ],
        ),
        pytest.raises(ProvisioningError, match="signing keys"),
    ):
        provisioner.refresh_signing_keys("arch")


def test_refresh_signing_keys_error_includes_the_commands_output() -> None:
    # given an arch container whose keyring refresh fails with pacman output
    provisioner = Provisioner(Container("my-project"))
    failure = _completed(
        1,
        'error: archlinux-keyring: signature from "X <x@archlinux.org>" is unknown trust\nerror: failed to commit transaction (invalid or corrupted package (PGP signature))\n',
    )

    # when refreshing the signing keys
    # then the error names the failing command and carries its output
    with (
        patch.object(
            Container,
            "run_command",
            side_effect=[
                _completed(0),  # pacman -Sy
                _completed(0, "archlinux-keyring 20251025-1 -> 20251209-1\n"),  # -Qu
                failure,  # wkd-sync
            ],
        ),
        pytest.raises(ProvisioningError) as exc_info,
    ):
        provisioner.refresh_signing_keys("arch")

    message = str(exc_info.value)
    assert "`timeout 300 archlinux-keyring-wkd-sync`" in message
    assert "unknown trust" in message
    assert "failed to commit transaction" in message


def test_remove_packages_removes_packages_via_the_distribution_operation() -> None:
    # given a provisioner, and a list of packages no longer declared, to
    # remove on arch
    provisioner = Provisioner(Container("my-project"))

    # when removing packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.remove_packages("arch", ["old-pkg"])

    # then the arch package operation is used to ensure the packages are absent
    add_op.assert_any_call(
        state_cls.return_value,
        pacman.packages,
        packages=["old-pkg"],
        present=False,
    )


def test_remove_packages_connects_before_running_operations() -> None:
    # given a provisioner, and a list of packages to remove on arch
    provisioner = Provisioner(Container("my-project"))

    # when removing packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all") as connect_all,
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops") as run_ops,
    ):
        provisioner.remove_packages("arch", ["old-pkg"])

    # then the state is connected before operations are run
    connect_all.assert_called_once_with(state_cls.return_value)
    run_ops.assert_called_once_with(state_cls.return_value)


def test_remove_packages_enables_output_printing() -> None:
    # given a provisioner, and a list of packages to remove on arch
    provisioner = Provisioner(Container("my-project"))

    # when removing packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        provisioner.remove_packages("arch", ["old-pkg"])

    # then the state is configured to print command output and input as it runs
    state = state_cls.return_value
    assert state.print_output is True
    assert state.print_input is True


def test_remove_packages_removes_packages_on_debian_via_apt() -> None:
    # given a provisioner, and a list of packages no longer declared, to
    # remove on debian
    provisioner = Provisioner(Container("my-project"))

    # when removing packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.remove_packages("debian", ["old-pkg"])

    # then the debian package operation is used to ensure the packages are absent
    add_op.assert_any_call(
        state_cls.return_value,
        apt.packages,
        packages=["old-pkg"],
        present=False,
    )


def test_remove_packages_raises_for_an_unsupported_distribution() -> None:
    # given a provisioner, and a distribution with no known package operation
    provisioner = Provisioner(Container("my-project"))

    # when removing packages
    # then a clear error is raised
    with pytest.raises(ValueError, match="gentoo"):
        provisioner.remove_packages("gentoo", ["old-pkg"])


def test_split_aur_packages_separates_aur_prefixed_packages() -> None:
    # given a mix of official and aur-prefixed packages
    # when splitting them
    official, aur = split_aur_packages(["git", "aur:yay-bin", "python"])

    # then the official packages are returned as-is, and the aur packages
    # have their prefix stripped
    assert official == ["git", "python"]
    assert aur == ["yay-bin"]


def test_split_aur_packages_returns_empty_aur_list_when_none_declared() -> None:
    # given only official packages
    # when splitting them
    official, aur = split_aur_packages(["git", "python"])

    # then all of them are official, and none are aur
    assert official == ["git", "python"]
    assert aur == []


def test_split_aur_packages_returns_empty_official_list_when_all_are_aur() -> None:
    # given only aur-prefixed packages
    # when splitting them
    official, aur = split_aur_packages(["aur:yay-bin", "aur:paru"])

    # then none of them are official, and both are aur, prefix stripped
    assert official == []
    assert aur == ["yay-bin", "paru"]


def test_split_aur_packages_returns_empty_lists_for_no_packages() -> None:
    # given no packages at all
    # when splitting them
    official, aur = split_aur_packages([])

    # then both lists are empty
    assert official == []
    assert aur == []


def test_aur_builder_provision_builder_ensures_a_system_group_and_user() -> None:
    # given no existing aur builder provisioning
    aur_builder = AurBuilder(Container("my-project"))

    # when provisioning the aur builder
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        aur_builder.provision_builder()

    # then a system group and user named "aur" are ensured with fixed ids, so
    # that files they own on the shared paru volume line up across containers,
    # with a home directory to build in and no login shell
    add_op.assert_any_call(
        state_cls.return_value, server.group, group="aur", gid=900, system=True
    )
    add_op.assert_any_call(
        state_cls.return_value,
        server.user,
        user="aur",
        uid=900,
        group="aur",
        system=True,
        shell="/usr/bin/nologin",
        create_home=True,
    )


def test_aur_builder_provision_builder_installs_build_dependencies() -> None:
    # given no existing aur builder provisioning
    aur_builder = AurBuilder(Container("my-project"))

    # when provisioning the aur builder
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        aur_builder.provision_builder()

    # then the packages needed to build from a PKGBUILD are ensured present
    add_op.assert_any_call(
        state_cls.return_value,
        pacman.packages,
        packages=["base-devel", "git"],
        update=True,
    )


def test_aur_builder_provision_builder_writes_a_pacman_scoped_sudoers_dropin() -> None:
    # given no existing aur builder provisioning
    aur_builder = AurBuilder(Container("my-project"))

    # when provisioning the aur builder
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        aur_builder.provision_builder()

    # then a sudoers.d drop-in is written, granting passwordless sudo scoped
    # to pacman itself (needed for both dependency resolution and installing
    # the locally built package, whatever flag order makepkg/paru use), but
    # nothing broader than that
    put_call = next(c for c in add_op.call_args_list if c.args[1] is files.put)
    kwargs = put_call.kwargs
    assert kwargs["src"].read() == "aur ALL=(root) NOPASSWD: /usr/bin/pacman *\n"
    assert kwargs["dest"] == "/etc/sudoers.d/ask-aur"
    assert kwargs["user"] == "root"
    assert kwargs["group"] == "root"
    assert kwargs["mode"] == "440"


def test_aur_builder_provision_builder_connects_before_running_operations() -> None:
    # given no existing aur builder provisioning
    aur_builder = AurBuilder(Container("my-project"))

    # when provisioning the aur builder
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all") as connect_all,
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops") as run_ops,
    ):
        aur_builder.provision_builder()

    # then the state is connected before operations are run
    connect_all.assert_called_once_with(state_cls.return_value)
    run_ops.assert_called_once_with(state_cls.return_value)


def test_share_paru_cache_attaches_the_shared_volume_at_parus_cache() -> None:
    # given a container whose aur builder should share paru's state with
    # other containers
    aur_builder = AurBuilder(Container("my-project"))

    # when sharing paru's cache
    with (
        patch("ask.provision.incus.ensure_storage_volume") as ensure_volume,
        patch.object(Container, "attach_volume") as attach_volume,
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        aur_builder.share_paru_cache()

    # then the shared custom volume is ensured, and attached at the aur
    # builder's paru cache directory
    ensure_volume.assert_called_once_with("default", "ask-paru")
    attach_volume.assert_called_once_with(
        "default", "ask-paru", "paru-cache", Path("/home/aur/.cache/paru")
    )


def test_share_paru_cache_makes_the_aur_builder_own_the_cache_directories() -> None:
    # given a container whose shared paru volume is mounted by incus as root
    aur_builder = AurBuilder(Container("my-project"))

    # when sharing paru's cache
    with (
        patch("ask.provision.incus.ensure_storage_volume"),
        patch.object(Container, "attach_volume"),
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        aur_builder.share_paru_cache()

    # then the cache directory and the mounted volume are owned by the aur
    # builder, so paru can write to them
    directory_calls = [
        c.kwargs for c in add_op.call_args_list if c.args[1] is files.directory
    ]
    assert directory_calls == [
        {"path": "/home/aur/.cache", "user": "aur", "group": "aur"},
        {"path": "/home/aur/.cache/paru", "user": "aur", "group": "aur"},
    ]


def test_share_pacman_cache_attaches_the_shared_volume_at_pacmans_cache() -> None:
    # given a container that should share pacman's package cache with other
    # containers
    provisioner = Provisioner(Container("my-project"))

    # when sharing pacman's cache
    with (
        patch("ask.provision.incus.ensure_storage_volume") as ensure_volume,
        patch.object(Container, "attach_volume") as attach_volume,
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        provisioner.share_pacman_cache()

    # then the shared custom volume is ensured, and attached at pacman's
    # stock cache directory
    ensure_volume.assert_called_once_with("default", "ask-pacman")
    attach_volume.assert_called_once_with(
        "default", "ask-pacman", "pacman-cache", Path("/var/cache/pacman/pkg")
    )


def test_share_pacman_cache_keeps_the_cache_world_writable_for_the_download_user() -> (
    None
):
    # given a container whose shared pacman volume is mounted by incus as root
    provisioner = Provisioner(Container("my-project"))

    # when sharing pacman's cache
    with (
        patch("ask.provision.incus.ensure_storage_volume"),
        patch.object(Container, "attach_volume"),
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.share_pacman_cache()

    # then the mount point keeps Arch's stock world-writable mode so pacman's
    # unprivileged alpm download user can write to it, instead of owning it
    add_op.assert_any_call(
        ANY,
        files.directory,
        path="/var/cache/pacman/pkg",
        mode="1777",
    )


def test_share_pacman_cache_sets_clean_method_to_keep_current() -> None:
    # given a container sharing its pacman cache with other containers
    provisioner = Provisioner(Container("my-project"))

    # when sharing pacman's cache
    with (
        patch("ask.provision.incus.ensure_storage_volume"),
        patch.object(Container, "attach_volume"),
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.share_pacman_cache()

    # then pacman.conf keeps archives still in the sync repos, not archives
    # still installed locally: -Sc run by one container must not delete
    # entries only another container has installed; the directive is placed
    # in [options], not appended at the end of the file (which would land in
    # the last repo section and be ignored with a warning)
    add_op.assert_any_call(
        ANY,
        server.shell,
        commands=[
            "sed -i -e '/^\\[options\\]/,/^\\[/{s/^#\\?CleanMethod.*/CleanMethod = KeepCurrent/}' /etc/pacman.conf",
            "grep -q '^CleanMethod = KeepCurrent' /etc/pacman.conf || sed -i '/^\\[options\\]/a CleanMethod = KeepCurrent' /etc/pacman.conf",
        ],
    )


def test_clean_pacman_cache_drops_versions_the_sync_repos_no_longer_list() -> None:
    # given a container after a converge
    provisioner = Provisioner(Container("my-project"))

    # when cleaning the shared package cache
    with patch.object(Container, "run_command", return_value=_completed(0)) as (
        run_command
    ):
        provisioner.clean_pacman_cache()

    # then pacman is asked to drop old cache entries without a prompt, keeping
    # whatever is still current in the sync repos
    run_command.assert_called_once_with(["pacman", "-Sc", "--noconfirm"])


def test_share_apt_cache_attaches_the_shared_volume_at_apts_archives() -> None:
    # given a container that should share apt's archive cache with other
    # containers
    provisioner = Provisioner(Container("my-project"))

    # when sharing apt's cache
    with (
        patch("ask.provision.incus.ensure_storage_volume") as ensure_volume,
        patch.object(Container, "attach_volume") as attach_volume,
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        provisioner.share_apt_cache()

    # then the shared custom volume is ensured, and attached at apt's stock
    # archives directory
    ensure_volume.assert_called_once_with("default", "ask-apt")
    attach_volume.assert_called_once_with(
        "default", "ask-apt", "apt-cache", Path("/var/cache/apt/archives")
    )


def test_clean_apt_cache_keeps_archives_still_in_the_repo_indexes() -> None:
    # given a container after a converge
    provisioner = Provisioner(Container("my-project"))

    # when cleaning the shared archive cache
    with patch.object(Container, "run_command", return_value=_completed(0)) as (
        run_command
    ):
        provisioner.clean_apt_cache()

    # then autoclean prunes old versions but keeps archives still listed in
    # the repo indexes, which other containers may still need to install
    run_command.assert_called_once_with(["apt-get", "autoclean"])


def _completed(returncode: int, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


def test_ensure_paru_does_nothing_when_already_installed() -> None:
    # given a container that already has paru installed
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(
            Container, "run_command", return_value=_completed(0)
        ) as run_command,
        patch.object(Container, "exec_command") as exec_command,
    ):
        # when ensuring paru is present
        aur_builder.ensure_paru()

    # then only the presence check is made, and nothing is built
    run_command.assert_called_once_with(["pacman", "-Qq", "paru"])
    exec_command.assert_not_called()


_CLONE_PARENT = Path("/home/aur/.cache/paru/clone")
_CLONE = _CLONE_PARENT / "paru-bin"


def _runuser_git(*args: str) -> list[str]:
    return ["runuser", "-u", "aur", "--", "git", "-C", str(_CLONE), *args]


def _container_without_paru(
    *, clone_exists: bool = False, seen: str | None = None, head: str = "abc123"
) -> Callable[[list[str]], subprocess.CompletedProcess]:
    def run_command(command: list[str]) -> subprocess.CompletedProcess:
        if command == ["pacman", "-Qq", "paru"]:
            return _completed(1)
        if command in (["id", "-u", "aur"], ["id", "-g", "aur"]):
            return _completed(0, "1001\n")
        if command == ["test", "-d", str(_CLONE / ".git")]:
            return _completed(0 if clone_exists else 1)
        if command == _runuser_git("rev-parse", "--verify", "--quiet", "AUR_SEEN"):
            return _completed(0, f"{seen}\n") if seen else _completed(1)
        if command == _runuser_git("rev-parse", "--verify", "--quiet", "HEAD"):
            return _completed(0, f"{head}\n")
        return _completed(127)

    return run_command


_NON_INTERACTIVE = {"env": None, "interactive": False}


def _exec_commands(exec_command: MagicMock) -> list[list[str]]:
    return [c.args[3] for c in exec_command.call_args_list]


def _provisioner_user() -> ResolvedUser:
    return ResolvedUser(
        name="raniz",
        uid=1000,
        shell="bash",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )


def test_provision_pi_extensions_installs_each_extension_as_the_user() -> None:
    # given a provisioner, a resolved user, and pi extensions
    provisioner = Provisioner(Container("my-project"))
    user = _provisioner_user()

    # when provisioning the extensions
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_pi_extensions(
            user, ["@foo/bar", "https://example.com/ext.git"]
        )

    # then `pi install` runs for each extension, as the user, in their home
    # directory, with HOME set
    assert _exec_commands(exec_command) == [
        ["pi", "install", "@foo/bar"],
        ["pi", "install", "https://example.com/ext.git"],
    ]
    for c in exec_command.call_args_list:
        assert c.args[:3] == (1000, 1000, Path("/home/raniz"))
        assert c.kwargs["env"] == {"HOME": "/home/raniz"}


def test_provision_pi_extensions_does_nothing_without_extensions() -> None:
    # given a provisioner, a resolved user, and no extensions
    provisioner = Provisioner(Container("my-project"))

    # when provisioning them
    with patch.object(Container, "exec_command") as exec_command:
        provisioner.provision_pi_extensions(_provisioner_user(), [])

    # then no command runs in the container
    exec_command.assert_not_called()


def test_provision_pi_extensions_raises_when_an_install_fails() -> None:
    # given a provisioner, a resolved user, an extension, and a failing install
    provisioner = Provisioner(Container("my-project"))

    # when provisioning the extension
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError, match=r"`pi install @foo/bar`"),
    ):
        provisioner.provision_pi_extensions(_provisioner_user(), ["@foo/bar"])


def test_remove_pi_extensions_removes_each_extension_as_the_user() -> None:
    # given a provisioner, a resolved user, and pi extensions
    provisioner = Provisioner(Container("my-project"))
    user = _provisioner_user()

    # when removing the extensions
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.remove_pi_extensions(
            user, ["@foo/bar", "https://example.com/ext.git"]
        )

    # then `pi remove` runs for each extension, as the user, in their home
    # directory, with HOME set
    assert _exec_commands(exec_command) == [
        ["pi", "remove", "@foo/bar"],
        ["pi", "remove", "https://example.com/ext.git"],
    ]
    for c in exec_command.call_args_list:
        assert c.args[:3] == (1000, 1000, Path("/home/raniz"))
        assert c.kwargs["env"] == {"HOME": "/home/raniz"}


def test_remove_pi_extensions_does_nothing_without_extensions() -> None:
    # given a provisioner, a resolved user, and no extensions
    provisioner = Provisioner(Container("my-project"))

    # when removing them
    with patch.object(Container, "exec_command") as exec_command:
        provisioner.remove_pi_extensions(_provisioner_user(), [])

    # then no command runs in the container
    exec_command.assert_not_called()


def test_remove_pi_extensions_raises_when_a_removal_fails() -> None:
    # given a provisioner, a resolved user, an extension, and a failing removal
    provisioner = Provisioner(Container("my-project"))

    # when removing the extension
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError, match=r"`pi remove @foo/bar`"),
    ):
        provisioner.remove_pi_extensions(_provisioner_user(), ["@foo/bar"])


def test_remove_pi_extensions_uninstalls_omp_plugins_by_their_installed_name() -> None:
    # given a provisioner, a resolved user, and an oh-my-pi extension whose
    # plugin omp installed under a bare name
    provisioner = Provisioner(Container("my-project"))
    user = _provisioner_user()
    package_json = json.dumps({"dependencies": {"@foo/bar": "npm:@foo/bar@^1.0.0"}})

    # when removing the extension
    with (
        patch.object(
            Container, "run_command", return_value=_completed(0, package_json)
        ),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
    ):
        provisioner.remove_pi_extensions(user, ["npm:@foo/bar"], binary="omp")

    # then omp uninstalls the plugin by its installed name
    assert _exec_commands(exec_command) == [["omp", "plugin", "uninstall", "@foo/bar"]]


def test_remove_pi_extensions_uninstalls_omp_plugins_by_the_derived_name_when_the_store_is_missing() -> (
    None
):
    # given a provisioner, a resolved user, and an oh-my-pi extension, with
    # omp's plugin store missing from the container
    provisioner = Provisioner(Container("my-project"))
    user = _provisioner_user()

    # when removing the extension
    with (
        patch.object(Container, "run_command", return_value=_completed(1)),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
    ):
        provisioner.remove_pi_extensions(user, ["npm:@foo/bar@1.2.3"], binary="omp")

    # then the plugin name is derived from the source, version stripped
    assert _exec_commands(exec_command) == [["omp", "plugin", "uninstall", "@foo/bar"]]


def test_split_npm_packages_separates_npm_prefixed_packages() -> None:
    # given a mix of official and npm-prefixed packages
    # when splitting them
    official, npm = split_npm_packages(["git", "npm:@openai/codex", "python"])

    # then the official packages are returned as-is, and the npm packages
    # have their prefix stripped
    assert official == ["git", "python"]
    assert npm == ["@openai/codex"]


def test_provision_npm_packages_installs_them_globally_as_root() -> None:
    # given a provisioner and npm packages to install
    provisioner = Provisioner(Container("my-project"))

    # when provisioning them
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_npm_packages(["@openai/codex", "opencode-ai"])

    # then a single global npm install runs as root
    assert _exec_commands(exec_command) == [
        ["npm", "install", "-g", "@openai/codex", "opencode-ai"]
    ]
    for c in exec_command.call_args_list:
        assert c.args[:2] == (0, 0)


def test_provisioning_commands_do_not_read_the_terminal() -> None:
    # given a provisioner
    provisioner = Provisioner(Container("my-project"))

    # when provisioning a command that needs no input
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_npm_packages(["opencode-ai"])

    # then it runs without the terminal, so it cannot consume input meant for
    # later prompts
    assert exec_command.call_args.kwargs.get("interactive") is False


def test_provision_npm_packages_does_nothing_without_packages() -> None:
    # given a provisioner and no npm packages
    provisioner = Provisioner(Container("my-project"))

    # when provisioning them
    with patch.object(Container, "exec_command") as exec_command:
        provisioner.provision_npm_packages([])

    # then no command runs in the container
    exec_command.assert_not_called()


def test_provision_npm_packages_raises_when_the_install_fails() -> None:
    # given a provisioner and a failing npm install
    provisioner = Provisioner(Container("my-project"))

    # when provisioning an npm package
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError, match="npm install -g @openai/codex"),
    ):
        provisioner.provision_npm_packages(["@openai/codex"])


def test_remove_npm_packages_uninstalls_them_globally_as_root() -> None:
    # given a provisioner and npm packages to remove
    provisioner = Provisioner(Container("my-project"))

    # when removing them
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.remove_npm_packages(["@openai/codex"])

    # then a global npm uninstall runs as root
    assert _exec_commands(exec_command) == [["npm", "uninstall", "-g", "@openai/codex"]]
    for c in exec_command.call_args_list:
        assert c.args[:2] == (0, 0)


def test_remove_npm_packages_does_nothing_without_packages() -> None:
    # given a provisioner and no npm packages
    provisioner = Provisioner(Container("my-project"))

    # when removing them
    with patch.object(Container, "exec_command") as exec_command:
        provisioner.remove_npm_packages([])

    # then no command runs in the container
    exec_command.assert_not_called()


def test_with_npm_prefix_marks_packages_as_npm_packages() -> None:
    # given npm package names
    # when prefixing them
    # then each is marked as an npm package
    assert with_npm_prefix(["@openai/codex"]) == ["npm:@openai/codex"]


def test_split_pipx_packages_separates_pipx_prefixed_packages() -> None:
    # given a mix of official and pipx-prefixed packages
    # when splitting them
    official, pipx = split_pipx_packages(["git", "pipx:mistral-vibe", "python"])

    # then the official packages are returned as-is, and the pipx packages
    # have their prefix stripped
    assert official == ["git", "python"]
    assert pipx == ["mistral-vibe"]


def test_with_pipx_prefix_marks_packages_as_pipx_packages() -> None:
    # given pipx package names
    # when prefixing them
    # then each is marked as a pipx package
    assert with_pipx_prefix(["mistral-vibe"]) == ["pipx:mistral-vibe"]


def test_provision_pipx_packages_installs_each_globally_as_root() -> None:
    # given a provisioner and pipx packages to install
    provisioner = Provisioner(Container("my-project"))

    # when provisioning them
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_pipx_packages(["mistral-vibe", "black"])

    # then each is installed globally with pipx, as root
    assert _exec_commands(exec_command) == [
        ["pipx", "install", "--global", "mistral-vibe"],
        ["pipx", "install", "--global", "black"],
    ]
    for c in exec_command.call_args_list:
        assert c.args[:2] == (0, 0)


def test_provision_pipx_packages_does_nothing_without_packages() -> None:
    # given a provisioner and no pipx packages
    provisioner = Provisioner(Container("my-project"))

    # when provisioning them
    with patch.object(Container, "exec_command") as exec_command:
        provisioner.provision_pipx_packages([])

    # then no command runs in the container
    exec_command.assert_not_called()


def test_provision_pipx_packages_raises_when_the_install_fails() -> None:
    # given a provisioner and a failing pipx install
    provisioner = Provisioner(Container("my-project"))

    # when provisioning a pipx package
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError, match="pipx install --global mistral-vibe"),
    ):
        provisioner.provision_pipx_packages(["mistral-vibe"])


def test_remove_pipx_packages_uninstalls_each_globally_as_root() -> None:
    # given a provisioner and pipx packages to remove
    provisioner = Provisioner(Container("my-project"))

    # when removing them
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.remove_pipx_packages(["mistral-vibe", "black"])

    # then each is uninstalled globally with pipx, as root
    assert _exec_commands(exec_command) == [
        ["pipx", "uninstall", "--global", "mistral-vibe"],
        ["pipx", "uninstall", "--global", "black"],
    ]
    for c in exec_command.call_args_list:
        assert c.args[:2] == (0, 0)


def test_provision_pi_installs_the_standalone_binary_as_root() -> None:
    # given a provisioner
    provisioner = Provisioner(Container("my-project"))

    # when provisioning pi
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_pi()

    # then a shell script runs as root in the container, downloading the
    # release tarball, verifying its checksum, and installing pi on the
    # default PATH
    assert exec_command.call_count == 1
    args = exec_command.call_args.args
    assert args[:3] == (0, 0, Path("/tmp"))
    assert args[3][:2] == ["sh", "-c"]
    script = args[3][2]
    assert "earendil-works/pi/releases" in script
    assert "sha256sum -c" in script
    assert "/usr/local/bin/pi" in script


def test_provision_pi_raises_when_the_install_fails() -> None:
    # given a provisioner and a failing install
    provisioner = Provisioner(Container("my-project"))

    # when provisioning pi
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError, match="sh -c"),
    ):
        provisioner.provision_pi()


def test_provision_oh_my_pi_installs_the_standalone_binary_as_root() -> None:
    # given a provisioner
    provisioner = Provisioner(Container("my-project"))

    # when provisioning oh-my-pi
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_oh_my_pi()

    # then a shell script runs as root in the container, downloading the
    # release binary, verifying its checksum, and installing omp on the
    # default PATH
    assert exec_command.call_count == 1
    args = exec_command.call_args.args
    assert args[:3] == (0, 0, Path("/tmp"))
    assert args[3][:2] == ["sh", "-c"]
    script = args[3][2]
    assert "can1357/oh-my-pi/releases" in script
    assert "omp-linux-x64" in script
    assert "omp-linux-arm64" in script
    assert "sha256sum -c" in script
    assert "/usr/local/bin/omp" in script


def test_provision_oh_my_pi_raises_when_the_install_fails() -> None:
    # given a provisioner and a failing install
    provisioner = Provisioner(Container("my-project"))

    # when provisioning oh-my-pi
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError, match="sh -c"),
    ):
        provisioner.provision_oh_my_pi()


def test_provision_xwayland_satellite_builds_it_from_source_as_root() -> None:
    # given a provisioner
    provisioner = Provisioner(Container("my-project"))

    # when provisioning xwayland-satellite
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_xwayland_satellite()

    # then a shell script runs as root in the container, fetching the latest
    # release tag, building it with cargo, installing the binary on the
    # default PATH, and purging the build dependencies
    assert exec_command.call_count == 1
    args = exec_command.call_args.args
    assert args[:3] == (0, 0, Path("/tmp"))
    assert args[3][:2] == ["sh", "-c"]
    script = args[3][2]
    assert "Supreeeme/xwayland-satellite" in script
    assert "command -v xwayland-satellite" in script
    assert "cargo build --release" in script
    assert "/usr/local/bin/xwayland-satellite" in script
    assert "apt-get purge" in script


def test_provision_xwayland_satellite_raises_when_the_install_fails() -> None:
    # given a provisioner and a failing build
    provisioner = Provisioner(Container("my-project"))

    # when provisioning xwayland-satellite
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError, match="sh -c"),
    ):
        provisioner.provision_xwayland_satellite()


def test_provision_pi_extensions_uses_the_given_binary_for_install() -> None:
    # given a provisioner, a resolved user, and oh-my-pi extensions
    provisioner = Provisioner(Container("my-project"))
    user = _provisioner_user()

    # when provisioning the extensions with the omp binary
    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        provisioner.provision_pi_extensions(user, ["@foo/bar"], binary="omp")

    # then `omp install` runs for the extension
    assert _exec_commands(exec_command) == [["omp", "install", "@foo/bar"]]


def test_provision_mise_adds_the_signed_apt_repo_and_installs_mise() -> None:
    # given a provisioner on a debian container, which has no mise package
    provisioner = Provisioner(Container("my-project"))

    # when provisioning mise
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_mise()

    # then mise's signing key is installed, the repository is added with
    # signed-by pointing at it, and mise is installed from it with apt
    assert add_op.call_args_list == [
        call(
            state_cls.return_value,
            files.directory,
            path="/etc/apt/keyrings",
            user="root",
            group="root",
            mode="755",
        ),
        call(
            state_cls.return_value,
            files.download,
            src="https://mise.jdx.dev/gpg-key.pub",
            dest="/etc/apt/keyrings/mise-archive-keyring.asc",
            user="root",
            group="root",
            mode="644",
        ),
        call(
            state_cls.return_value,
            apt.repo,
            src="deb [signed-by=/etc/apt/keyrings/mise-archive-keyring.asc] "
            "https://mise.jdx.dev/deb stable main",
            filename="mise",
        ),
        call(state_cls.return_value, apt.packages, packages=["mise"], update=True),
    ]


def test_provision_apt_repository_adds_the_signing_key_and_repo() -> None:
    # given a provisioner on a debian container and a vendor apt repository
    provisioner = Provisioner(Container("my-project"))
    repository = AptRepository(
        key_url="https://downloads.claude.ai/keys/claude-code.asc",
        keyring_path="/etc/apt/keyrings/claude-code.asc",
        repo="deb [signed-by=/etc/apt/keyrings/claude-code.asc] "
        "https://downloads.claude.ai/claude-code/apt/latest latest main",
        filename="claude-code",
    )

    # when provisioning the repository
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_apt_repository(repository)

    # then the keyring directory and signing key are installed, and the
    # repository is added with signed-by pointing at the key
    assert add_op.call_args_list == [
        call(
            state_cls.return_value,
            files.directory,
            path="/etc/apt/keyrings",
            user="root",
            group="root",
            mode="755",
        ),
        call(
            state_cls.return_value,
            files.download,
            src="https://downloads.claude.ai/keys/claude-code.asc",
            dest="/etc/apt/keyrings/claude-code.asc",
            user="root",
            group="root",
            mode="644",
        ),
        call(
            state_cls.return_value,
            apt.repo,
            src="deb [signed-by=/etc/apt/keyrings/claude-code.asc] "
            "https://downloads.claude.ai/claude-code/apt/latest latest main",
            filename="claude-code",
        ),
    ]


def test_provision_apt_repository_raises_when_the_session_fails() -> None:
    # given a provisioner and a failing provisioning session
    provisioner = Provisioner(Container("my-project"))
    repository = AptRepository(
        key_url="https://downloads.claude.ai/keys/claude-code.asc",
        keyring_path="/etc/apt/keyrings/claude-code.asc",
        repo="deb [signed-by=/etc/apt/keyrings/claude-code.asc] "
        "https://downloads.claude.ai/claude-code/apt/latest latest main",
        filename="claude-code",
    )

    # when provisioning the repository
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops", side_effect=PyinfraError("boom")),
        pytest.raises(ProvisioningError, match="boom"),
    ):
        provisioner.provision_apt_repository(repository)


def test_provision_mise_raises_when_the_repository_setup_fails() -> None:
    # given a provisioner and a failing provisioning session
    provisioner = Provisioner(Container("my-project"))

    # when provisioning mise
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops", side_effect=PyinfraError("boom")),
        pytest.raises(ProvisioningError, match="boom"),
    ):
        provisioner.provision_mise()


def test_ensure_paru_clones_reviews_and_builds_paru_bin_when_approved() -> None:
    # given a container without paru that has never cloned paru-bin, and a
    # user who approves the build after reviewing the PKGBUILD
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(Container, "run_command", side_effect=_container_without_paru()),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
    ):
        # when ensuring paru is present
        aur_builder.ensure_paru()

    # then paru-bin is cloned into paru's shared clone directory, its PKGBUILD
    # is shown, the reviewed commit is marked as seen the way paru does, and
    # it is built, all as the aur builder user
    exec_command.assert_has_calls(
        [
            call(
                1001,
                1001,
                Path("/home/aur"),
                [
                    "git",
                    "clone",
                    "https://aur.archlinux.org/paru-bin.git",
                    str(_CLONE),
                ],
                **_NON_INTERACTIVE,
            ),
            call(1001, 1001, _CLONE, ["cat", "PKGBUILD"], **_NON_INTERACTIVE),
            call(
                1001,
                1001,
                _CLONE,
                ["git", "update-ref", "AUR_SEEN", "HEAD"],
                **_NON_INTERACTIVE,
            ),
            call(
                1001,
                1001,
                _CLONE,
                ["makepkg", "-si", "--noconfirm"],
                **_NON_INTERACTIVE,
            ),
        ]
    )


def test_ensure_paru_updates_an_existing_clone_instead_of_recloning() -> None:
    # given a container without paru, whose shared paru cache already holds a
    # paru-bin clone, possibly reviewed from another container
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(
            Container,
            "run_command",
            side_effect=_container_without_paru(clone_exists=True),
        ),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
    ):
        # when ensuring paru is present
        aur_builder.ensure_paru()

    # then the existing clone is fast-forwarded, keeping its review marker,
    # rather than being removed and cloned afresh
    commands = _exec_commands(exec_command)
    assert commands[0] == ["git", "pull", "--ff-only"]
    assert [c for c in commands if c[:2] in (["rm", "-rf"], ["git", "clone"])] == []


def test_ensure_paru_builds_without_asking_when_head_was_already_reviewed() -> None:
    # given a container without paru, whose shared paru-bin clone was already
    # reviewed at its current commit
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(
            Container,
            "run_command",
            side_effect=_container_without_paru(
                clone_exists=True, seen="abc123", head="abc123"
            ),
        ),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("builtins.input") as input_,
    ):
        # when ensuring paru is present
        aur_builder.ensure_paru()

    # then the user is not asked again, nothing is shown for review, and
    # paru-bin is built
    input_.assert_not_called()
    assert _exec_commands(exec_command) == [
        ["git", "pull", "--ff-only"],
        ["makepkg", "-si", "--noconfirm"],
    ]


def test_ensure_paru_shows_only_the_changes_since_the_last_review() -> None:
    # given a container without paru, whose shared paru-bin clone was
    # reviewed at an earlier commit than its current one
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(
            Container,
            "run_command",
            side_effect=_container_without_paru(
                clone_exists=True, seen="abc123", head="def456"
            ),
        ),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
    ):
        # when ensuring paru is present
        aur_builder.ensure_paru()

    # then the diff since the reviewed commit is shown instead of the whole
    # PKGBUILD
    commands = _exec_commands(exec_command)
    assert ["git", "--no-pager", "diff", "AUR_SEEN", "HEAD"] in commands
    assert ["cat", "PKGBUILD"] not in commands


def test_ensure_paru_raises_without_building_when_the_user_declines() -> None:
    # given a container without paru, and a user who declines after
    # reviewing the PKGBUILD
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(Container, "run_command", side_effect=_container_without_paru()),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="n"),
        pytest.raises(ProvisioningError) as error,
    ):
        # when ensuring paru is present
        # then a clear error is raised
        aur_builder.ensure_paru()

    assert str(error.value) == (
        "The paru build was declined. Cannot install AUR packages."
    )

    # and the commit is neither marked as reviewed nor built
    commands = _exec_commands(exec_command)
    assert [c for c in commands if c[0] == "makepkg" or "update-ref" in c] == []


def test_ensure_paru_raises_without_asking_when_stdin_is_not_a_terminal() -> None:
    # given a container without paru whose PKGBUILD has never been reviewed,
    # and no terminal to review it on
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(Container, "run_command", side_effect=_container_without_paru()),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=False),
        patch("builtins.input") as input_,
        pytest.raises(ProvisioningError) as error,
    ):
        # when ensuring paru is present
        # then a clear error is raised instead of crashing on EOF
        aur_builder.ensure_paru()

    assert str(error.value) == (
        "The paru-bin PKGBUILD has not been reviewed. "
        "Run `ask converge` from a terminal to review it."
    )

    # and the user is not prompted, nor is the commit marked as reviewed or built
    input_.assert_not_called()
    commands = _exec_commands(exec_command)
    assert [c for c in commands if c[0] == "makepkg" or "update-ref" in c] == []


@pytest.mark.parametrize(
    ("failing_command", "expected_message"),
    [
        (
            "git",
            "`git clone https://aur.archlinux.org/paru-bin.git /home/aur/.cache/paru/clone/paru-bin` failed in container 'my-project' with exit status 128.",
        ),
        (
            "makepkg",
            "`makepkg -si --noconfirm` failed in container 'my-project' with exit status 128.",
        ),
    ],
)
def test_ensure_paru_reports_failing_build_steps(
    failing_command: str, expected_message: str
) -> None:
    # given a container without paru where one build step fails
    aur_builder = AurBuilder(Container("my-project"))

    def exec_command(
        uid: int, gid: int, cwd: Path, command: list[str], **kwargs: object
    ) -> int:
        return 128 if command[0] == failing_command else 0

    with (
        patch.object(Container, "run_command", side_effect=_container_without_paru()),
        patch.object(Container, "exec_command", side_effect=exec_command),
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
        pytest.raises(ProvisioningError) as error,
    ):
        # when ensuring paru is present
        aur_builder.ensure_paru()

    # then the error names the failing command and its exit status
    assert str(error.value) == expected_message


def test_install_packages_does_nothing_for_no_packages() -> None:
    # given no aur packages to install
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(AurBuilder, "provision_builder") as builder,
        patch.object(AurBuilder, "share_paru_cache") as cache,
        patch.object(AurBuilder, "ensure_paru") as paru,
        patch.object(Container, "exec_command") as exec_command,
    ):
        # when installing aur packages
        aur_builder.install_packages("arch", [])

    # then nothing is provisioned at all
    builder.assert_not_called()
    cache.assert_not_called()
    paru.assert_not_called()
    exec_command.assert_not_called()


def test_install_packages_raises_for_an_unsupported_distribution() -> None:
    # given a distribution AUR is not meaningful for
    aur_builder = AurBuilder(Container("my-project"))

    # when installing aur packages
    # then a clear error is raised
    with pytest.raises(ValueError, match="debian"):
        aur_builder.install_packages("debian", ["yay-bin"])


def test_install_packages_builds_the_builder_and_paru_then_installs() -> None:
    # given aur packages to install on arch
    aur_builder = AurBuilder(Container("my-project"))
    calls: list[str] = []
    with (
        patch.object(
            AurBuilder,
            "provision_builder",
            side_effect=lambda: calls.append("provision_builder"),
        ),
        patch.object(
            AurBuilder,
            "share_paru_cache",
            side_effect=lambda: calls.append("share_paru_cache"),
        ),
        patch.object(
            AurBuilder, "ensure_paru", side_effect=lambda: calls.append("ensure_paru")
        ),
        patch.object(
            Container,
            "run_command",
            side_effect=[_completed(0, "1001\n"), _completed(0, "1001\n")],
        ),
        patch.object(Container, "exec_command", return_value=0) as exec_command,
    ):
        # when installing aur packages
        aur_builder.install_packages("arch", ["yay-bin", "some-other-pkg"])

    # then the builder user, the shared paru cache and paru are ensured, in
    # that order, before installing the declared packages as the aur builder
    # user, interactively
    assert calls == ["provision_builder", "share_paru_cache", "ensure_paru"]
    exec_command.assert_called_once_with(
        1001,
        1001,
        Path("/home/aur"),
        ["paru", "-S", "--needed", "yay-bin", "some-other-pkg"],
        env=None,
        interactive=True,
    )


def test_pyinfra_echo_actually_prints_to_stdout() -> None:
    # given pyinfra's echo defaults to a no-op until something installs a real
    # one, which importing ask.provision (already done for this test module)
    # is responsible for doing

    # when echoing a message through pyinfra's own output API
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        echo("hello from pyinfra")

    # then the message is actually printed, rather than swallowed
    assert "hello from pyinfra" in buffer.getvalue()


def test_pyinfra_echo_prints_to_stderr_when_requested() -> None:
    # given a message pyinfra's command-output reader marks for stderr
    # when echoing it with err=True
    buffer = io.StringIO()
    with redirect_stderr(buffer):
        echo("stderr line", err=True)

    # then it is printed to stderr rather than stdout
    assert "stderr line" in buffer.getvalue()


def test_fix_bind_mount_ownership_chowns_ancestors_under_home() -> None:
    # given a provisioner, a resolved user, and bind mounts both under and
    # outside their home
    provisioner = Provisioner(Container("my-project"))
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    bind_mounts = [
        Path("/home/raniz/src/ask"),
        Path("/home/raniz/.cache/uv"),
        Path("/opt/foo"),
    ]

    # when fixing bind mount ownership
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops") as run_ops,
    ):
        provisioner.fix_bind_mount_ownership(bind_mounts, user)

    # then each ancestor under home is chowned to the resolved user, and the
    # mount outside home is left untouched
    add_op.assert_any_call(
        state_cls.return_value,
        files.directory,
        path="/home/raniz/src",
        user="raniz",
        group="raniz",
    )
    add_op.assert_any_call(
        state_cls.return_value,
        files.directory,
        path="/home/raniz/.cache",
        user="raniz",
        group="raniz",
    )
    run_ops.assert_called_once_with(state_cls.return_value)


def test_fix_bind_mount_ownership_enables_output_printing() -> None:
    # given a provisioner, a resolved user, and a bind mount under their home
    provisioner = Provisioner(Container("my-project"))
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    bind_mounts = [Path("/home/raniz/src/ask")]

    # when fixing bind mount ownership
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
    ):
        provisioner.fix_bind_mount_ownership(bind_mounts, user)

    # then the state is configured to print command output and input as it runs
    state = state_cls.return_value
    assert state.print_output is True
    assert state.print_input is True


def test_fix_bind_mount_ownership_does_nothing_when_no_mounts_under_home() -> None:
    # given a provisioner, a resolved user, and bind mounts entirely outside
    # their home
    provisioner = Provisioner(Container("my-project"))
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    bind_mounts = [Path("/opt/foo")]

    # when fixing bind mount ownership
    with (
        patch("ask.provision.Inventory") as inventory_cls,
        patch("ask.provision.run_ops") as run_ops,
    ):
        provisioner.fix_bind_mount_ownership(bind_mounts, user)

    # then no inventory is even built, and no operations are run
    inventory_cls.assert_not_called()
    run_ops.assert_not_called()


def test_ancestors_under_home_returns_the_immediate_parent() -> None:
    # given a bind-mounted path one level under home
    # when finding its ancestors under home
    ancestors = _ancestors_under_home(Path("/home/raniz/src/ask"), Path("/home/raniz"))

    # then only its immediate parent is returned
    assert ancestors == [Path("/home/raniz/src")]


def test_ancestors_under_home_returns_every_level_innermost_first() -> None:
    # given a bind-mounted path nested several levels under home
    # when finding its ancestors under home
    ancestors = _ancestors_under_home(
        Path("/home/raniz/.local/share/foo"), Path("/home/raniz")
    )

    # then every intermediate directory is returned, innermost first, excluding
    # home itself
    assert ancestors == [Path("/home/raniz/.local/share"), Path("/home/raniz/.local")]


def test_ancestors_under_home_returns_none_when_path_is_home() -> None:
    # given a path that is the home directory itself
    # when finding its ancestors under home
    ancestors = _ancestors_under_home(Path("/home/raniz"), Path("/home/raniz"))

    # then there are no ancestors to fix
    assert ancestors == []


def test_ancestors_under_home_returns_none_when_path_is_outside_home() -> None:
    # given a path that doesn't live under home at all
    # when finding its ancestors under home
    ancestors = _ancestors_under_home(Path("/opt/foo"), Path("/home/raniz"))

    # then nothing is returned, since ownership outside home isn't ours to fix
    assert ancestors == []


_USER = ResolvedUser(
    name="raniz",
    uid=1000,
    shell="zsh",
    group_name="raniz",
    gid=1000,
    extra_groups=[],
)


@pytest.mark.parametrize("failing_step", ["connect_all", "run_ops"])
def test_provisioning_reports_pyinfra_failures(failing_step: str) -> None:
    # given a provisioner whose pyinfra step fails
    provisioner = Provisioner(Container("my-project"))
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
        patch(
            f"ask.provision.{failing_step}",
            side_effect=PyinfraError("No hosts remaining!"),
        ),
        pytest.raises(ProvisioningError) as error,
    ):
        # when provisioning
        provisioner.provision_user(_USER)

    # then the error names the container and pyinfra's reason
    assert str(error.value) == (
        "Provisioning container 'my-project' failed: No hosts remaining!"
    )


def test_install_packages_reports_a_failing_paru_install() -> None:
    # given aur packages whose installation fails
    aur_builder = AurBuilder(Container("my-project"))
    with (
        patch.object(AurBuilder, "provision_builder"),
        patch.object(AurBuilder, "share_paru_cache"),
        patch.object(AurBuilder, "ensure_paru"),
        patch.object(
            Container,
            "run_command",
            side_effect=[_completed(0, "1001\n"), _completed(0, "1001\n")],
        ),
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError) as error,
    ):
        # when installing them
        aur_builder.install_packages("arch", ["yay-bin"])

    # then the error names the failing command and its exit status
    assert str(error.value) == (
        "`paru -S --needed yay-bin` failed in container 'my-project' "
        "with exit status 1."
    )


_MISE_USER = ResolvedUser(
    name="raniz",
    uid=1000,
    shell="zsh",
    group_name="raniz",
    gid=1000,
    extra_groups=[],
)


def _mise_project(tmp_path: Path) -> tuple[Path, list[Path]]:
    project_dir = tmp_path / "my-project"
    (project_dir / ".config" / "mise").mkdir(parents=True)
    (project_dir / "mise.toml").write_text('[tools]\nerlang = "29.1.1"\n')
    (project_dir / ".config" / "mise" / "config.toml").write_text(
        '[env]\n_.file = ".env"\n'
    )
    return project_dir, [Path(".config/mise/config.toml"), Path("mise.toml")]


def test_mise_trust_shows_the_config_and_trusts_it_when_approved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # given a project with two mise config files that were never trusted
    project_dir, config_files = _mise_project(tmp_path)

    # and a user on a terminal who approves them
    with (
        patch.object(Container, "get_trusted_config_digest", return_value=None),
        patch.object(Container, "set_trusted_config_digest") as set_digest,
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
    ):
        # when trusting the project's mise config
        MiseProvisioner(Container("my-project")).trust(
            project_dir, _MISE_USER, config_files
        )

    # then each file is shown for review
    assert capsys.readouterr().out == (
        "==> .config/mise/config.toml <==\n"
        '[env]\n_.file = ".env"\n'
        "\n"
        "==> mise.toml <==\n"
        '[tools]\nerlang = "29.1.1"\n'
        "\n"
    )

    # and each file is trusted by mise, as the user with their home directory,
    # from the project directory
    assert exec_command.call_args_list == [
        call(
            1000,
            1000,
            project_dir,
            ["mise", "trust", str(project_dir / ".config/mise/config.toml")],
            env={"HOME": "/home/raniz"},
            interactive=False,
        ),
        call(
            1000,
            1000,
            project_dir,
            ["mise", "trust", str(project_dir / "mise.toml")],
            env={"HOME": "/home/raniz"},
            interactive=False,
        ),
    ]

    # and the reviewed files are recorded as trusted on the container
    set_digest.assert_called_once_with("mise", config_digest(project_dir, config_files))


def test_mise_trust_does_nothing_when_the_config_was_already_trusted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # given a project whose mise config was trusted as it is now
    project_dir, config_files = _mise_project(tmp_path)
    digest = config_digest(project_dir, config_files)

    with (
        patch.object(Container, "get_trusted_config_digest", return_value=digest),
        patch.object(Container, "set_trusted_config_digest") as set_digest,
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("builtins.input") as input_,
    ):
        # when trusting the project's mise config
        MiseProvisioner(Container("my-project")).trust(
            project_dir, _MISE_USER, config_files
        )

    # then nothing is shown, asked, trusted or recorded
    assert capsys.readouterr().out == ""
    input_.assert_not_called()
    exec_command.assert_not_called()
    set_digest.assert_not_called()


def test_mise_trust_raises_without_trusting_when_the_user_declines(
    tmp_path: Path,
) -> None:
    # given a project with mise config that changed since it was last trusted
    project_dir, config_files = _mise_project(tmp_path)

    # and a user on a terminal who declines it
    with (
        patch.object(Container, "get_trusted_config_digest", return_value="old"),
        patch.object(Container, "set_trusted_config_digest") as set_digest,
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="n"),
        pytest.raises(ProvisioningError) as error,
    ):
        # when trusting the project's mise config
        MiseProvisioner(Container("my-project")).trust(
            project_dir, _MISE_USER, config_files
        )

    # then a clear error is raised, and nothing is trusted or recorded
    assert str(error.value) == (
        "The mise config was declined. Cannot install its tools."
    )
    exec_command.assert_not_called()
    set_digest.assert_not_called()


def test_mise_trust_raises_without_asking_when_not_on_a_terminal(
    tmp_path: Path,
) -> None:
    # given a project with mise config that was never trusted
    project_dir, config_files = _mise_project(tmp_path)

    # and no terminal to ask on
    with (
        patch.object(Container, "get_trusted_config_digest", return_value=None),
        patch.object(Container, "set_trusted_config_digest") as set_digest,
        patch.object(Container, "exec_command", return_value=0) as exec_command,
        patch("ask.provision.sys.stdin.isatty", return_value=False),
        patch("builtins.input") as input_,
        pytest.raises(ProvisioningError) as error,
    ):
        # when trusting the project's mise config
        MiseProvisioner(Container("my-project")).trust(
            project_dir, _MISE_USER, config_files
        )

    # then the error says how to review it, and nothing is asked, trusted or
    # recorded
    assert str(error.value) == (
        "The mise config has not been reviewed. "
        "Run `ask converge` from a terminal to review it."
    )
    input_.assert_not_called()
    exec_command.assert_not_called()
    set_digest.assert_not_called()


def test_mise_trust_reports_a_failing_mise_trust(tmp_path: Path) -> None:
    # given a project with mise config, approved by the user, that mise fails
    # to trust
    project_dir, config_files = _mise_project(tmp_path)
    with (
        patch.object(Container, "get_trusted_config_digest", return_value=None),
        patch.object(Container, "set_trusted_config_digest") as set_digest,
        patch.object(Container, "exec_command", return_value=1),
        patch("ask.provision.sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
        pytest.raises(ProvisioningError) as error,
    ):
        # when trusting the project's mise config
        MiseProvisioner(Container("my-project")).trust(
            project_dir, _MISE_USER, config_files
        )

    # then the error names the failing command, and nothing is recorded
    assert str(error.value) == (
        f"`mise trust {project_dir}/.config/mise/config.toml` failed in "
        "container 'my-project' with exit status 1."
    )
    set_digest.assert_not_called()


def test_mise_install_installs_the_tools_as_the_user_in_the_project(
    tmp_path: Path,
) -> None:
    # given a project directory
    project_dir = tmp_path / "my-project"

    with patch.object(Container, "exec_command", return_value=0) as exec_command:
        # when installing the project's mise tools
        MiseProvisioner(Container("my-project")).install(project_dir, _MISE_USER)

    # then mise installs them as the user with their home directory, from the
    # project directory
    exec_command.assert_called_once_with(
        1000,
        1000,
        project_dir,
        ["mise", "install"],
        env={"HOME": "/home/raniz"},
        interactive=False,
    )


def test_mise_install_reports_a_failing_mise_install(tmp_path: Path) -> None:
    # given a project whose tools mise fails to install
    project_dir = tmp_path / "my-project"
    with (
        patch.object(Container, "exec_command", return_value=1),
        pytest.raises(ProvisioningError) as error,
    ):
        # when installing the project's mise tools
        MiseProvisioner(Container("my-project")).install(project_dir, _MISE_USER)

    # then the error names the failing command
    assert str(error.value) == (
        "`mise install` failed in container 'my-project' with exit status 1."
    )


def test_provision_idle_shutdown_installs_the_watch_and_enables_the_timer() -> None:
    # given a provisioner and the resolved user that commands run as
    provisioner = Provisioner(Container("my-project"))
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="bash",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )

    # when provisioning the idle shutdown watch
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_idle_shutdown("arch", user)

    # then curl is installed for the watchdog script, the script and
    # the systemd units are put in place, systemd is reloaded, and the timer
    # is enabled and started
    state = state_cls.return_value
    calls = add_op.call_args_list
    assert calls[0] == call(state, pacman.packages, packages=["curl"])
    put_calls = [c for c in calls if c.args[1] == files.put]
    assert [(c.kwargs["dest"], c.kwargs["mode"]) for c in put_calls] == [
        ("/usr/local/bin/ask-idle-shutdown", "755"),
        ("/etc/systemd/system/ask-idle-shutdown.service", "644"),
        ("/etc/systemd/system/ask-idle-shutdown.timer", "644"),
    ]
    assert [c.kwargs["src"].getvalue() for c in put_calls] == [
        idle.shutdown_script(user),
        idle.service_unit(),
        idle.timer_unit(),
    ]
    assert calls[-2] == call(state, systemd.daemon_reload)
    assert calls[-1] == call(
        state,
        systemd.service,
        service="ask-idle-shutdown.timer",
        enabled=True,
        running=True,
    )


def test_provision_user_session_enables_lingering_for_the_user() -> None:
    # given a provisioner and the resolved user that commands run as
    provisioner = Provisioner(Container("my-project"))
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="bash",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )

    # when provisioning the user's systemd session
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_user_session(user)

    # then lingering is enabled, so the user's systemd manager runs from boot
    add_op.assert_called_once_with(
        state_cls.return_value,
        server.shell,
        commands=["loginctl enable-linger raniz"],
    )


def test_provision_instance_env_puts_the_profile_script_in_place() -> None:
    # given a provisioner
    provisioner = Provisioner(Container("my-project"))

    # when provisioning the instance's environment variables
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_instance_env({"EDITOR": "nvim"})

    # then the profile script exporting them is put in place for every login
    # shell
    add_op.assert_called_once_with(
        state_cls.return_value,
        files.put,
        src=ANY,
        dest="/etc/profile.d/ask.sh",
        user="root",
        group="root",
        mode="644",
    )
    assert add_op.call_args.kwargs["src"].getvalue() == profile_script(
        {"EDITOR": "nvim"}
    )


def test_provision_files_puts_each_file_with_its_content_and_metadata() -> None:
    # given a provisioner, a resolved user, and files with content, mode, user
    # and group, one under the user's home and one outside it
    provisioner = Provisioner(Container("my-project"))
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    managed = [
        ManagedFile(
            path=Path("/etc/motd"),
            content="hello\n",
            mode=0o644,
            user="root",
            group="root",
        ),
        ManagedFile(path=Path("/home/raniz/.profile"), content="export A=1\n"),
        ManagedFile(path=Path("/home/raniz/.config/ask/config.toml"), content="[x]\n"),
    ]
    # when provisioning those files
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_files(managed, user)

    # then each file is put with its content and, when set, mode, user and
    # group; the home file defaults to the container user and its group, and
    # missing parent directories under the home are created owned by the user
    assert add_op.call_args_list == [
        call(
            state_cls.return_value,
            files.directory,
            path="/home/raniz/.config",
            user="raniz",
            group="raniz",
        ),
        call(
            state_cls.return_value,
            files.directory,
            path="/home/raniz/.config/ask",
            user="raniz",
            group="raniz",
        ),
        call(
            state_cls.return_value,
            files.put,
            src=ANY,
            dest="/etc/motd",
            user="root",
            group="root",
            mode="0o644",
        ),
        call(
            state_cls.return_value,
            files.put,
            src=ANY,
            dest="/home/raniz/.profile",
            user="raniz",
            group="raniz",
        ),
        call(
            state_cls.return_value,
            files.put,
            src=ANY,
            dest="/home/raniz/.config/ask/config.toml",
            user="raniz",
            group="raniz",
        ),
    ]
    assert add_op.call_args_list[2].kwargs["src"].getvalue() == "hello\n"
    assert add_op.call_args_list[3].kwargs["src"].getvalue() == "export A=1\n"
    assert add_op.call_args_list[4].kwargs["src"].getvalue() == "[x]\n"


def test_provision_files_does_not_chown_parents_outside_the_home() -> None:
    # given a file outside the user's home in a directory that may not exist
    provisioner = Provisioner(Container("my-project"))
    user = _FILES_USER()
    managed = [ManagedFile(path=Path("/etc/ask/drop.conf"), content="x\n")]

    # when provisioning that file
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_files(managed, user)

    # then only the file is put; no directory operation chowns /etc or /etc/ask
    assert add_op.call_args_list == [
        call(state_cls.return_value, files.put, src=ANY, dest="/etc/ask/drop.conf")
    ]


def test_provision_files_keeps_an_explicit_owner_for_a_home_file() -> None:
    # given a file under the user's home with an explicit owner
    provisioner = Provisioner(Container("my-project"))
    user = ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )
    managed = [
        ManagedFile(
            path=Path("/home/raniz/.ssh/authorized_keys"),
            content="key\n",
            user="root",
        )
    ]

    # when provisioning that file
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_files(managed, user)

    # then the explicit owner wins over the home default, and the group still
    # defaults to the user's group
    assert add_op.call_args.kwargs["user"] == "root"
    assert add_op.call_args.kwargs["group"] == "raniz"


def _FILES_USER() -> ResolvedUser:
    return ResolvedUser(
        name="raniz",
        uid=1000,
        shell="zsh",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )


def test_provision_files_passes_the_mode_as_an_octal_string() -> None:
    # given a provisioner, a resolved user, and a file with mode 0o400
    provisioner = Provisioner(Container("my-project"))
    managed = [
        ManagedFile(
            path=Path("/home/raniz/.ssh/authorized_keys"), content="key\n", mode=0o400
        )
    ]

    # when provisioning that file
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.provision_files(managed, _FILES_USER())

    # then the mode is passed as "0o400", not the decimal-looking int 256:
    # pyinfra reads an int mode as its octal digits, so 256 would chmod 256
    assert add_op.call_args.kwargs["mode"] == "0o400"


def test_provision_files_does_nothing_without_files() -> None:
    # given a provisioner and no files
    provisioner = Provisioner(Container("my-project"))

    # when provisioning no files
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops") as run_ops,
    ):
        provisioner.provision_files([], _FILES_USER())

    # then no operation is added and no session runs
    add_op.assert_not_called()
    run_ops.assert_not_called()


def test_provision_files_reports_pyinfra_failures() -> None:
    # given a provisioner whose pyinfra run fails while putting a file
    provisioner = Provisioner(Container("my-project"))
    managed = [ManagedFile(path=Path("/etc/motd"), content="hello\n")]

    # when provisioning the file
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops", side_effect=PyinfraError("boom")),
        pytest.raises(
            ProvisioningError, match="Provisioning container 'my-project' failed"
        ),
    ):
        provisioner.provision_files(managed, _FILES_USER())


def test_remove_files_deletes_each_stale_file() -> None:
    # given a provisioner and files that a previous converge wrote but the
    # configuration no longer lists
    provisioner = Provisioner(Container("my-project"))

    # when removing those files
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops"),
    ):
        provisioner.remove_files([Path("/etc/old-motd"), Path("/home/raniz/.old")])

    # then each is marked not present
    assert add_op.call_args_list == [
        call(state_cls.return_value, files.file, path="/etc/old-motd", present=False),
        call(
            state_cls.return_value, files.file, path="/home/raniz/.old", present=False
        ),
    ]


def test_remove_files_does_nothing_without_files() -> None:
    # given a provisioner and no stale files
    provisioner = Provisioner(Container("my-project"))

    # when removing no files
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op") as add_op,
        patch("ask.provision.run_ops") as run_ops,
    ):
        provisioner.remove_files([])

    # then no operation is added and no session runs
    add_op.assert_not_called()
    run_ops.assert_not_called()


def test_provision_packages_logs_the_packages_being_installed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # given a provisioner targeting a named container
    provisioner = Provisioner(Container("my-project"))

    # when provisioning packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
        caplog.at_level(logging.DEBUG, logger="ask.provision"),
    ):
        provisioner.provision_packages("arch", ["uv", "python"])

    # then the package list is logged at debug level
    assert "uv" in caplog.text
    assert "python" in caplog.text


def test_remove_packages_logs_the_packages_being_removed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # given a provisioner targeting a named container
    provisioner = Provisioner(Container("my-project"))

    # when removing stale packages
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.add_op"),
        patch("ask.provision.run_ops"),
        caplog.at_level(logging.DEBUG, logger="ask.provision"),
    ):
        provisioner.remove_packages("arch", ["old-package"])

    # then the removed packages are logged at debug level
    assert "removing packages" in caplog.text
    assert "old-package" in caplog.text


def test_provision_session_logs_the_target_container(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # given a provisioner targeting a named container
    provisioner = Provisioner(Container("my-project"))

    # when opening a provisioning session
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.run_ops"),
        caplog.at_level(logging.DEBUG, logger="ask.provision"),
        provisioner.session(),
    ):
        pass

    # then the target container is logged at debug level
    assert "my-project" in caplog.text


def test_provision_taskfiles_runs_each_taskfile_in_one_session(tmp_path: Path) -> None:
    # given a provisioner and two taskfiles that each record their execution
    marker_a = tmp_path / "a.ran"
    marker_b = tmp_path / "b.ran"
    task_a = tmp_path / "a.py"
    task_b = tmp_path / "b.py"
    task_a.write_text(
        f"from pathlib import Path; Path({str(marker_a)!r}).write_text('a')\n"
    )
    task_b.write_text(
        f"from pathlib import Path; Path({str(marker_b)!r}).write_text('b')\n"
    )
    provisioner = Provisioner(Container("my-project"))

    # when provisioning the taskfiles
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all") as connect_all_mock,
        patch("ask.provision.run_ops") as run_ops_mock,
    ):
        state = state_cls.return_value
        state.inventory.get_active_hosts.return_value = [MagicMock()]
        provisioner.provision_taskfiles([task_a, task_b])

    # then both taskfiles were executed against the container's host, and the
    # session connected before running the accumulated operations once
    assert marker_a.read_text() == "a"
    assert marker_b.read_text() == "b"
    connect_all_mock.assert_called_once_with(state)
    run_ops_mock.assert_called_once_with(state)


def test_provision_taskfiles_does_nothing_without_taskfiles() -> None:
    # given a provisioner and no taskfiles
    provisioner = Provisioner(Container("my-project"))

    # when provisioning them
    with (
        patch("ask.provision.Inventory") as inventory_cls,
        patch("ask.provision.connect_all") as connect_all_mock,
        patch("ask.provision.run_ops") as run_ops_mock,
    ):
        provisioner.provision_taskfiles([])

    # then no provisioning session is opened at all
    inventory_cls.assert_not_called()
    connect_all_mock.assert_not_called()
    run_ops_mock.assert_not_called()


def test_provision_taskfiles_reports_a_failing_taskfile(tmp_path: Path) -> None:
    # given a provisioner and a taskfile that raises
    task = tmp_path / "boom.py"
    task.write_text("raise RuntimeError('boom')\n")
    provisioner = Provisioner(Container("my-project"))

    # when provisioning it
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.run_ops"),
        pytest.raises(ProvisioningError, match="boom"),
    ):
        state_cls.return_value.inventory.get_active_hosts.return_value = [MagicMock()]
        provisioner.provision_taskfiles([task])


def test_provision_taskfiles_reports_an_unreadable_taskfile(tmp_path: Path) -> None:
    # given a provisioner and a taskfile that does not exist
    provisioner = Provisioner(Container("my-project"))

    # when provisioning it
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State"),
        patch("ask.provision.connect_all"),
        patch("ask.provision.run_ops"),
        pytest.raises(ProvisioningError, match="cannot read taskfile"),
    ):
        provisioner.provision_taskfiles([tmp_path / "missing.py"])


def test_provision_taskfiles_reports_pyinfra_failures(tmp_path: Path) -> None:
    # given a provisioner and a taskfile raising a pyinfra error
    task = tmp_path / "fail.py"
    task.write_text(
        "from pyinfra.api.exceptions import PyinfraError\nraise PyinfraError('nope')\n"
    )
    provisioner = Provisioner(Container("my-project"))

    # when provisioning it
    with (
        patch("ask.provision.Inventory"),
        patch("ask.provision.State") as state_cls,
        patch("ask.provision.connect_all"),
        patch("ask.provision.run_ops"),
        pytest.raises(
            ProvisioningError, match="Provisioning container 'my-project' failed"
        ),
    ):
        state_cls.return_value.inventory.get_active_hosts.return_value = [MagicMock()]
        provisioner.provision_taskfiles([task])
