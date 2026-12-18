import glob
import re
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from ask.agent import AgentSettings, AgentTable
from ask.config import (
    BindMount,
    Config,
    ConfigError,
    Flavor,
    FlavorError,
    FlavorWhen,
    Group,
    Layer,
    LayerWhen,
    ManagedFile,
    User,
    Volume,
    default_dir,
    load,
    read_toml,
    resolve_user,
    select_flavor,
)
from ask.shell import ShellOption
from ask.user import ResolvedUser


def test_default_dir_uses_xdg_config_home_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given XDG_CONFIG_HOME pointing at a custom location
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    # when resolving the default flavours directory
    path = default_dir()

    # then it is ask/flavors under that location
    assert path == tmp_path / "ask" / "flavors"


def test_default_dir_falls_back_to_dot_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given no XDG_CONFIG_HOME set
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    # when resolving the default flavours directory
    path = default_dir()

    # then it falls back to ~/.config/ask/flavors
    assert path == tmp_path / ".config" / "ask" / "flavors"


def test_default_dir_treats_an_empty_xdg_config_home_as_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given XDG_CONFIG_HOME set to an empty value
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv("HOME", str(tmp_path))

    # when resolving the default flavours directory
    path = default_dir()

    # then it falls back to ~/.config/ask/flavors
    assert path == tmp_path / ".config" / "ask" / "flavors"


def _flavor_file(tmp_path: Path, text: str, name: str = "arch") -> Path:
    flavors_dir = tmp_path / "flavors"
    flavors_dir.mkdir(exist_ok=True)
    (flavors_dir / f"{name}.toml").write_text(text)
    return flavors_dir


def test_load_treats_a_missing_directory_as_no_flavors(tmp_path: Path) -> None:
    # given a flavours directory that doesn't exist
    flavors_dir = tmp_path / "flavors"

    # when loading the config
    config = load(flavors_dir)

    # then there are no flavours, rather than an error
    assert config == Config(flavors={})


def test_load_defaults_to_no_flavors(tmp_path: Path) -> None:
    # given an empty flavours directory
    flavors_dir = tmp_path / "flavors"
    flavors_dir.mkdir()

    # when loading the config
    config = load(flavors_dir)

    # then there are no flavours
    assert config == Config(flavors={})


def test_load_names_each_flavor_after_its_file(tmp_path: Path) -> None:
    # given two flavour files
    _flavor_file(tmp_path, 'distribution = "arch"\nshell = "zsh"\n', name="work")
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\n', name="home")

    # when loading the config
    config = load(flavors_dir)

    # then each file is a flavour named after the file, sorted by name
    assert list(config.flavors.items()) == [
        ("home", Flavor(distribution="arch")),
        ("work", Flavor(distribution="arch", shell=ShellOption(name="zsh"))),
    ]


def test_load_ignores_files_that_are_not_toml(tmp_path: Path) -> None:
    # given a flavour file next to a file that is not TOML
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\n', name="home")
    (flavors_dir / "notes.txt").write_text("not a flavour")

    # when loading the config
    config = load(flavors_dir)

    # then only the TOML file is a flavour
    assert list(config.flavors) == ["home"]


def test_load_makes_a_single_flavor_the_default(tmp_path: Path) -> None:
    # given a single flavour file that does not say whether it is the default
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\n')

    # when loading the config
    config = load(flavors_dir)

    # then it is the default
    assert config == Config(flavors={"arch": Flavor(distribution="arch", default=True)})


def test_load_keeps_an_explicit_default_on_a_single_flavor(tmp_path: Path) -> None:
    # given a single flavour file that is explicitly not the default
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\ndefault = false\n')

    # when loading the config
    config = load(flavors_dir)

    # then it is not the default
    assert config == Config(flavors={"arch": Flavor(distribution="arch")})


def test_load_defaults_a_flavor(tmp_path: Path) -> None:
    # given two flavours, one declaring only its distribution
    _flavor_file(tmp_path, 'distribution = "arch"\n', name="other")
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\n')

    # when loading the config
    config = load(flavors_dir)

    # then the flavour is not the default, has no path conditions, uses bash,
    # mirrors the calling user and has no layers
    assert config.flavors["arch"] == Flavor(
        distribution="arch",
        default=False,
        when=FlavorWhen(path=[]),
        shell=ShellOption(name="bash", options={}),
        user=User(
            name=None, uid=None, extra_groups=[], group=Group(name=None, gid=None)
        ),
        layers={},
    )


def test_load_requires_a_flavor_distribution(tmp_path: Path) -> None:
    # given a flavour without a distribution
    flavors_dir = _flavor_file(tmp_path, 'shell = "zsh"\n')

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the missing distribution is reported against the flavour file, by its
    # path in that file
    assert (error.value.path, error.value.problems) == (
        flavors_dir / "arch.toml",
        ["distribution: Field required"],
    )


def test_load_rejects_unknown_distributions(tmp_path: Path) -> None:
    # given a flavour with a distribution Ask does not know
    flavors_dir = _flavor_file(tmp_path, 'distribution = "gentoo"\n')

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the distribution is reported together with the known ones
    assert error.value.problems == [
        "distribution: unknown distribution 'gentoo' (known: arch, debian)"
    ]


def test_load_reports_flavor_files_that_cannot_be_read(tmp_path: Path) -> None:
    # given a flavour file that is not valid UTF-8
    flavors_dir = tmp_path / "flavors"
    flavors_dir.mkdir()
    (flavors_dir / "arch.toml").write_bytes(b"\xff\xfe")

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the problem is reported against the flavour file
    assert (error.value.path, error.value.problems) == (
        flavors_dir / "arch.toml",
        ["file is not valid UTF-8"],
    )


def test_load_reads_the_default_flavor(tmp_path: Path) -> None:
    # given two flavours, one marked as the default
    _flavor_file(tmp_path, 'distribution = "arch"\n', name="other")
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\ndefault = true\n')

    # when loading the config
    config = load(flavors_dir)

    # then only the marked flavour is the default
    assert [name for name, flavor in config.flavors.items() if flavor.default] == [
        "arch"
    ]


def test_load_rejects_more_than_one_default_flavor(tmp_path: Path) -> None:
    # given two flavours both marked as the default
    _flavor_file(tmp_path, 'distribution = "arch"\ndefault = true\n', name="one")
    flavors_dir = _flavor_file(
        tmp_path, 'distribution = "arch"\ndefault = true\n', name="two"
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then both default flavours are named, against the flavours directory
    assert (error.value.path, error.value.problems) == (
        flavors_dir,
        ["flavors: more than one default flavour: 'one', 'two'"],
    )


def test_load_expands_the_home_directory_in_flavor_path_conditions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a home directory whose path contains regex metacharacters
    home = tmp_path / "home.d"
    monkeypatch.setenv("HOME", str(home))

    # and a flavour applying to a home-relative path regex
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\nwhen.path = ["~/src/.*"]\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then "~" is replaced by the escaped home directory, leaving the rest a regex
    assert config.flavors["arch"].when == FlavorWhen(
        path=[re.compile(re.escape(str(home)) + "/src/.*")]
    )


def test_load_rejects_invalid_flavor_path_regexes(tmp_path: Path) -> None:
    # given a flavour path condition that is not a valid regex
    flavors_dir = _flavor_file(
        tmp_path, 'distribution = "arch"\nwhen.path = ["~/src/("]\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the regex is reported by its path
    assert error.value.problems == [
        "when.path.0: Input should be a valid regular expression"
    ]


def test_load_reads_the_flavor_shell(tmp_path: Path) -> None:
    # given a flavour declaring a shell by name
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\nshell = "zsh"\n')

    # when loading the config
    config = load(flavors_dir)

    # then the declared shell is read with default options
    assert config.flavors["arch"].shell == ShellOption(name="zsh", options={})


def test_load_reads_the_flavor_shell_options(tmp_path: Path) -> None:
    # given a flavour declaring a shell table with file options
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\n'
        '[shell]\nname = "zsh"\nzshrc = false\nzprofile = true\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then the shell name and its file options are read
    assert config.flavors["arch"].shell == ShellOption(
        name="zsh", options={"zshrc": False, "zprofile": True}
    )


def test_load_defaults_to_no_additional_shells(tmp_path: Path) -> None:
    # given a flavour declaring no additional shells
    flavors_dir = _flavor_file(tmp_path, 'distribution = "arch"\n')

    # when loading the config
    config = load(flavors_dir)

    # then the additional shells list is empty
    assert config.flavors["arch"].shells == []


def test_load_reads_additional_shells_as_names(tmp_path: Path) -> None:
    # given a flavour declaring additional shells by name
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\nshell = "zsh"\nshells = ["fish", "ksh"]\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then each additional shell is read with default options
    assert config.flavors["arch"].shells == [
        ShellOption(name="fish", options={}),
        ShellOption(name="ksh", options={}),
    ]


def test_load_allows_an_additional_shell_matching_the_login_shell_by_name(
    tmp_path: Path,
) -> None:
    # given a flavour listing its login shell among the additional shells by
    # name, so with the same default options
    flavors_dir = _flavor_file(
        tmp_path, 'distribution = "arch"\nshell = "zsh"\nshells = ["zsh"]\n'
    )

    # when loading the config
    config = load(flavors_dir)

    # then both are read
    assert config.flavors["arch"].shell == ShellOption(name="zsh", options={})
    assert config.flavors["arch"].shells == [ShellOption(name="zsh", options={})]


def test_load_allows_an_additional_shell_matching_the_login_shell_with_the_same_options(
    tmp_path: Path,
) -> None:
    # given a flavour whose login shell and additional shell name the same
    # shell with the same options
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\n'
        '[shell]\nname = "zsh"\nzshrc = true\n'
        "[[shells]]\n"
        'name = "zsh"\nzshrc = true\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then both are read with those options
    assert config.flavors["arch"].shell == ShellOption(
        name="zsh", options={"zshrc": True}
    )
    assert config.flavors["arch"].shells == [
        ShellOption(name="zsh", options={"zshrc": True})
    ]


def test_load_reads_additional_shell_tables_with_options(tmp_path: Path) -> None:
    # given a flavour declaring an additional shell as a table with file options
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\n'
        "[[shells]]\n"
        'name = "fish"\n'
        "config = true\n"
        "functions = true\n",
    )

    # when loading the config
    config = load(flavors_dir)

    # then the shell name and its file options are read
    assert config.flavors["arch"].shells == [
        ShellOption(name="fish", options={"config": True, "functions": True})
    ]


def test_load_reads_the_flavor_user(tmp_path: Path) -> None:
    # given a flavour declaring a user with a group and extra groups
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\n'
        "[user]\n"
        'name = "raniz"\n'
        "uid = 1000\n"
        'extra_groups = ["wheel"]\n'
        "[user.group]\n"
        'name = "raniz"\n'
        "gid = 1000\n",
    )

    # when loading the config
    config = load(flavors_dir)

    # then the declared user is read in full
    assert config.flavors["arch"].user == User(
        name="raniz",
        uid=1000,
        extra_groups=["wheel"],
        group=Group(name="raniz", gid=1000),
    )


def _flavor_with_layers(tmp_path: Path, layers: str) -> Path:
    return _flavor_file(tmp_path, 'distribution = "arch"\n' + layers)


def test_load_defaults_a_layer(tmp_path: Path) -> None:
    # given a flavour declaring an empty base layer
    flavors_dir = _flavor_with_layers(tmp_path, "[layers.base]\n")

    # when loading the config
    config = load(flavors_dir)

    # then the layer has no bind mounts, packages or agents, order 0 and no
    # conditions
    assert config.flavors["arch"].layers == {
        "base": Layer(
            bind_mounts=[], packages=[], agents=AgentTable(), order=0, when=None
        )
    }


def test_load_reads_layer_bind_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a layer with a home-relative bind mount
    monkeypatch.setenv("HOME", str(tmp_path))
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.python]\nbind_mounts = ["~/.cache/uv"]\n'
    )

    # when loading the config
    config = load(flavors_dir)

    # then the layer's bind mounts are read, with "~" expanded
    assert config.flavors["arch"].layers == {
        "python": Layer(bind_mounts=[BindMount(source=tmp_path / ".cache" / "uv")])
    }


def test_load_reads_layer_bind_mount_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a layer with a bind mount table setting every key
    monkeypatch.setenv("HOME", str(tmp_path))
    flavors_dir = _flavor_with_layers(
        tmp_path,
        "[layers.base]\n"
        'bind_mounts = [{ source = "~/.ssh/id_ask", target = "~/.ssh/id_rsa", '
        "readonly = true, required = false }]\n",
    )

    # when loading the config
    config = load(flavors_dir)

    # then the source has "~" expanded on the host, while the target keeps "~"
    # to expand against the container user's home
    assert config.flavors["arch"].layers["base"].bind_mounts == [
        BindMount(
            source=tmp_path / ".ssh" / "id_ask",
            target=Path("~/.ssh/id_rsa"),
            readonly=True,
            required=False,
        )
    ]


def test_load_defaults_a_bind_mount_table(tmp_path: Path) -> None:
    # given a layer with a bind mount table giving only its source
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.base]\nbind_mounts = [{ source = "/srv" }]\n'
    )

    # when loading the config
    config = load(flavors_dir)

    # then it mounts at the source path, read-write, and is required
    assert config.flavors["arch"].layers["base"].bind_mounts == [
        BindMount(source=Path("/srv"), target=None, readonly=False, required=True)
    ]


def test_load_rejects_a_relative_bind_mount_target(tmp_path: Path) -> None:
    # given a layer with a bind mount table whose target is a relative path
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base]\nbind_mounts = [{ source = "/srv", target = "srv" }]\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the target is reported
    assert error.value.problems == [
        "layers.base.bind_mounts.0.target: target must be absolute or start with ~"
    ]


def test_load_rejects_unknown_bind_mount_keys(tmp_path: Path) -> None:
    # given a layer with a bind mount table holding a misspelt key
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base]\nbind_mounts = [{ source = "/srv", read_only = true }]\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the key is reported
    assert error.value.problems == ["layers.base.bind_mounts.0.read_only: unknown key"]


def test_load_reads_layer_volumes_from_toml(tmp_path: Path) -> None:
    # given a layer declaring local and global volumes
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base]\n[[layers.base.volumes]]\nname = "data"\ntarget = "/data"\n[[layers.base.volumes]]\nname = "shared"\ntarget = "~/.local/share"\nglobal = true\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then the volumes are read, with `global` mapped to shared and defaulting
    # to false
    assert config.flavors["arch"].layers["base"].volumes == [
        Volume(name="data", target=Path("/data")),
        Volume(name="shared", target=Path("~/.local/share"), shared=True),
    ]


def test_load_rejects_a_relative_volume_target(tmp_path: Path) -> None:
    # given a layer with a volume whose target is a relative path
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base]\n[[layers.base.volumes]]\nname = "data"\ntarget = "data"\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the target is reported
    assert error.value.problems == [
        "layers.base.volumes.0.target: target must be absolute or start with ~"
    ]


def test_load_rejects_unknown_volume_keys(tmp_path: Path) -> None:
    # given a layer with a volume table holding a misspelt key
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base]\n[[layers.base.volumes]]\nname = "data"\ntarget = "/data"\nshare = true\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the key is reported
    assert error.value.problems == ["layers.base.volumes.0.share: unknown key"]


def test_load_rejects_a_volume_without_a_name(tmp_path: Path) -> None:
    # given a layer with a volume table missing its name
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base]\n[[layers.base.volumes]]\ntarget = "/data"\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the missing name is reported
    assert error.value.problems == ["layers.base.volumes.0.name: Field required"]


def test_load_resolves_layer_taskfiles_relative_to_the_flavour_file(
    tmp_path: Path,
) -> None:
    # given a layer declaring a relative and an absolute taskfile
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.python]\ntaskfiles = ["tasks/provision.py", "/opt/tasks/global.py"]\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then the relative taskfile is resolved against the flavour file's
    # directory, and the absolute path is kept as it is
    assert config.flavors["arch"].layers == {
        "python": Layer(
            taskfiles=[
                flavors_dir / "tasks" / "provision.py",
                Path("/opt/tasks/global.py"),
            ]
        )
    }


def test_load_expands_the_home_directory_in_layer_taskfiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a layer with a home-relative taskfile
    monkeypatch.setenv("HOME", str(tmp_path))
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.python]\ntaskfiles = ["~/tasks/provision.py"]\n'
    )

    # when loading the config
    config = load(flavors_dir)

    # then "~" is expanded against the home directory
    assert config.flavors["arch"].layers == {
        "python": Layer(taskfiles=[tmp_path / "tasks" / "provision.py"])
    }


def test_load_reads_layer_packages(tmp_path: Path) -> None:
    # given a layer declaring packages
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.base]\npackages = ["zsh", "aur:antigen"]\n'
    )

    # when loading the config
    config = load(flavors_dir)

    # then the layer's packages are read as a plain list
    assert config.flavors["arch"].layers == {
        "base": Layer(packages=["zsh", "aur:antigen"])
    }


def test_load_rejects_layer_packages_keyed_by_distribution(tmp_path: Path) -> None:
    # given a layer declaring packages per distribution
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.base]\npackages.arch = ["zsh"]\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the packages are reported as not being a list
    assert error.value.problems == [
        "layers.base.packages: Input should be a valid list"
    ]


def test_load_reads_layer_agents_keyed_by_name(tmp_path: Path) -> None:
    # given a layer enabling an agent, removing another and enabling a third
    # with options
    flavors_dir = _flavor_with_layers(
        tmp_path,
        "[layers.base.agents]\n"
        "claude = true\n"
        "codex = false\n"
        "pi = { auth = false, skills = true }\n",
    )

    # when loading the config
    config = load(flavors_dir)

    # then each agent is read with whether it is enabled and its options
    assert config.flavors["arch"].layers == {
        "base": Layer(
            agents=AgentTable(
                entries={
                    "claude": AgentSettings(),
                    "codex": AgentSettings(enabled=False),
                    "pi": AgentSettings(options={"auth": False, "skills": True}),
                }
            )
        )
    }


def test_load_reads_layer_agents_in_declaration_order(tmp_path: Path) -> None:
    # given a layer declaring agents both as values and as sub-tables
    flavors_dir = _flavor_with_layers(
        tmp_path,
        "[layers.base.agents]\n"
        "pi = true\n"
        "claude = true\n"
        "[layers.base.agents.codex]\n"
        "auth = false\n"
        "[layers.base.agents.opencode]\n",
    )

    # when loading the config
    config = load(flavors_dir)

    # then the agents keep the order they are declared in
    assert list(config.flavors["arch"].layers["base"].agents.entries) == [
        "pi",
        "claude",
        "codex",
        "opencode",
    ]


def test_load_reads_the_default_agent_of_a_layer(tmp_path: Path) -> None:
    # given a layer naming its default agent
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base.agents]\ndefault = "codex"\nclaude = true\ncodex = true\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then the default is read apart from the agents
    assert config.flavors["arch"].layers["base"].agents == AgentTable(
        default="codex",
        entries={"claude": AgentSettings(), "codex": AgentSettings()},
    )


def test_load_reads_layer_order_and_conditions(tmp_path: Path) -> None:
    # given a layer with an order and a file condition
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.python]\norder = 10\nwhen.files = ["pyproject.toml", "uv.lock"]\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then the order and the file names are read
    assert config.flavors["arch"].layers == {
        "python": Layer(order=10, when=LayerWhen(files=["pyproject.toml", "uv.lock"]))
    }


def test_load_reads_layer_path_conditions(tmp_path: Path) -> None:
    # given a layer with a path condition
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.python]\nwhen.path = ["/home/*/src/*"]\n'
    )

    # when loading the config
    config = load(flavors_dir)

    # then the path glob is read
    assert config.flavors["arch"].layers == {
        "python": Layer(when=LayerWhen(path=["/home/*/src/*"]))
    }


def test_load_reads_layer_conditions_with_files_and_path(tmp_path: Path) -> None:
    # given a layer with both file and path conditions
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.python]\nwhen = { files = ["pyproject.toml"], path = ["/srv/*"] }\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then both are read
    assert config.flavors["arch"].layers == {
        "python": Layer(when=LayerWhen(files=["pyproject.toml"], path=["/srv/*"]))
    }


def test_load_expands_the_home_directory_in_layer_path_conditions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a home directory whose path contains glob metacharacters
    home = tmp_path / "home.d"
    monkeypatch.setenv("HOME", str(home))

    # and a layer applying to a home-relative path glob
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.python]\nwhen.path = ["~/src/*"]\n'
    )

    # when loading the config
    config = load(flavors_dir)

    # then "~" is replaced by the escaped home directory, leaving the rest a glob
    assert config.flavors["arch"].layers == {
        "python": Layer(when=LayerWhen(path=[glob.escape(str(home)) + "/src/*"]))
    }


def test_load_rejects_an_empty_layer_condition(tmp_path: Path) -> None:
    # given a layer with a when table holding no conditions
    flavors_dir = _flavor_with_layers(tmp_path, "[layers.python]\nwhen = {}\n")

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the empty condition is reported at the layer's when
    assert error.value.problems == [
        "layers.python.when: a when condition needs at least one of files or path"
    ]


def test_load_rejects_conditions_on_the_base_layer(tmp_path: Path) -> None:
    # given a base layer with a file condition
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.base]\nwhen.files = ["pyproject.toml"]\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the condition is reported, since the base layer is always applied
    assert error.value.problems == [
        ("layers: the base layer is always applied and cannot have when conditions")
    ]


def test_load_reads_layer_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a layer declaring files with content, mode, owner and group
    monkeypatch.setenv("HOME", str(tmp_path))
    flavors_dir = _flavor_with_layers(
        tmp_path,
        """[layers.base]
[[layers.base.files]]
path = "~/.ssh/authorized_keys"
content = "ssh-ed25519 AAAA user@host\\n"
mode = 0o400
user = "raniz"
group = "raniz"
[[layers.base.files]]
path = "/etc/motd"
content = "hello\\n"
""",
    )

    # when loading the config
    config = load(flavors_dir)

    # then the files are read with the home directory expanded
    assert config.flavors["arch"].layers["base"].files == [
        ManagedFile(
            path=tmp_path / ".ssh/authorized_keys",
            content="ssh-ed25519 AAAA user@host\n",
            mode=0o400,
            user="raniz",
            group="raniz",
        ),
        ManagedFile(path=Path("/etc/motd"), content="hello\n"),
    ]


def test_load_defaults_a_layers_file_entries(tmp_path: Path) -> None:
    # given a layer declaring a file with only a path and content
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[[layers.base.files]]\npath = "/etc/motd"\ncontent = "hello\\n"\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then mode, user and group default to none
    assert config.flavors["arch"].layers["base"].files == [
        ManagedFile(path=Path("/etc/motd"), content="hello\n")
    ]


def test_load_rejects_a_file_without_a_path(tmp_path: Path) -> None:
    # given a layer declaring a file without a path
    flavors_dir = _flavor_with_layers(
        tmp_path, '[[layers.base.files]]\ncontent = "hello\\n"\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the missing path is reported at the file's location
    assert error.value.problems == ["layers.base.files.0.path: Field required"]


def test_load_rejects_a_file_without_content(tmp_path: Path) -> None:
    # given a layer declaring a file without content
    flavors_dir = _flavor_with_layers(
        tmp_path, '[[layers.base.files]]\npath = "/etc/motd"\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the missing content is reported at the file's location
    assert error.value.problems == ["layers.base.files.0.content: Field required"]


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ('"640"', "layers.base.files.0.mode: Input should be a valid integer"),
        ('"rw-r--r--"', "layers.base.files.0.mode: Input should be a valid integer"),
        ("true", "layers.base.files.0.mode: Input should be a valid integer"),
        ("999", "layers.base.files.0.mode: Input should be less than or equal to 511"),
        ("-1", "layers.base.files.0.mode: Input should be greater than or equal to 0"),
    ],
)
def test_load_rejects_a_file_mode_that_is_not_an_octal_integer(
    tmp_path: Path, value: str, problem: str
) -> None:
    # given a layer declaring a file with a mode that is not an octal integer
    flavors_dir = _flavor_with_layers(
        tmp_path,
        f'[[layers.base.files]]\npath = "/etc/motd"\ncontent = "x"\nmode = {value}\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the mode is rejected at the file's location
    assert error.value.problems == [problem]


def test_load_rejects_tool_managers_in_a_layer(tmp_path: Path) -> None:
    # given a layer declaring tool managers
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.base]\ntool_managers = ["mise"]\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then tool_managers is reported as an unknown key
    assert error.value.problems == ["layers.base.tool_managers: unknown key"]


def test_load_rejects_tool_runners_in_a_flavor(tmp_path: Path) -> None:
    # given a shared flavour file declaring project-only tool runners
    flavors_dir = _flavor_file(
        tmp_path, 'distribution = "arch"\ntool_runners = ["just"]\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then tool_runners is reported as an unknown key
    assert error.value.problems == ["tool_runners: unknown key"]


def test_load_rejects_tool_runners_in_a_layer(tmp_path: Path) -> None:
    # given a layer declaring project-only tool runners
    flavors_dir = _flavor_with_layers(
        tmp_path, '[layers.base]\ntool_runners = ["just"]\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then tool_runners is reported as an unknown key
    assert error.value.problems == ["layers.base.tool_runners: unknown key"]


def test_load_accepts_valid_service_states(tmp_path: Path) -> None:
    # given a flavour with valid service states
    for state in ["enabled", "disabled", "masked"]:
        # Create a fresh directory for each flavor to avoid multiple defaults
        flavor_dir = tmp_path / f"flavors_{state}"
        flavor_dir.mkdir()
        flavor_file = flavor_dir / "arch.toml"
        flavor_file.write_text(f"""
            distribution = "arch"
            default = true
            [layers.base]
            services."sshd.service" = "{state}"
            """)

        # when loading the config
        config = load(flavor_dir)

        # then it succeeds and the service state is preserved
        assert (
            config.flavors["arch"].layers["base"].services.system["sshd.service"]
            == state
        )


def test_load_preserves_full_service_names(tmp_path: Path) -> None:
    # given a flavour with services using full names
    flavor_dir = tmp_path / "flavors"
    flavor_dir.mkdir()
    flavor_file = flavor_dir / "arch.toml"
    flavor_file.write_text("""
        distribution = "arch"
        default = true
        [layers.base]
        services."sshd.service" = "enabled"
        services."docker.socket" = "disabled"
        services."man-db.timer" = "masked"
        """)

    # when loading the config
    config = load(flavor_dir)

    # then full service names are preserved
    services = config.flavors["arch"].layers["base"].services.system
    assert services["sshd.service"] == "enabled"
    assert services["docker.socket"] == "disabled"
    assert services["man-db.timer"] == "masked"


def test_load_normalizes_short_service_names(tmp_path: Path) -> None:
    # given a flavour with services using short names (no suffix)
    flavor_dir = tmp_path / "flavors"
    flavor_dir.mkdir()
    flavor_file = flavor_dir / "arch.toml"
    flavor_file.write_text("""
        distribution = "arch"
        default = true
        [layers.base]
        services.sshd = "enabled"
        services.docker = "disabled"
        """)

    # when loading the config
    config = load(flavor_dir)

    # then short service names are normalized to include .service suffix
    services = config.flavors["arch"].layers["base"].services.system
    assert services["sshd.service"] == "enabled"
    assert services["docker.service"] == "disabled"


def test_load_rejects_invalid_service_states(tmp_path: Path) -> None:
    # given a flavour with an invalid service state
    flavors_dir = _flavor_file(
        tmp_path,
        """
        distribution = "arch"
        default = true
        [layers.base]
        services."sshd.service" = "invalid_state"
        """,
    )

    # when loading the config
    # then it raises a ConfigError
    with pytest.raises(ConfigError) as excinfo:
        load(flavors_dir)
    assert "Invalid service state 'invalid_state' for service 'sshd.service'" in str(
        excinfo.value
    )


def test_load_reads_user_services_from_the_user_sub_table(tmp_path: Path) -> None:
    # given a flavour with system and per-user services
    flavors_dir = _flavor_file(
        tmp_path,
        """
        distribution = "arch"
        default = true
        [layers.base.services]
        "sshd.service" = "enabled"
        [layers.base.services.user]
        "podman.socket" = "enabled"
        "waybar" = "disabled"
        """,
    )

    # when loading the config
    config = load(flavors_dir)

    # then system and user services are split, with short names normalized
    services = config.flavors["arch"].layers["base"].services
    assert services.system == {"sshd.service": "enabled"}
    assert services.user == {"podman.socket": "enabled", "waybar.service": "disabled"}


def test_load_rejects_invalid_state_in_user_services(tmp_path: Path) -> None:
    # given a flavour with an invalid state in the user services table
    flavors_dir = _flavor_file(
        tmp_path,
        """
        distribution = "arch"
        default = true
        [layers.base.services.user]
        "podman.socket" = "started"
        """,
    )

    # when loading the config
    # then it raises a ConfigError
    with pytest.raises(ConfigError) as excinfo:
        load(flavors_dir)
    assert "Invalid service state 'started' for service 'podman.socket'" in str(
        excinfo.value
    )


def test_load_rejects_user_services_given_as_a_single_state(tmp_path: Path) -> None:
    # given a flavour where services.user is a state string, not a table
    flavors_dir = _flavor_file(
        tmp_path,
        """
        distribution = "arch"
        default = true
        [layers.base]
        services.user = "enabled"
        """,
    )

    # when loading the config
    # then it raises a ConfigError
    with pytest.raises(ConfigError) as excinfo:
        load(flavors_dir)
    assert "'services.user' must be a table" in str(excinfo.value)


def test_load_rejects_unknown_fields_in_layers(tmp_path: Path) -> None:
    # given a layer declaring a field other than the known layer fields
    flavors_dir = _flavor_with_layers(tmp_path, "[layers.base]\nshared_state = true\n")

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the unknown field is reported by its path
    assert error.value.problems == ["layers.base.shared_state: unknown key"]


def _mock_pwent(name: str, uid: int):
    pwent = type("MockPwent", (), {"pw_name": name, "pw_uid": uid})()
    return patch("ask.config.pwd.getpwuid", return_value=pwent)


def test_resolve_user_mirrors_the_calling_user_when_fully_unset() -> None:
    # given a flavour with no user declared, and a calling host user
    flavor = Flavor(distribution="arch", shell=ShellOption(name="zsh"), user=User())

    # when resolving the user
    with _mock_pwent("hostuser", 1234):
        resolved = resolve_user(flavor)

    # then the user mirrors the calling host user, with a private group of the
    # same name and matching gid
    assert resolved == ResolvedUser(
        name="hostuser",
        uid=1234,
        shell="zsh",
        group_name="hostuser",
        gid=1234,
        extra_groups=[],
    )


def test_resolve_user_uses_declared_fields_over_the_calling_user() -> None:
    # given a flavour declaring a full user and group
    flavor = Flavor(
        distribution="arch",
        shell=ShellOption(name="bash"),
        user=User(
            name="raniz",
            uid=1000,
            extra_groups=["wheel"],
            group=Group(name="raniz", gid=1000),
        ),
    )

    # when resolving the user
    with _mock_pwent("hostuser", 1234):
        resolved = resolve_user(flavor)

    # then the declared fields are used verbatim, ignoring the calling host user
    assert resolved == ResolvedUser(
        name="raniz",
        uid=1000,
        shell="bash",
        group_name="raniz",
        gid=1000,
        extra_groups=["wheel"],
    )


def test_resolve_user_defaults_group_to_a_private_group_of_the_declared_user() -> None:
    # given a flavour declaring a user but no group
    flavor = Flavor(
        distribution="arch",
        shell=ShellOption(name="bash"),
        user=User(name="raniz", uid=1000),
    )

    # when resolving the user
    with _mock_pwent("hostuser", 1234):
        resolved = resolve_user(flavor)

    # then the group defaults to the declared user's own name and uid, not the
    # calling host user's
    assert resolved == ResolvedUser(
        name="raniz",
        uid=1000,
        shell="bash",
        group_name="raniz",
        gid=1000,
        extra_groups=[],
    )


def test_read_toml_reports_syntax_errors_with_the_offending_line(
    tmp_path: Path,
) -> None:
    # given a TOML file with an unterminated string on line 2
    path = tmp_path / "config.toml"
    path.write_text('a = 1\nshell = "zsh\nb = 2\n')

    # when reading it
    with pytest.raises(ConfigError) as error:
        read_toml(path)

    # then the error points at the line and column, with a caret under it
    assert str(error.value) == (
        f"Invalid TOML in {path} at line 2, column 13: Illegal character '\\n'\n"
        '   2 | shell = "zsh\n'
        "     |             ^"
    )


def test_config_error_falls_back_to_the_bare_message_without_a_position(
    tmp_path: Path,
) -> None:
    # given a decode error message that carries no line or column
    path = tmp_path / "config.toml"
    path.write_text("")
    decode_error = tomllib.TOMLDecodeError("Something unexpected")

    # when reading a file that fails with that error
    with (
        patch("ask.config.tomllib.load", side_effect=decode_error),
        pytest.raises(ConfigError) as error,
    ):
        read_toml(path)

    # then the message is reported as-is, without a snippet
    assert str(error.value) == f"Invalid TOML in {path}: Something unexpected"


def test_config_error_lists_every_problem() -> None:
    # given a configuration error with two problems
    error = ConfigError(Path("/cfg/config.toml"), ["shell.name: bad", "user.uid: bad"])

    # when rendering it
    message = str(error)

    # then each problem is listed on its own indented line under the file
    assert message == (
        "Invalid configuration in /cfg/config.toml:\n  shell.name: bad\n  user.uid: bad"
    )


def test_load_reports_syntax_errors_as_config_errors(tmp_path: Path) -> None:
    # given a flavour file with a syntax error
    flavors_dir = _flavor_file(tmp_path, "shell = \n")

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the error names the flavour file
    assert error.value.path == flavors_dir / "arch.toml"


def test_load_rejects_values_of_the_wrong_type(tmp_path: Path) -> None:
    # given a flavour user with a non-integer uid
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\n[user]\nuid = "1000"\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the wrongly typed value is reported by its path
    assert error.value.problems == ["user.uid: Input should be a valid integer"]


def test_load_rejects_shell_options_of_the_wrong_type(tmp_path: Path) -> None:
    # given a flavour shell table with a non-boolean option
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\n[shell]\nname = "zsh"\nzshrc = "yes"\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the option is reported by the path it has in the TOML file
    assert error.value.problems == ["shell.zshrc: Input should be a valid boolean"]


def test_load_reads_environment_variables_of_a_layer_and_its_agents(
    tmp_path: Path,
) -> None:
    # given a layer setting instance variables, variables for every agent, and
    # variables for one agent, removing one variable at each level
    flavors_dir = _flavor_with_layers(
        tmp_path,
        "[layers.base]\n"
        'env = { EDITOR = "nvim", PAGER = false }\n'
        "[layers.base.agents]\n"
        'env = { GIT_AUTHOR_NAME = "agent", LANG = false }\n'
        'codex = { auth = false, env = { FOO = "1", BAR = false } }\n',
    )

    # when loading the config
    config = load(flavors_dir)

    # then each set of variables is read at its own level
    assert config.flavors["arch"].layers["base"] == Layer(
        env={"EDITOR": "nvim", "PAGER": False},
        agents=AgentTable(
            env={"GIT_AUTHOR_NAME": "agent", "LANG": False},
            entries={
                "codex": AgentSettings(
                    options={"auth": False}, env={"FOO": "1", "BAR": False}
                )
            },
        ),
    )


@pytest.mark.parametrize("name", ["1ST", "MY-VAR", "MY VAR", ""])
def test_load_rejects_invalid_environment_variable_names(
    tmp_path: Path, name: str
) -> None:
    # given a layer setting a variable whose name a shell cannot export
    flavors_dir = _flavor_with_layers(
        tmp_path, f'[layers.base]\nenv = {{ "{name}" = "value" }}\n'
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the name is reported by the path it has in the TOML file
    assert error.value.problems == [
        f"layers.base.env.{name}: invalid environment variable name {name!r}"
    ]


@pytest.mark.parametrize("value", ["true", "1", "[]"])
def test_load_rejects_environment_variable_values_other_than_a_string_or_false(
    tmp_path: Path, value: str
) -> None:
    # given a layer setting a variable to a value that is not a string or false
    flavors_dir = _flavor_with_layers(
        tmp_path, f"[layers.base.agents]\nenv = {{ EDITOR = {value} }}\n"
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the value is reported by the path it has in the TOML file
    assert error.value.problems == [
        "layers.base.agents.env.EDITOR: Input should be a valid string or false"
    ]


def test_load_rejects_agent_options_of_the_wrong_type(tmp_path: Path) -> None:
    # given a layer agent table with a non-boolean option
    flavors_dir = _flavor_with_layers(
        tmp_path,
        "[layers.base.agents]\nclaude = { auth = 1 }\n",
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the option is reported by the path it has in the TOML file
    assert error.value.problems == [
        "layers.base.agents.claude.auth: Input should be a valid boolean"
    ]


def test_load_rejects_agents_that_are_neither_a_boolean_nor_a_table(
    tmp_path: Path,
) -> None:
    # given a layer setting an agent to a string
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base.agents]\nclaude = "yes"\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the agent is reported by the path it has in the TOML file
    assert error.value.problems == [
        "layers.base.agents.claude: Input should be a valid boolean or table"
    ]


def test_load_rejects_agents_that_are_not_a_table(tmp_path: Path) -> None:
    # given a layer declaring its agents as an array
    flavors_dir = _flavor_with_layers(
        tmp_path,
        '[layers.base]\nagents = ["claude"]\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the agents are reported as not being a table
    assert error.value.problems == ["layers.base.agents: Input should be a valid table"]


def test_load_rejects_shell_tables_without_a_name(tmp_path: Path) -> None:
    # given a flavour shell table that only sets options
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\n[shell]\nzshrc = true\n',
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then the missing name is reported
    assert error.value.problems == ["shell.name: Field required"]


def test_load_reports_every_problem_at_once(tmp_path: Path) -> None:
    # given a flavour with several unrelated problems
    flavors_dir = _flavor_file(
        tmp_path,
        'distribution = "arch"\nshell = 1\n'
        '[user]\nuid = "1000"\n'
        "[layers.base]\nbind_mount = []\n",
    )

    # when loading the config
    with pytest.raises(ConfigError) as error:
        load(flavors_dir)

    # then all of them are reported together
    assert error.value.problems == [
        "shell: Input should be a valid string or table",
        "user.uid: Input should be a valid integer",
        "layers.base.bind_mount: unknown key",
    ]


def test_read_toml_reports_files_that_cannot_be_read(tmp_path: Path) -> None:
    # given a configuration path that is a directory rather than a file
    path = tmp_path / "ask.toml"
    path.mkdir()

    # when reading it
    with pytest.raises(ConfigError) as error:
        read_toml(path)

    # then the error names the file and why it cannot be read
    assert str(error.value) == (
        f"Invalid configuration in {path}:\n  cannot read file: Is a directory"
    )


def test_read_toml_reports_files_that_are_not_utf8(tmp_path: Path) -> None:
    # given a configuration file with bytes that are not valid UTF-8
    path = tmp_path / "ask.toml"
    path.write_bytes(b'distribution = "\xff"\n')

    # when reading it
    with pytest.raises(ConfigError) as error:
        read_toml(path)

    # then the error names the file and that it is not UTF-8
    assert str(error.value) == (
        f"Invalid configuration in {path}:\n  file is not valid UTF-8"
    )


def _flavor_for(*paths: Path, default: bool = False) -> Flavor:
    return Flavor(
        distribution="arch",
        default=default,
        when=FlavorWhen(path=[re.compile(re.escape(str(path))) for path in paths]),
    )


def test_select_flavor_picks_the_flavor_whose_path_matches_the_project() -> None:
    # given a default flavour and a flavour applying to the project's path
    project_dir = Path("/home/raniz/src/apt")
    matching = _flavor_for(project_dir)
    cfg = Config(flavors={"arch": _flavor_for(default=True), "debian": matching})

    # when selecting the flavour for the project
    selected = select_flavor(cfg, project_dir)

    # then the matching flavour is selected over the default
    assert selected == ("debian", matching)


def test_select_flavor_falls_back_to_the_default_flavor() -> None:
    # given a default flavour and a flavour applying to another path
    default = _flavor_for(default=True)
    cfg = Config(
        flavors={
            "arch": default,
            "debian": _flavor_for(Path("/home/raniz/src/debconf")),
        }
    )

    # when selecting the flavour for a project no path matches
    selected = select_flavor(cfg, Path("/home/raniz/src/ask"))

    # then the default flavour is selected
    assert selected == ("arch", default)


def test_select_flavor_requires_the_whole_path_to_match() -> None:
    # given a default flavour and a flavour applying to a path that is a prefix
    # of the project's path
    default = _flavor_for(default=True)
    cfg = Config(
        flavors={"arch": default, "debian": _flavor_for(Path("/home/raniz/src/apt"))}
    )

    # when selecting the flavour for the project
    selected = select_flavor(cfg, Path("/home/raniz/src/apt-tools"))

    # then the prefix does not count as a match, and the default is selected
    assert selected == ("arch", default)


def test_select_flavor_rejects_several_matching_flavors() -> None:
    # given two flavours both applying to the project's path
    project_dir = Path("/home/raniz/src/apt")
    cfg = Config(
        flavors={"one": _flavor_for(project_dir), "two": _flavor_for(project_dir)}
    )

    # when selecting the flavour for the project
    with pytest.raises(FlavorError) as error:
        select_flavor(cfg, project_dir)

    # then both flavours are named
    assert str(error.value) == (
        "Several flavours apply to /home/raniz/src/apt: 'one', 'two'. "
        "Narrow their when.path so that only one matches."
    )


def test_select_flavor_rejects_projects_no_flavor_applies_to() -> None:
    # given only a flavour applying to another path, and no default
    cfg = Config(flavors={"debian": _flavor_for(Path("/home/raniz/src/debconf"))})

    # when selecting the flavour for a project no path matches
    with pytest.raises(FlavorError) as error:
        select_flavor(cfg, Path("/home/raniz/src/ask"))

    # then the error says that no flavour applies
    assert str(error.value) == (
        "No flavour applies to /home/raniz/src/ask. Add a flavour whose when.path "
        "matches it, or mark one with default = true."
    )
