from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from ask import tool_runner
from ask.agent import Agent, AgentError, AgentSettings, AgentTable
from ask.config import (
    BindMount,
    ConfigError,
    Flavor,
    Layer,
    LayerWhen,
    ManagedFile,
    Services,
    Volume,
)
from ask.ide import Ide
from ask.incus import Mount
from ask.manifest import (
    LayerMatch,
    Manifest,
    ResolvedManifest,
    VolumeMount,
    load,
    volume_name_for,
)
from ask.tool_manager import Mise
from ask.tool_runner import Just
from ask.user import ResolvedUser


def _manifest_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "ask.toml"
    path.write_text(text)
    return path


def test_load_defaults_an_empty_manifest(tmp_path: Path) -> None:
    # given an empty manifest file
    manifest_path = _manifest_file(tmp_path, "")

    # when loading the manifest
    manifest = load(manifest_path)

    # then it has no packages, bind mounts or tool managers
    assert manifest == Manifest(packages=[], bind_mounts=[], tool_managers=[])


def test_load_reads_packages_from_toml(tmp_path: Path) -> None:
    # given a manifest file declaring packages
    manifest_path = _manifest_file(tmp_path, 'packages = ["uv", "python"]\n')

    # when loading the manifest
    manifest = load(manifest_path)

    # then the packages are read as a plain list, in order
    assert manifest == Manifest(packages=["uv", "python"])


def test_load_reads_bind_mounts_from_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a manifest file declaring bind_mounts, one using a home-relative path
    monkeypatch.setenv("HOME", str(tmp_path))
    manifest_path = _manifest_file(tmp_path, 'bind_mounts = ["~/foo", "/abs/path"]\n')

    # when loading the manifest
    manifest = load(manifest_path)

    # then each path is read, with "~" expanded against the home directory
    assert manifest == Manifest(
        bind_mounts=[
            BindMount(source=tmp_path / "foo"),
            BindMount(source=Path("/abs/path")),
        ]
    )


def test_load_reads_bind_mount_tables_from_toml(tmp_path: Path) -> None:
    # given a manifest file declaring a bind mount table
    manifest_path = _manifest_file(
        tmp_path,
        'bind_mounts = [{ source = "/srv/data", target = "/data", readonly = true }]\n',
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then the table is read
    assert manifest == Manifest(
        bind_mounts=[
            BindMount(source=Path("/srv/data"), target=Path("/data"), readonly=True)
        ]
    )


def test_load_reads_services_from_toml(tmp_path: Path) -> None:
    # given a manifest file declaring services
    manifest_path = _manifest_file(
        tmp_path,
        'services."sshd.service" = "enabled"\nservices."man-db.timer" = "disabled"\n',
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then the services are read as system services
    assert manifest == Manifest(
        services=Services(
            system={"sshd.service": "enabled", "man-db.timer": "disabled"}
        )
    )


def test_load_reads_user_services_from_the_user_sub_table(tmp_path: Path) -> None:
    # given a manifest declaring system and per-user services
    manifest_path = _manifest_file(
        tmp_path,
        '[services]\n"sshd.service" = "enabled"\n[services.user]\n"podman.socket" = "enabled"\n',
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then the user services are split into the user table
    assert manifest == Manifest(
        services=Services(
            system={"sshd.service": "enabled"}, user={"podman.socket": "enabled"}
        )
    )


def test_load_reads_tool_managers_from_toml(tmp_path: Path) -> None:
    # given a manifest file opting into mise
    manifest_path = _manifest_file(tmp_path, 'tool_managers = ["mise"]\n')

    # when loading the manifest
    manifest = load(manifest_path)

    # then the tool manager is read
    assert manifest == Manifest(tool_managers=["mise"])


def test_load_reads_tool_runners_from_toml(tmp_path: Path) -> None:
    # given a manifest file opting into just
    manifest_path = _manifest_file(tmp_path, 'tool_runners = ["just"]\n')

    # when loading the manifest
    manifest = load(manifest_path)

    # then the tool runner is read
    assert manifest == Manifest(tool_runners=["just"])


def test_load_reads_make_from_toml(tmp_path: Path) -> None:
    # given a manifest file opting into make
    manifest_path = _manifest_file(tmp_path, 'tool_runners = ["make"]\n')

    # when loading the manifest
    manifest = load(manifest_path)

    # then make is accepted as a tool runner
    assert manifest == Manifest(tool_runners=["make"])


def test_load_reads_task_from_toml(tmp_path: Path) -> None:
    # given a manifest file opting into Task
    manifest_path = _manifest_file(tmp_path, 'tool_runners = ["task"]\n')

    # when loading the manifest
    manifest = load(manifest_path)

    # then task is accepted as a tool runner
    assert manifest == Manifest(tool_runners=["task"])


@pytest.mark.parametrize("name", ["unknown"])
def test_load_rejects_unsupported_tool_runners(tmp_path: Path, name: str) -> None:
    # given a manifest file opting into an unsupported tool runner
    manifest_path = _manifest_file(tmp_path, f'tool_runners = ["{name}"]\n')

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then all supported runners are reported as known
    assert error.value.problems == [
        f"tool_runners.0: unknown tool runner {name!r} (known: just, make, task)"
    ]


def test_load_rejects_removing_tool_runners(tmp_path: Path) -> None:
    # given a manifest file removing a tool runner with the "-" prefix
    manifest_path = _manifest_file(tmp_path, 'tool_runners = ["-just"]\n')

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the removal is reported, since runners are project-only opt-ins
    assert error.value.problems == [
        (
            "tool_runners.0: tool runners are only enabled by ask.toml and "
            "cannot be removed with '-'"
        )
    ]


def test_load_reads_scripts_from_toml(tmp_path: Path) -> None:
    # given a manifest file declaring scripts
    manifest_path = _manifest_file(
        tmp_path, '[scripts]\ntest = "pytest"\nlint = "ruff check"\n'
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then the scripts are read as a dict of command strings
    assert manifest.scripts == {"test": "pytest", "lint": "ruff check"}


def test_load_rejects_an_empty_script_command(tmp_path: Path) -> None:
    # given a manifest file declaring a script with an empty command
    manifest_path = _manifest_file(tmp_path, '[scripts]\ntest = ""\n')

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the empty command is reported against the scripts table
    assert error.value.problems == [
        "scripts: script command cannot be empty for script 'test'"
    ]


def test_load_reads_environment_variables_from_toml(tmp_path: Path) -> None:
    # given a manifest file setting one variable and removing another
    manifest_path = _manifest_file(
        tmp_path, 'env = { EDITOR = "nvim", PAGER = false }\n'
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then both are read
    assert manifest == Manifest(env={"EDITOR": "nvim", "PAGER": False})


def test_load_rejects_keys_that_belong_to_flavors_and_layers(tmp_path: Path) -> None:
    # given a manifest file declaring keys that only flavours and their layers have
    manifest_path = _manifest_file(
        tmp_path,
        'distribution = "arch"\nlayers = ["base"]\nagents = { claude = true }\norder = 1\n',
    )

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then each of them is reported as an unknown key
    assert error.value.problems == [
        "distribution: unknown key",
        "layers: unknown key",
        "agents: unknown key",
        "order: unknown key",
    ]


def test_load_rejects_packages_keyed_by_distribution(tmp_path: Path) -> None:
    # given a manifest file declaring packages per distribution
    manifest_path = _manifest_file(tmp_path, 'packages.arch = ["zsh"]\n')

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the packages are reported as not being a list
    assert error.value.problems == ["packages: Input should be a valid list"]


def test_load_reports_syntax_errors_as_config_errors(tmp_path: Path) -> None:
    # given a manifest file with a syntax error
    manifest_path = _manifest_file(tmp_path, "packages = \n")

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the error names the file
    assert error.value.path == manifest_path


def test_load_reports_every_wrongly_typed_value(tmp_path: Path) -> None:
    # given a manifest file with several wrongly typed values
    manifest_path = _manifest_file(
        tmp_path,
        'packages = ["git", 2]\nbind_mounts = "~/foo"\ntool_managers = 1\n'
        "tool_runners = 1\n",
    )

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then all of them are reported together
    assert error.value.problems == [
        "packages.1: Input should be a valid string",
        "bind_mounts: Input should be a valid list",
        "tool_managers: Input should be a valid list",
        "tool_runners: Input should be a valid list",
    ]


def test_load_rejects_removing_tool_managers(tmp_path: Path) -> None:
    # given a manifest file removing a tool manager with the "-" prefix
    manifest_path = _manifest_file(tmp_path, 'tool_managers = ["-mise"]\n')

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the removal is reported, since there is nothing to remove it from
    assert error.value.problems == [
        (
            "tool_managers.0: tool managers are only enabled by ask.toml and "
            "cannot be removed with '-'"
        )
    ]


def test_load_rejects_unknown_tool_managers(tmp_path: Path) -> None:
    # given a manifest file opting into a tool manager ask doesn't support
    manifest_path = _manifest_file(tmp_path, 'tool_managers = ["mise", "asdf"]\n')

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the unsupported one is reported along with the supported ones
    assert error.value.problems == [
        "tool_managers.1: unknown tool manager 'asdf' (known: mise)"
    ]


def test_load_reads_files_from_toml(tmp_path: Path) -> None:
    # given a manifest file declaring files with content, mode, owner and group
    manifest_path = _manifest_file(
        tmp_path,
        """[[files]]
path = "/etc/motd"
content = "hello\\n"
mode = 0o644
user = "raniz"
group = "raniz"
""",
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then the files are read
    assert manifest.files == [
        ManagedFile(
            path=Path("/etc/motd"),
            content="hello\n",
            mode=0o644,
            user="raniz",
            group="raniz",
        )
    ]


def test_load_rejects_a_manifest_file_without_content(tmp_path: Path) -> None:
    # given a manifest declaring a file without content
    manifest_path = _manifest_file(tmp_path, '[[files]]\npath = "/etc/motd"\n')

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the missing content is reported at the file's location
    assert error.value.problems == ["files.0.content: Field required"]


def test_files_applies_layers_before_the_project() -> None:
    # given a manifest with its own file, and a flavour layer with another
    layer_file = ManagedFile(path=Path("/layer/file"), content="layer\n")
    project_file = ManagedFile(path=Path("/project/file"), content="project\n")
    resolved = _resolved(
        {"base": Layer(files=[layer_file])}, Manifest(files=[project_file])
    )

    # when resolving the files
    # then the layer's files come first, then the manifest's
    assert resolved.files == [layer_file, project_file]


def test_files_later_layers_override_earlier_ones_for_the_same_path() -> None:
    # given a base layer and a later layer both writing the same path, and a
    # manifest writing another path
    base_file = ManagedFile(path=Path("/etc/motd"), content="base\n")
    override = ManagedFile(path=Path("/etc/motd"), content="override\n", mode=0o600)
    project_file = ManagedFile(path=Path("/etc/issue"), content="project\n")
    resolved = _resolved(
        {"base": Layer(files=[base_file]), "extra": Layer(order=1, files=[override])},
        Manifest(files=[project_file]),
    )

    # when resolving the files
    # then the later entry wins for the shared path and keeps its position,
    # and the manifest's file follows
    assert resolved.files == [override, project_file]


def test_files_leaves_out_layers_that_are_not_applied(tmp_path: Path) -> None:
    # given a flavour with a base layer and a layer applying to a file the
    # project doesn't contain, each writing a file
    (tmp_path / "Cargo.toml").write_text("")
    base_file = ManagedFile(path=Path("/base/file"), content="base\n")
    skipped_file = ManagedFile(path=Path("/skipped/file"), content="skipped\n")
    resolved = _resolved(
        {
            "base": Layer(files=[base_file]),
            "python": Layer(
                when=LayerWhen(files=["pyproject.toml"]), files=[skipped_file]
            ),
        }
    )

    # when resolving the files
    # then only the applied layer's file is included
    assert resolved.files == [base_file]


_NO_PROJECT_FILES = Path("/nonexistent-project")


def _resolved(
    layers: dict[str, Layer],
    manifest: Manifest | None = None,
    project_dir: Path = _NO_PROJECT_FILES,
) -> ResolvedManifest:
    flavor = Flavor(distribution="arch", layers=layers)
    return ResolvedManifest(manifest or Manifest(), flavor, "test", project_dir)


def test_layer_names_applies_the_base_layer_first() -> None:
    # given a flavour declaring an unconditional layer with a lower order before
    # its base layer
    resolved = _resolved({"python": Layer(order=-5), "base": Layer()})

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then the base layer comes first
    assert layer_names == ["base", "python"]


def test_layer_names_applies_layers_whose_files_exist_in_the_project(
    tmp_path: Path,
) -> None:
    # given a project containing a pyproject.toml
    (tmp_path / "pyproject.toml").write_text("")

    # and a flavour with a layer applying to either of two files, one of them
    # being pyproject.toml
    resolved = _resolved(
        {"python": Layer(when=LayerWhen(files=["setup.py", "pyproject.toml"]))},
        project_dir=tmp_path,
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then the layer is applied
    assert layer_names == ["python"]


def test_layer_names_skips_layers_whose_files_do_not_exist_in_the_project(
    tmp_path: Path,
) -> None:
    # given a project containing only a Cargo.toml
    (tmp_path / "Cargo.toml").write_text("")

    # and a flavour with a base layer and a layer applying to pyproject.toml
    resolved = _resolved(
        {
            "base": Layer(),
            "python": Layer(when=LayerWhen(files=["pyproject.toml"])),
        },
        project_dir=tmp_path,
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then only the base layer is applied
    assert layer_names == ["base"]


def test_layer_names_only_matches_files_directly_in_the_project(
    tmp_path: Path,
) -> None:
    # given a project containing pyproject.toml only in a subdirectory
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "pyproject.toml").write_text("")

    # and a flavour with a layer applying to pyproject.toml
    resolved = _resolved(
        {"python": Layer(when=LayerWhen(files=["pyproject.toml"]))},
        project_dir=tmp_path,
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then the layer is not applied
    assert layer_names == []


def test_layer_names_applies_layers_whose_path_matches_the_project(
    tmp_path: Path,
) -> None:
    # given a project under a path matching a layer's path glob
    project = tmp_path / "work" / "my-project"
    project.mkdir(parents=True)

    # and a flavour with a base layer and a layer applying to that path glob
    resolved = _resolved(
        {
            "base": Layer(),
            "work": Layer(when=LayerWhen(path=["**/work/*"])),
        },
        project_dir=project,
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then the path-matched layer is applied
    assert layer_names == ["base", "work"]


def test_layer_names_skips_layers_whose_path_does_not_match_the_project(
    tmp_path: Path,
) -> None:
    # given a project outside the layer's path glob
    project = tmp_path / "play" / "my-project"
    project.mkdir(parents=True)

    # and a flavour with a base layer and a layer applying to another path glob
    resolved = _resolved(
        {
            "base": Layer(),
            "work": Layer(when=LayerWhen(path=["**/work/*"])),
        },
        project_dir=project,
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then only the base layer is applied
    assert layer_names == ["base"]


def test_layer_names_applies_a_layer_when_either_condition_matches(
    tmp_path: Path,
) -> None:
    # given a project containing a pyproject.toml but not matching the path glob
    project = tmp_path / "play" / "my-project"
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text("")

    # and a layer with both a file and a path condition
    resolved = _resolved(
        {
            "python": Layer(
                when=LayerWhen(files=["pyproject.toml"], path=["**/work/*"])
            ),
        },
        project_dir=project,
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then the file condition alone applies the layer
    assert layer_names == ["python"]


def test_layer_names_applies_a_layer_when_only_its_path_matches(
    tmp_path: Path,
) -> None:
    # given a project without a pyproject.toml but matching the path glob
    project = tmp_path / "work" / "my-project"
    project.mkdir(parents=True)

    # and a layer with both a file and a path condition
    resolved = _resolved(
        {
            "python": Layer(
                when=LayerWhen(files=["pyproject.toml"], path=["**/work/*"])
            ),
        },
        project_dir=project,
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then the path condition alone applies the layer
    assert layer_names == ["python"]


def test_layer_matches_reports_the_matching_files_and_paths(
    tmp_path: Path,
) -> None:
    # given a project with a pyproject.toml whose path matches one of two globs
    project = tmp_path / "work" / "my-project"
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text("")

    # and a layer with file conditions, matching and non-matching path globs,
    # and a second always-applied layer
    resolved = _resolved(
        {
            "base": Layer(),
            "python": Layer(
                when=LayerWhen(
                    files=["pyproject.toml", "uv.lock"],
                    path=["**/other/*", "**/work/*"],
                )
            ),
        },
        project_dir=project,
    )

    # when resolving which conditions matched each layer
    matches = resolved.layer_matches

    # then the always layer has no match and the conditional layer lists the
    # matching file and path
    assert matches == {
        "base": None,
        "python": LayerMatch(files=["pyproject.toml"], paths=["**/work/*"]),
    }


def test_layer_names_orders_layers_by_order_keeping_declaration_order_for_ties() -> (
    None
):
    # given a flavour declaring unconditional layers with and without an order
    resolved = _resolved(
        {
            "late": Layer(order=10),
            "first": Layer(),
            "second": Layer(),
            "early": Layer(order=-1),
        }
    )

    # when resolving the names of the applied layers
    layer_names = resolved.layer_names

    # then they are sorted by order, layers with the same order keeping the
    # order they were declared in
    assert layer_names == ["early", "first", "second", "late"]


def test_bind_mounts_applies_layers_before_the_project() -> None:
    # given a manifest with its own bind mount, and a flavour layer with another
    manifest = Manifest(bind_mounts=[BindMount(source=Path("/project/mount"))])
    resolved = _resolved(
        {"python": Layer(bind_mounts=[BindMount(source=Path("/layer/mount"))])},
        manifest,
    )

    # when resolving the full set of bind mounts
    mounts = resolved.bind_mounts

    # then the layer-level mounts come first, followed by the project-level ones
    assert mounts == [
        BindMount(source=Path("/layer/mount")),
        BindMount(source=Path("/project/mount")),
    ]


def test_bind_mounts_merges_duplicates() -> None:
    # given a manifest and two layers all mounting the same path, and one layer
    # mounting another path as well
    shared = BindMount(source=Path("/shared"))
    base = BindMount(source=Path("/base"))
    manifest = Manifest(bind_mounts=[shared])
    resolved = _resolved(
        {
            "base": Layer(bind_mounts=[shared, base]),
            "python": Layer(bind_mounts=[shared]),
        },
        manifest,
    )

    # when resolving the full set of bind mounts
    mounts = resolved.bind_mounts

    # then each path is mounted once, at its first position
    assert mounts == [shared, base]


def test_bind_mounts_leaves_out_layers_that_are_not_applied(tmp_path: Path) -> None:
    # given a flavour with a base layer and a layer applying to a file the
    # project doesn't contain, both mounting a path
    resolved = _resolved(
        {
            "base": Layer(bind_mounts=[BindMount(source=Path("/base"))]),
            "python": Layer(
                bind_mounts=[BindMount(source=Path("/python"))],
                when=LayerWhen(files=["pyproject.toml"]),
            ),
        },
        project_dir=tmp_path,
    )

    # when resolving the full set of bind mounts
    mounts = resolved.bind_mounts

    # then only the applied layer's path is mounted
    assert mounts == [BindMount(source=Path("/base"))]


def test_load_reads_volumes_from_toml(tmp_path: Path) -> None:
    # given a manifest file declaring local and global volumes
    manifest_path = _manifest_file(
        tmp_path,
        '[[volumes]]\nname = "data"\ntarget = "/data"\n[[volumes]]\nname = "shared"\ntarget = "~/.local/share"\nglobal = true\n',
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then the volumes are read, with `global` mapped to shared
    assert manifest.volumes == [
        Volume(name="data", target=Path("/data")),
        Volume(name="shared", target=Path("~/.local/share"), shared=True),
    ]


def test_load_reads_volume_initial_copy_from_toml(tmp_path: Path) -> None:
    # given a manifest declaring a volume with initial_copy enabled, and one
    # without it
    manifest_path = _manifest_file(
        tmp_path,
        '[[volumes]]\nname = "seeded"\ntarget = "/data"\ninitial_copy = true\n[[volumes]]\nname = "plain"\ntarget = "/plain"\n',
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then initial_copy is read as a boolean, defaulting to false
    assert manifest.volumes == [
        Volume(name="seeded", target=Path("/data"), initial_copy=True),
        Volume(name="plain", target=Path("/plain")),
    ]


def test_load_rejects_a_non_boolean_volume_initial_copy(tmp_path: Path) -> None:
    # given a manifest with a volume whose initial_copy is not a boolean
    manifest_path = _manifest_file(
        tmp_path,
        '[[volumes]]\nname = "data"\ntarget = "/data"\ninitial_copy = "/srv/seed"\n',
    )

    # when loading the manifest
    with pytest.raises(ConfigError) as error:
        load(manifest_path)

    # then the value is reported
    assert error.value.problems == [
        "volumes.0.initial_copy: Input should be a valid boolean"
    ]


def test_volumes_merges_layers_before_the_manifest() -> None:
    # given a layer volume and a manifest volume
    resolved = _resolved(
        {"base": Layer(volumes=[Volume(name="layer-vol", target=Path("/layer"))])},
        Manifest(volumes=[Volume(name="project-vol", target=Path("/project"))]),
    )

    # when resolving the full set of volumes
    # then the layer volume comes first, followed by the manifest's
    assert resolved.volumes == [
        Volume(name="layer-vol", target=Path("/layer")),
        Volume(name="project-vol", target=Path("/project")),
    ]


def test_volumes_deduplicates_identical_entries_across_layers() -> None:
    # given the same volume declared in two layers
    volume = Volume(name="data", target=Path("/data"))
    resolved = _resolved(
        {"base": Layer(volumes=[volume]), "extra": Layer(volumes=[volume])},
    )

    # when resolving the full set of volumes
    # then it appears once
    assert resolved.volumes == [volume]


def test_volume_name_for_keeps_global_volume_names() -> None:
    # given a global volume
    volume = Volume(name="shared", target=Path("/shared"), shared=True)

    # when deriving its Incus volume name
    # then the name is used as-is, shared between asks
    assert volume_name_for("my-project", volume) == "shared"


def test_volume_name_for_prefixes_local_volume_names_with_the_ask_name() -> None:
    # given a local volume
    volume = Volume(name="data", target=Path("/data"))

    # when deriving its Incus volume name
    # then the ask's name prefixes it
    assert volume_name_for("my-project", volume) == "__my-project__data"


def test_volumes_for_resolves_names_and_expands_targets_against_the_container_home() -> (
    None
):
    # given local and global volumes, one with a "~" target
    resolved = _resolved(
        {},
        Manifest(
            volumes=[
                Volume(name="data", target=Path("/data")),
                Volume(name="dot-local", target=Path("~/.local"), shared=True),
            ]
        ),
    )

    # when resolving the volume mounts for an ask and its container user
    mounts = resolved.volumes_for(_user(), "my-project")

    # then the local volume gets the ask-prefixed name, the global one keeps
    # its name, and the "~" target expands to the container user's home
    assert mounts == [
        VolumeMount(
            volume="__my-project__data", target=Path("/data"), initial_copy=False
        ),
        VolumeMount(
            volume="dot-local", target=Path("/home/raniz/.local"), initial_copy=False
        ),
    ]


def test_volumes_for_passes_initial_copy_through_when_set() -> None:
    # given a volume with initial_copy enabled
    resolved = _resolved(
        {},
        Manifest(
            volumes=[
                Volume(
                    name="seeded",
                    target=Path("/data"),
                    initial_copy=True,
                )
            ]
        ),
    )

    # when resolving the volume mounts
    mounts = resolved.volumes_for(_user(), "my-project")

    # then the flag is carried through
    assert mounts == [
        VolumeMount(
            volume="__my-project__seeded",
            target=Path("/data"),
            initial_copy=True,
        )
    ]


def test_bind_mounts_for_mounts_a_path_at_the_same_path(tmp_path: Path) -> None:
    # given a manifest bind mounting a path without a target
    manifest = Manifest(bind_mounts=[BindMount(source=tmp_path)])
    resolved = _resolved({}, manifest)

    # when resolving the mounts for the container user
    mounts = resolved.bind_mounts_for(_user())

    # then the path is mounted read-write at the same path in the container
    assert mounts == [Mount(host_path=tmp_path, container_path=tmp_path)]


def test_bind_mounts_for_expands_the_target_against_the_container_home(
    tmp_path: Path,
) -> None:
    # given a read-only bind mount whose target is under "~"
    key = tmp_path / "id_ask"
    key.touch()
    manifest = Manifest(
        bind_mounts=[BindMount(source=key, target=Path("~/.ssh/id_rsa"), readonly=True)]
    )
    resolved = _resolved({}, manifest)

    # when resolving the mounts for the container user
    mounts = resolved.bind_mounts_for(_user())

    # then the target is under the container user's home, mounted read-only
    assert mounts == [
        Mount(
            host_path=key,
            container_path=Path("/home/raniz/.ssh/id_rsa"),
            readonly=True,
        )
    ]


def test_bind_mounts_for_skips_optional_mounts_whose_source_is_missing(
    tmp_path: Path,
) -> None:
    # given an optional and a required bind mount whose sources are missing,
    # and an optional one whose source exists
    optional_missing = tmp_path / "optional-missing"
    required_missing = tmp_path / "required-missing"
    manifest = Manifest(
        bind_mounts=[
            BindMount(source=optional_missing, required=False),
            BindMount(source=required_missing),
            BindMount(source=tmp_path, required=False),
        ]
    )
    resolved = _resolved({}, manifest)

    # when resolving the mounts for the container user
    mounts = resolved.bind_mounts_for(_user())

    # then only the optional mount with a missing source is left out
    assert mounts == [
        Mount(host_path=required_missing, container_path=required_missing),
        Mount(host_path=tmp_path, container_path=tmp_path),
    ]


def test_packages_applies_layers_before_the_project() -> None:
    # given a manifest with its own package, and a flavour layer with another
    manifest = Manifest(packages=["project-pkg"])
    resolved = _resolved({"python": Layer(packages=["layer-pkg"])}, manifest)

    # when resolving the full set of packages
    packages = resolved.packages

    # then the layer-level packages come first, followed by the project-level ones
    assert packages == ["layer-pkg", "project-pkg"]


def test_packages_applies_layers_in_their_order() -> None:
    # given a flavour with a base layer and two layers with different orders,
    # each installing a package
    resolved = _resolved(
        {
            "late": Layer(order=10, packages=["late-pkg"]),
            "early": Layer(packages=["early-pkg"]),
            "base": Layer(packages=["base-pkg"]),
        }
    )

    # when resolving the full set of packages
    packages = resolved.packages

    # then the packages follow the order the layers are applied in
    assert packages == ["base-pkg", "early-pkg", "late-pkg"]


def test_packages_merges_duplicates() -> None:
    # given a manifest and a layer both installing the same package, and the
    # layer installing another package as well
    manifest = Manifest(packages=["git"])
    resolved = _resolved({"base": Layer(packages=["git", "zsh", "git"])}, manifest)

    # when resolving the full set of packages
    packages = resolved.packages

    # then each package is installed once, at its first position
    assert packages == ["git", "zsh"]


def test_packages_removes_dash_prefixed_packages_from_lower_layers() -> None:
    # given a layer installing two packages, and a manifest removing one of them
    # and a package no layer installs
    manifest = Manifest(packages=["-git", "-nonexistent"])
    resolved = _resolved({"base": Layer(packages=["git", "zsh"])}, manifest)

    # when resolving the full set of packages
    packages = resolved.packages

    # then the removed package is gone, and the removal of the package no
    # layer installs has no effect
    assert packages == ["zsh"]


def test_packages_removal_does_not_affect_its_own_layer() -> None:
    # given a layer installing a package, and a manifest both removing and
    # installing that package
    manifest = Manifest(packages=["-git", "git"])
    resolved = _resolved({"base": Layer(packages=["git", "zsh"])}, manifest)

    # when resolving the full set of packages
    packages = resolved.packages

    # then the package is removed from the lower layer, but installed by the
    # manifest itself
    assert packages == ["zsh", "git"]


def _enabling(*names: str, default: str | None = None) -> AgentTable:
    return AgentTable(
        default=default, entries={name: AgentSettings() for name in names}
    )


def test_agent_names_combines_agents_from_every_applied_layer() -> None:
    # given a flavour with two layers, each enabling an agent
    resolved = _resolved(
        {
            "base": Layer(agents=_enabling("claude")),
            "python": Layer(agents=_enabling("other")),
        }
    )

    # when resolving the full set of agent names
    agent_names = resolved.agent_names

    # then the agent names from both layers are included, in the order the
    # layers are applied, without being resolved to actual agents
    assert agent_names == ["claude", "other"]


def test_agent_names_merges_duplicates() -> None:
    # given two layers enabling the same agent, the second one alongside
    # another agent
    resolved = _resolved(
        {
            "base": Layer(agents=_enabling("claude")),
            "python": Layer(agents=_enabling("codex", "claude")),
        }
    )

    # when resolving the full set of agent names
    agent_names = resolved.agent_names

    # then each agent is named once, at its first position
    assert agent_names == ["claude", "codex"]


def test_agent_names_removes_disabled_agents_from_lower_layers() -> None:
    # given a layer enabling two agents, and a later layer removing one of them
    # and an agent no layer enables
    resolved = _resolved(
        {
            "base": Layer(agents=_enabling("claude", "codex")),
            "python": Layer(
                agents=AgentTable(
                    entries={
                        "claude": AgentSettings(enabled=False),
                        "pi": AgentSettings(enabled=False),
                    }
                )
            ),
        }
    )

    # when resolving the full set of agent names
    agent_names = resolved.agent_names

    # then the removed agent is gone, and the removal of the agent no layer
    # enables has no effect
    assert agent_names == ["codex"]


def test_agent_extensions_combines_extensions_from_every_applied_layer() -> None:
    # given two layers enabling pi, each declaring extensions, one repeating
    # an extension of the other
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(entries={"pi": AgentSettings(extensions=["@a/one"])})
            ),
            "python": Layer(
                agents=AgentTable(
                    entries={
                        "pi": AgentSettings(extensions=["@b/two", "@a/one"]),
                        "claude": AgentSettings(),
                    }
                )
            ),
        }
    )

    # when resolving the agent extensions
    extensions = resolved.agent_extensions

    # then the extensions of both layers are included, in order, without
    # duplicates
    assert extensions == {"pi": ["@a/one", "@b/two"]}


def test_agent_extensions_is_empty_when_no_extension_agent_is_enabled() -> None:
    # given a layer enabling an agent other than pi
    resolved = _resolved({"base": Layer(agents=_enabling("claude"))})

    # when resolving the agent extensions
    extensions = resolved.agent_extensions

    # then there are none
    assert extensions == {}


def test_agent_extensions_is_empty_when_pi_is_disabled_in_a_later_layer() -> None:
    # given a layer enabling pi with extensions, and a later layer disabling pi
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(entries={"pi": AgentSettings(extensions=["@a/one"])})
            ),
            "python": Layer(
                agents=AgentTable(entries={"pi": AgentSettings(enabled=False)})
            ),
        }
    )

    # when resolving the agent extensions
    extensions = resolved.agent_extensions

    # then there are none
    assert extensions == {}


def test_agent_extensions_includes_oh_my_pi_extensions() -> None:
    # given a layer enabling oh-my-pi with extensions
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(
                    entries={"oh-my-pi": AgentSettings(extensions=["@foo/bar"])}
                )
            )
        }
    )

    # when resolving the agent extensions
    extensions = resolved.agent_extensions

    # then oh-my-pi's extensions are included
    assert extensions == {"oh-my-pi": ["@foo/bar"]}


def test_agents_resolves_each_configured_agent_name_in_order() -> None:
    # given a flavour with two layers, each enabling an agent
    resolved = _resolved(
        {
            "base": Layer(agents=_enabling("claude")),
            "python": Layer(agents=_enabling("other")),
        }
    )
    claude_agent = Agent(name="claude")
    other_agent = Agent(name="other")

    # when resolving the full set of agents
    with patch("ask.manifest.agent.resolve") as resolve:
        resolve.side_effect = {"claude": claude_agent, "other": other_agent}.__getitem__
        agents = resolved.agents

    # then each configured agent name is resolved, in order
    resolve.assert_has_calls([call("claude"), call("other")])
    assert agents == [claude_agent, other_agent]


def test_custom_agent_inherits_its_base_agent_and_command() -> None:
    # given a custom agent based on claude with its own command and options
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(
                    entries={
                        "claude_custom": AgentSettings(
                            type="claude",
                            options={"agents_md": False},
                            command=["${agent_binary}", "--bare"],
                        )
                    }
                )
            )
        }
    )

    # when resolving the custom agent
    resolved_agent = resolved.agents[0]

    # then it keeps the custom name but uses claude's binary and packages
    assert resolved_agent.name == "claude_custom"
    assert resolved_agent.binary == "claude"
    assert resolved_agent.packages_for("arch") == ["aur:claude-code"]
    assert resolved.agent_command("claude_custom", ("--verbose",)) == [
        "claude",
        "--bare",
        "--verbose",
    ]


def test_custom_agent_type_is_retained_by_later_layer_overrides() -> None:
    # given a custom agent in the base layer and an option override in a later layer
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(entries={"pi_custom": AgentSettings(type="pi")})
            ),
            "python": Layer(
                agents=AgentTable(
                    entries={"pi_custom": AgentSettings(options={"auth": False})}
                )
            ),
        }
    )

    # when resolving the custom agent after merging the layers
    resolved_agent = resolved.agents[0]

    # then the later override retains the base type and binary
    assert resolved_agent.binary == "pi"
    assert resolved.agent_base_names == {"pi"}


def test_default_agent_is_the_first_agent_without_an_explicit_default() -> None:
    # given two layers enabling agents, none naming a default
    resolved = _resolved(
        {
            "base": Layer(agents=_enabling("codex")),
            "python": Layer(agents=_enabling("claude")),
        }
    )

    # when resolving the default agent
    default = resolved.default_agent

    # then it is the first enabled agent
    assert default == "codex"


def test_default_agent_is_the_default_of_the_last_layer_naming_one() -> None:
    # given three layers enabling agents, the first two naming a default
    resolved = _resolved(
        {
            "base": Layer(agents=_enabling("claude", "codex", default="codex")),
            "python": Layer(agents=_enabling("pi", default="pi")),
            "rust": Layer(agents=_enabling("opencode")),
        }
    )

    # when resolving the default agent
    default = resolved.default_agent

    # then it is the default named by the last layer that names one
    assert default == "pi"


def test_default_agent_is_none_without_agents() -> None:
    # given a layer enabling no agents
    resolved = _resolved({"base": Layer()})

    # when resolving the default agent
    default = resolved.default_agent

    # then there is none
    assert default is None


def test_default_agent_rejects_a_default_that_is_not_enabled() -> None:
    # given a layer naming a default agent, and a later layer removing it
    resolved = _resolved(
        {
            "base": Layer(agents=_enabling("claude", "codex", default="codex")),
            "python": Layer(
                agents=AgentTable(entries={"codex": AgentSettings(enabled=False)})
            ),
        }
    )

    # when resolving the default agent
    with pytest.raises(AgentError) as error:
        _ = resolved.default_agent

    # then the default is reported as not being enabled
    assert str(error.value) == (
        "The default agent 'codex' is not enabled in the flavour layers that "
        "apply to this project."
    )


def test_instance_env_merges_layers_then_the_manifest() -> None:
    # given two layers and a manifest setting, overriding and removing
    # variables
    resolved = _resolved(
        {
            "base": Layer(env={"EDITOR": "vi", "PAGER": "less", "LANG": "C"}),
            "python": Layer(env={"EDITOR": "nvim", "PAGER": False}),
        },
        Manifest(env={"LANG": "C.UTF-8"}),
    )

    # when resolving the instance environment
    env = resolved.instance_env

    # then later layers win, and the manifest wins over every layer
    assert env == {"EDITOR": "nvim", "LANG": "C.UTF-8"}


def test_agent_command_uses_the_last_template_at_each_scope() -> None:
    # given global and agent-specific commands across two layers
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(
                    command=["base-wrapper", "${agent_binary}"],
                    entries={
                        "claude": AgentSettings(
                            command=["base-specific", "${agent_binary}"]
                        ),
                        "pi": AgentSettings(command=["base-pi", "${agent_binary}"]),
                        "codex": AgentSettings(),
                    },
                )
            ),
            "python": Layer(
                agents=AgentTable(
                    command=["python-wrapper", "${agent_binary}"],
                    entries={
                        "claude": AgentSettings(
                            command=["python-specific", "${agent_binary}"]
                        ),
                        "pi": AgentSettings(),
                        "codex": AgentSettings(),
                    },
                )
            ),
        }
    )

    # when resolving each agent's command
    command = resolved.agent_command

    # then later templates win within each scope, and a specific template wins
    # over a global template from a later layer
    assert command("claude", ("--verbose",)) == [
        "python-specific",
        "claude",
        "--verbose",
    ]
    assert command("pi", ()) == ["base-pi", "pi"]
    assert command("codex", ()) == ["python-wrapper", "codex"]


def test_agent_env_layers_every_agent_and_the_agent_over_the_instance() -> None:
    # given variables set for the instance, every agent and one agent, across
    # two layers
    resolved = _resolved(
        {
            "base": Layer(
                env={"A": "instance", "B": "instance", "C": "instance"},
                agents=AgentTable(
                    env={"B": "agents", "D": "agents"},
                    entries={"claude": AgentSettings(env={"C": "claude"})},
                ),
            ),
            "python": Layer(
                agents=AgentTable(
                    env={"D": "python agents"},
                    entries={"claude": AgentSettings(env={"A": False})},
                ),
            ),
        }
    )

    # when resolving the environment of the agent
    env = resolved.agent_env("claude")

    # then every agent's variables win over the instance's, the agent's own
    # win over both, and removing a variable removes it from every level
    assert env == {"B": "agents", "C": "claude", "D": "python agents"}


def test_agent_env_forgets_the_variables_of_removed_agents() -> None:
    # given a layer setting a variable for an agent, a second layer removing
    # that agent, and a third layer enabling it again
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(entries={"claude": AgentSettings(env={"FOO": "1"})})
            ),
            "no-claude": Layer(
                agents=AgentTable(entries={"claude": AgentSettings(enabled=False)})
            ),
            "claude-again": Layer(agents=_enabling("claude")),
        }
    )

    # when resolving the environment of the agent
    env = resolved.agent_env("claude")

    # then the re-enabled agent does not inherit the removed agent's variables
    assert env == {}


def test_agent_env_of_an_agent_that_is_not_enabled_is_that_of_every_agent() -> None:
    # given a layer setting variables for the instance and for every agent,
    # without enabling the agent
    resolved = _resolved(
        {"base": Layer(env={"A": "instance"}, agents=AgentTable(env={"B": "agents"}))}
    )

    # when resolving the environment of the agent
    env = resolved.agent_env("claude")

    # then it has the instance's and every agent's variables
    assert env == {"A": "instance", "B": "agents"}


def _user() -> ResolvedUser:
    return ResolvedUser(
        name="raniz",
        uid=1000,
        shell="bash",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )


def test_agent_mounts_calls_mounts_for_with_each_agents_options() -> None:
    # given a flavour with two layers, each declaring an agent, one of them
    # with its own options
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(
                    entries={"claude": AgentSettings(options={"auth": False})}
                )
            ),
            "python": Layer(agents=_enabling("other")),
        }
    )
    claude_agent = MagicMock()
    claude_mounts = [
        Mount(host_path=Path("/host/state"), container_path=Path("/container/state"))
    ]
    claude_agent.mounts_for.return_value = claude_mounts
    other_agent = MagicMock()
    other_mounts = [
        Mount(host_path=Path("/host/other"), container_path=Path("/container/other"))
    ]
    other_agent.mounts_for.return_value = other_mounts

    # when resolving the agents' mounts
    with patch(
        "ask.manifest.agent.resolve", side_effect=[claude_agent, other_agent]
    ) as resolve:
        mounts = resolved.agent_mounts(_user())

    # then each agent is resolved, its mounts_for is called with the user and
    # its own options, and the resulting mounts are returned in order
    resolve.assert_has_calls([call("claude"), call("other")])
    claude_agent.mounts_for.assert_called_once_with(_user(), {"auth": False})
    other_agent.mounts_for.assert_called_once_with(_user(), {})
    assert mounts == claude_mounts + other_mounts


def test_agent_mounts_merges_agent_options_with_later_layers_winning() -> None:
    # given a layer enabling an agent with two options, and a later layer
    # enabling the same agent, overriding one option
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(
                    entries={
                        "claude": AgentSettings(
                            options={"auth": False, "skills": False}
                        )
                    }
                )
            ),
            "python": Layer(
                agents=AgentTable(
                    entries={"claude": AgentSettings(options={"auth": True})}
                )
            ),
        }
    )
    claude_agent = MagicMock()
    claude_agent.mounts_for.return_value = []

    # when resolving the agents' mounts
    with patch("ask.manifest.agent.resolve", return_value=claude_agent):
        resolved.agent_mounts(_user())

    # then the agent's mounts are resolved once with the merged options, the
    # later layer's value winning
    claude_agent.mounts_for.assert_called_once_with(
        _user(), {"auth": True, "skills": False}
    )


def test_agent_mounts_forgets_options_of_removed_agents() -> None:
    # given a layer enabling an agent with an option, a second layer removing
    # that agent, and a third layer enabling it again without options
    resolved = _resolved(
        {
            "base": Layer(
                agents=AgentTable(
                    entries={"claude": AgentSettings(options={"auth": False})}
                )
            ),
            "no-claude": Layer(
                agents=AgentTable(entries={"claude": AgentSettings(enabled=False)})
            ),
            "claude-again": Layer(agents=_enabling("claude")),
        }
    )
    claude_agent = MagicMock()
    claude_agent.mounts_for.return_value = []

    # when resolving the agents' mounts
    with patch("ask.manifest.agent.resolve", return_value=claude_agent):
        resolved.agent_mounts(_user())

    # then the re-enabled agent does not inherit the removed agent's options
    claude_agent.mounts_for.assert_called_once_with(_user(), {})


def test_tool_runners_enables_no_tool_runner_by_default() -> None:
    # given a manifest that doesn't mention tool runners
    resolved = _resolved({"base": Layer()})

    # when resolving the enabled tool runners
    tool_runners = resolved.tool_runners

    # then no tool runner is enabled
    assert tool_runners == []


def test_tool_managers_enables_no_tool_manager_by_default() -> None:
    # given a manifest that doesn't mention tool managers, and a base layer
    resolved = _resolved({"base": Layer()})

    # when resolving the enabled tool managers
    tool_managers = resolved.tool_managers

    # then no tool manager is enabled
    assert tool_managers == []


def test_services_merges_services_from_layers(tmp_path: Path) -> None:
    # given a flavour with two layers, each declaring services
    flavor = Flavor(
        distribution="arch",
        layers={
            "base": Layer(
                services=Services(
                    system={"sshd.service": "enabled", "man-db.timer": "disabled"},
                    user={"podman.socket": "enabled"},
                ),
            ),
            "python": Layer(
                when=LayerWhen(files=["pyproject.toml"]),
                services=Services(system={"cronie.service": "started"}),
            ),
        },
    )
    project_dir = tmp_path
    (project_dir / "pyproject.toml").touch()

    # when resolving the manifest
    resolved = ResolvedManifest(Manifest(), flavor, "test", project_dir)

    # then the services from both layers are merged
    assert resolved.services == Services(
        system={
            "sshd.service": "enabled",
            "man-db.timer": "disabled",
            "cronie.service": "started",
        },
        user={"podman.socket": "enabled"},
    )


def test_services_ignores_layers_that_do_not_apply(tmp_path: Path) -> None:
    # given a flavour with two layers, one that applies and one that doesn't
    flavor = Flavor(
        distribution="arch",
        layers={
            "base": Layer(
                services=Services(system={"sshd.service": "enabled"}),
            ),
            "python": Layer(
                when=LayerWhen(files=["pyproject.toml"]),
                services=Services(system={"cronie.service": "started"}),
            ),
        },
    )
    project_dir = tmp_path
    # pyproject.toml does not exist

    # when resolving the manifest
    resolved = ResolvedManifest(Manifest(), flavor, "test", project_dir)

    # then only the services from the base layer are included
    assert resolved.services == Services(system={"sshd.service": "enabled"})


def test_services_empty_when_no_layers_have_services() -> None:
    # given a flavour with no services
    resolved = _resolved({"base": Layer()})

    # when resolving the services
    services = resolved.services

    # then services is empty
    assert services == Services()


def test_services_includes_services_from_the_manifest() -> None:
    # given a manifest with services
    resolved = _resolved(
        {}, Manifest(services=Services(system={"project.service": "enabled"}))
    )

    # when resolving the services
    services = resolved.services

    # then the manifest services are included
    assert services == Services(system={"project.service": "enabled"})


def test_services_manifest_overrides_layer_services() -> None:
    # given a layer and a manifest both declaring the same service
    resolved = _resolved(
        {"base": Layer(services=Services(system={"conflict.service": "disabled"}))},
        Manifest(services=Services(system={"conflict.service": "enabled"})),
    )

    # when resolving the services
    services = resolved.services

    # then the manifest service takes precedence
    assert services == Services(system={"conflict.service": "enabled"})


def test_services_merges_manifest_and_layer_services() -> None:
    # given a layer and a manifest declaring different services
    resolved = _resolved(
        {"base": Layer(services=Services(system={"layer.service": "enabled"}))},
        Manifest(services=Services(system={"manifest.service": "disabled"})),
    )

    # when resolving the services
    services = resolved.services

    # then both services are included
    assert services == Services(
        system={
            "layer.service": "enabled",
            "manifest.service": "disabled",
        }
    )


def test_services_merges_user_services_with_manifest_precedence() -> None:
    # given a layer and a manifest declaring per-user services
    resolved = _resolved(
        {
            "base": Layer(
                services=Services(
                    user={"podman.socket": "disabled", "waybar.service": "enabled"}
                )
            )
        },
        Manifest(services=Services(user={"podman.socket": "enabled"})),
    )

    # when resolving the services
    services = resolved.services

    # then the user services are merged, manifest taking precedence
    assert services == Services(
        user={"podman.socket": "enabled", "waybar.service": "enabled"}
    )


def test_services_normalizes_short_names_in_manifest(tmp_path: Path) -> None:
    # given a manifest file with short service names (no suffix) and a layer
    # with full names
    manifest = load(
        _manifest_file(
            tmp_path,
            'services.short = "disabled"\nservices.another = "masked"\n',
        )
    )
    resolved = _resolved(
        {
            "base": Layer(
                services=Services(
                    system={"existing.service": "enabled", "docker.socket": "masked"}
                )
            )
        },
        manifest,
        tmp_path,
    )

    # when resolving the services
    services = resolved.services

    # then short service names are normalized to include .service suffix while full names are preserved
    assert services == Services(
        system={
            "existing.service": "enabled",
            "docker.socket": "masked",  # Preserved full name
            "short.service": "disabled",  # Normalized short name
            "another.service": "masked",  # Normalized short name
        }
    )


def test_tool_managers_enables_the_tool_managers_the_manifest_lists() -> None:
    # given a manifest opting into mise
    resolved = _resolved({}, Manifest(tool_managers=["mise"]))

    # when resolving the enabled tool managers
    tool_managers = resolved.tool_managers

    # then mise is enabled
    assert tool_managers == [Mise()]


def test_tool_runners_enables_the_tool_runners_the_manifest_lists() -> None:
    # given a manifest opting into just
    resolved = _resolved({}, Manifest(tool_runners=["just"]))

    # when resolving the enabled tool runners
    tool_runners = resolved.tool_runners

    # then just is enabled
    assert tool_runners == [Just()]


def test_tool_runners_enables_make_from_the_manifest() -> None:
    # given a manifest opting into make
    resolved = _resolved({}, Manifest(tool_runners=["make"]))

    # when resolving the enabled tool runners
    tool_runners = resolved.tool_runners

    # then the registered Make runner is enabled
    assert tool_runners == [tool_runner.resolve("make")]


def test_tool_runners_enables_task_from_the_manifest() -> None:
    # given a manifest opting into Task
    resolved = _resolved({}, Manifest(tool_runners=["task"]))

    # when resolving the enabled tool runners
    tool_runners = resolved.tool_runners

    # then the registered Task runner is enabled
    assert tool_runners == [tool_runner.resolve("task")]


def test_tool_runners_preserves_configuration_order_and_deduplicates() -> None:
    # given test doubles for configured runners, with the first repeated
    first = MagicMock()
    second = MagicMock()
    runners = {"first": first, "second": second}
    resolved = _resolved({}, Manifest(tool_runners=["first", "second", "first"]))

    # when resolving the enabled tool runners
    with patch(
        "ask.manifest.tool_runner.resolve", side_effect=runners.__getitem__
    ) as resolve:
        tool_runners = resolved.tool_runners

    # then declaration order is preserved and the duplicate is resolved once
    assert tool_runners == [first, second]
    assert resolve.call_args_list == [call("first"), call("second")]


def test_load_resolves_taskfiles_relative_to_the_manifest_file(tmp_path: Path) -> None:
    # given a manifest declaring a relative and an absolute taskfile
    manifest_path = _manifest_file(
        tmp_path, 'taskfiles = ["tasks/provision.py", "/opt/tasks/global.py"]\n'
    )

    # when loading the manifest
    manifest = load(manifest_path)

    # then the relative taskfile is resolved against the manifest's directory,
    # and the absolute path is kept as it is
    assert manifest == Manifest(
        taskfiles=[tmp_path / "tasks" / "provision.py", Path("/opt/tasks/global.py")]
    )


def test_taskfiles_applies_layers_before_the_project() -> None:
    # given a manifest with its own taskfile, and a flavour layer with another
    manifest = Manifest(taskfiles=[Path("/project/task.py")])
    resolved = _resolved(
        {"python": Layer(taskfiles=[Path("/layer/task.py")])}, manifest
    )

    # when resolving the full set of taskfiles
    taskfiles = resolved.taskfiles

    # then the layer-level taskfiles come first, followed by the project-level ones
    assert taskfiles == [Path("/layer/task.py"), Path("/project/task.py")]


def test_taskfiles_merges_duplicates() -> None:
    # given a manifest and two layers all referencing the same taskfile, and one
    # layer referencing another as well
    manifest = Manifest(taskfiles=[Path("/shared.py")])
    resolved = _resolved(
        {
            "base": Layer(taskfiles=[Path("/shared.py"), Path("/base.py")]),
            "python": Layer(taskfiles=[Path("/shared.py")]),
        },
        manifest,
    )

    # when resolving the full set of taskfiles
    taskfiles = resolved.taskfiles

    # then each taskfile appears once, in the order it was first declared
    assert taskfiles == [Path("/shared.py"), Path("/base.py")]


def test_ide_names_combines_ides_from_every_applied_layer() -> None:
    # given a flavour with two layers, each listing an ide
    resolved = _resolved(
        {
            "base": Layer(ides=["pycharm"]),
            "python": Layer(ides=["pycharm", "other"]),
        }
    )

    # when resolving the full set of ide names
    ide_names = resolved.ide_names

    # then the ide names from both layers are included, in the order the
    # layers are applied, without duplicates
    assert ide_names == ["pycharm", "other"]


def test_ides_resolves_each_configured_ide_name_in_order() -> None:
    # given a flavour with two layers, each listing an ide
    resolved = _resolved(
        {
            "base": Layer(ides=["pycharm"]),
            "python": Layer(ides=["other"]),
        }
    )
    pycharm_ide = Ide(name="pycharm")
    other_ide = Ide(name="other")

    # when resolving the full set of ides
    with patch("ask.manifest.ide.resolve") as resolve:
        resolve.side_effect = {"pycharm": pycharm_ide, "other": other_ide}.__getitem__
        ides = resolved.ides

    # then each configured ide name is resolved, in order
    resolve.assert_has_calls([call("pycharm"), call("other")])
    assert ides == [pycharm_ide, other_ide]


def test_ide_mounts_calls_mounts_for_with_each_ide() -> None:
    # given a flavour with two layers, each listing an ide
    resolved = _resolved(
        {
            "base": Layer(ides=["pycharm"]),
            "python": Layer(ides=["other"]),
        }
    )
    pycharm_ide = MagicMock()
    pycharm_mounts = [
        Mount(host_path=Path("/host/state"), container_path=Path("/container/state"))
    ]
    pycharm_ide.mounts_for.return_value = pycharm_mounts
    other_ide = MagicMock()
    other_mounts = [
        Mount(host_path=Path("/host/other"), container_path=Path("/container/other"))
    ]
    other_ide.mounts_for.return_value = other_mounts

    # when resolving the ides' mounts
    with patch(
        "ask.manifest.ide.resolve", side_effect=[pycharm_ide, other_ide]
    ) as resolve:
        mounts = resolved.ide_mounts(_user())

    # then each ide is resolved, its mounts_for is called with the user, and
    # the resulting mounts are returned in order
    resolve.assert_has_calls([call("pycharm"), call("other")])
    pycharm_ide.mounts_for.assert_called_once_with(_user())
    other_ide.mounts_for.assert_called_once_with(_user())
    assert mounts == pycharm_mounts + other_mounts
