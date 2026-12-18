import pytest
from conftest import HOME, Vm

pytestmark = pytest.mark.vm

PROJECT = "my-project"
PROJECT_DIR = HOME / PROJECT
OTHER = "other-project"
OTHER_DIR = HOME / OTHER
FLAVOR = HOME / ".config" / "ask" / "flavors" / "default.toml"

# One local and one global volume declared in the manifest
MANIFEST = """\
[[volumes]]
name = "data"
target = "/var/lib/data"

[[volumes]]
name = "shared"
target = "~/.local/share/shared"
global = true
"""


def _volume_names(vm: Vm) -> list[str]:
    result = vm.run(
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
        ]
    )
    result.check_returncode()
    return sorted(result.stdout.split())


def _volume_devices(vm: Vm, instance: dict) -> list[str]:
    return sorted(
        name for name in (instance.get("devices") or {}) if name.startswith("volume-")
    )


def _container(vm: Vm, name: str) -> dict:
    [instance] = vm.instances(name)
    return instance


def test_create_attaches_local_and_global_volumes(vm: Vm) -> None:
    # given a project whose manifest declares a local and a global volume
    vm.run(["mkdir", str(PROJECT_DIR)]).check_returncode()
    vm.write_file(PROJECT_DIR / "ask.toml", MANIFEST)

    # when creating the ask
    result = vm.ask("create", cwd=PROJECT_DIR)

    # then the container is running, both volumes exist in the default pool
    # (the local one prefixed with the ask's name, the global one as-is), and
    # both are attached under volume-* devices at their targets
    assert result.returncode == 0
    instance = _container(vm, PROJECT)
    assert (
        instance["status"],
        "__my-project__data" in _volume_names(vm),
        "shared" in _volume_names(vm),
        _volume_devices(vm, instance),
    ) == (
        "Running",
        True,
        True,
        [
            "volume-__my-project__data-var-lib-data",
            "volume-shared-home-tester--local-share-shared",
        ],
    )


def test_volumes_persist_data_across_destroy_and_recreate(vm: Vm) -> None:
    # given a running ask with a local volume
    vm.run(["mkdir", str(PROJECT_DIR)]).check_returncode()
    vm.write_file(PROJECT_DIR / "ask.toml", MANIFEST)
    vm.ask("create", cwd=PROJECT_DIR).check_returncode()

    # when writing into the local and global volume mounts inside the container
    vm.ask(
        "exec",
        "bash",
        "-c",
        "echo local > /var/lib/data/local.txt && echo shared > ~/.local/share/shared/shared.txt",
        cwd=PROJECT_DIR,
    ).check_returncode()

    # and destroying and recreating the ask
    vm.ask("destroy", cwd=PROJECT_DIR).check_returncode()
    vm.ask("create", cwd=PROJECT_DIR).check_returncode()

    # then the files are still there: the volumes outlived the container
    # because they live in the storage pool, not on the container
    local = vm.ask("exec", "cat", "/var/lib/data/local.txt", cwd=PROJECT_DIR)
    shared = vm.ask("exec", "cat", "~/.local/share/shared/shared.txt", cwd=PROJECT_DIR)
    assert (local.returncode, local.stdout, shared.returncode, shared.stdout) == (
        0,
        "local\n",
        0,
        "shared\n",
    )


def test_global_volume_is_shared_between_asks(vm: Vm) -> None:
    # given two asks declaring the same global volume
    for directory in (PROJECT_DIR, OTHER_DIR):
        vm.run(["mkdir", str(directory)]).check_returncode()
        vm.write_file(directory / "ask.toml", MANIFEST)
    vm.ask("create", cwd=PROJECT_DIR).check_returncode()
    vm.ask("create", cwd=OTHER_DIR).check_returncode()

    # when writing through the first ask's mount
    vm.ask(
        "exec",
        "bash",
        "-c",
        "echo from-first > ~/.local/share/shared/note.txt",
        cwd=PROJECT_DIR,
    ).check_returncode()

    # then the second ask sees the same data, and there is still a single
    # shared volume in the pool
    result = vm.ask("exec", "cat", "~/.local/share/shared/note.txt", cwd=OTHER_DIR)
    volumes = [v for v in _volume_names(vm) if v == "shared"]
    assert (result.returncode, result.stdout, volumes) == (
        0,
        "from-first\n",
        ["shared"],
    )


def test_local_volumes_are_not_shared_between_asks(vm: Vm) -> None:
    # given two asks declaring the same local volume name
    for directory in (PROJECT_DIR, OTHER_DIR):
        vm.run(["mkdir", str(directory)]).check_returncode()
        vm.write_file(directory / "ask.toml", MANIFEST)
    vm.ask("create", cwd=PROJECT_DIR).check_returncode()
    vm.ask("create", cwd=OTHER_DIR).check_returncode()

    # when writing through the first ask's local volume
    vm.ask(
        "exec",
        "bash",
        "-c",
        "echo mine > /var/lib/data/note.txt",
        cwd=PROJECT_DIR,
    ).check_returncode()

    # then the second ask has its own, separate local volume: the file is
    # gone and the pool holds both prefixed volumes
    result = vm.ask("exec", "cat", "/var/lib/data/note.txt", cwd=OTHER_DIR)
    assert (
        result.returncode,
        "__my-project__data" in _volume_names(vm),
        "__other-project__data" in _volume_names(vm),
    ) == (1, True, True)


def test_create_seeds_a_volume_with_initial_copy(vm: Vm) -> None:
    # given a project without volumes and content in the container at /data
    vm.run(["mkdir", str(PROJECT_DIR)]).check_returncode()
    vm.write_file(PROJECT_DIR / "ask.toml", "")
    vm.ask("create", cwd=PROJECT_DIR).check_returncode()
    vm.run(["incus", "exec", PROJECT, "--", "mkdir", "-p", "/data"]).check_returncode()
    vm.run(
        ["incus", "exec", PROJECT, "--", "tee", "/data/motd"],
        input="seeded by initial_copy\n",
    ).check_returncode()
    vm.ask("stop", cwd=PROJECT_DIR).check_returncode()

    # when enabling initial_copy and converging the volume attachment
    vm.write_file(
        PROJECT_DIR / "ask.toml",
        '[[volumes]]\nname = "seeded"\ntarget = "/data"\ninitial_copy = true\n',
    )
    result = vm.ask("converge", cwd=PROJECT_DIR)

    # then the container content is copied into the volume mount
    content = vm.ask("exec", "cat", "/data/motd", cwd=PROJECT_DIR)
    assert (result.returncode, content.returncode, content.stdout) == (
        0,
        0,
        "seeded by initial_copy\n",
    )


def test_converge_detaches_a_volume_removed_from_the_manifest(vm: Vm) -> None:
    # given an ask created with a local and a global volume
    vm.run(["mkdir", str(PROJECT_DIR)]).check_returncode()
    vm.write_file(PROJECT_DIR / "ask.toml", MANIFEST)
    vm.ask("create", cwd=PROJECT_DIR).check_returncode()

    # when the local volume is removed from the manifest and ask converges
    vm.write_file(
        PROJECT_DIR / "ask.toml",
        '[[volumes]]\nname = "shared"\ntarget = "~/.local/share/shared"\nglobal = true\n',
    )
    result = vm.ask("converge", cwd=PROJECT_DIR)

    # then the local volume's device is detached; the volume itself stays in
    # the pool, as does the still-configured global one's device
    instance = _container(vm, PROJECT)
    assert (
        result.returncode,
        _volume_devices(vm, instance),
        "__my-project__data" in _volume_names(vm),
        "shared" in _volume_names(vm),
    ) == (
        0,
        ["volume-shared-home-tester--local-share-shared"],
        True,
        True,
    )
