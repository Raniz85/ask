from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from pydantic_core import PydanticCustomError

from ask import tool_runner
from ask.incus import IncusError
from ask.tool_runner import Just, Make, Task

_MAKE_FINISHED = "# Finished Make data base on Fri Dec 18 07:00:44 2026\n"
_MAKE_DATABASE = (
    """\
# Variables

build := variable-build

# Implicit Rules

%.o: %.c
#  recipe to execute (from 'Makefile', line 1):
	@echo implicit

# Files

# Not a target:
builtin:
#  Builtin rule
#  Implicit rule search has not been done.
#  recipe to execute (built-in):
	@echo builtin

built-in-only:
#  Builtin rule
#  Implicit rule search has not been done.

# Not a target:
not-a-target:
#  Implicit rule search has not been done.

.c.o:
#  Implicit rule search has not been done.
#  recipe to execute (from 'Makefile', line 2):
	@echo suffix

.SUFFIXES: .c .o
#  Implicit rule search has not been done.

.PHONY: build clean
#  Implicit rule search has not been done.

.DEFAULT:
#  Implicit rule search has not been done.

.WAIT:
#  Implicit rule search has not been done.

.NOTINTERMEDIATE:
#  Implicit rule search has not been done.

.BUILD:
#  Implicit rule search has not been done.
#  recipe to execute (from 'Makefile', line 8):
	@echo ordinary

.c:
#  Implicit rule search has not been done.
#  recipe to execute (from 'Makefile', line 9):
	@echo suffix

100%:
#  Implicit rule search has not been done.
#  recipe to execute (from 'Makefile', line 10):
	@echo percent

implicit-only.img: implicit-only.src
#  Implicit rule search has been done.
#  Implicit/static pattern stem: 'implicit-only'
#  recipe to execute (from 'Makefile', line 11):
	@echo implicit

build: build-extra
#  Phony target (prerequisite of .PHONY).
#  Implicit rule search has not been done.
#  recipe to execute (from 'Makefile', line 5):
	@echo build

build-extra:
#  Implicit rule search has not been done.
#  recipe to execute (from 'Makefile', line 6):
	@echo extra

clean:
#  Phony target (prerequisite of .PHONY).
#  Implicit rule search has not been done.

two words: build-extra
#  Implicit rule search has not been done.
#  recipe to execute (from 'Makefile', line 7):
	@echo spaced

foo:bar: build-extra
#  Implicit rule search has not been done.

first:
#  Implicit rule search has not been done.

second:
#  Implicit rule search has not been done.

# files hash-table stats:
# Load=78/1024=8%, Rehash=0, Collisions=6/152=4%
"""
    + _MAKE_FINISHED
)


def _make() -> tool_runner.ToolRunner:
    return tool_runner.resolve("make")


def _task() -> tool_runner.ToolRunner:
    return tool_runner.resolve("task")


def test_registry_contains_just_make_and_task() -> None:
    assert tool_runner.known_names() == ["just", "make", "task"]
    assert tool_runner.resolve("just") == Just()
    assert tool_runner.resolve("make") == Make()
    assert tool_runner.resolve("task") == Task()
    assert tool_runner.check_name("make") == "make"
    assert tool_runner.check_name("task") == "task"


@pytest.mark.parametrize("name", ["unknown"])
def test_check_name_rejects_unsupported_runners(name: str) -> None:
    with pytest.raises(PydanticCustomError, match="unknown tool runner"):
        tool_runner.check_name(name)


def test_check_name_rejects_removing_a_runner() -> None:
    with pytest.raises(PydanticCustomError, match="cannot be removed"):
        tool_runner.check_name("-just")


def test_just_discovers_an_exact_recipe_and_constructs_argv(tmp_path: Path) -> None:
    # given a captured command returning a summary containing the recipe
    project_dir = tmp_path / "project"
    discovery = Mock(returncode=0, stdout="other\tbuild\nbuild-extra\n", stderr="")
    capture = Mock(return_value=discovery)

    # when resolving the recipe with arguments
    with patch("ask.tool_runner.subprocess.run", return_value=discovery) as host_run:
        command = Just().resolve(
            "build", ("--verbose", "two words"), project_dir, capture
        )

    # then discovery uses the injected command and the recipe receives its args
    assert command == [
        "just",
        "--ceiling",
        str(project_dir),
        "build",
        "--verbose",
        "two words",
    ]
    capture.assert_called_once_with(
        ["just", "--ceiling", str(project_dir), "--summary"]
    )
    host_run.assert_not_called()


def test_just_does_not_match_a_recipe_name_substring(tmp_path: Path) -> None:
    # given a summary containing the target only within longer recipe names
    discovery = Mock(returncode=0, stdout="build-extra prebuild\n", stderr="")
    capture = Mock(return_value=discovery)

    # when resolving the shorter name
    with patch("ask.tool_runner.subprocess.run", return_value=discovery):
        command = Just().resolve("build", (), tmp_path, capture)

    # then neither substring is treated as an exact recipe name
    assert command is None
    capture.assert_called_once()


@pytest.mark.parametrize(
    "stderr",
    ["just: no justfile found", "just: discovery failed"],
    ids=["no-justfile", "unsuccessful"],
)
def test_just_returns_none_when_discovery_is_unsuccessful(
    tmp_path: Path, stderr: str
) -> None:
    # given unsuccessful guest discovery, even with the name in its output
    discovery = Mock(returncode=1, stdout="build\n", stderr=stderr)
    capture = Mock(return_value=discovery)

    # when resolving the recipe
    with patch("ask.tool_runner.subprocess.run", return_value=discovery):
        command = Just().resolve("build", (), tmp_path, capture)

    # then the runner has no matching target
    assert command is None
    capture.assert_called_once()


def test_just_propagates_capture_infrastructure_errors(tmp_path: Path) -> None:
    # given an infrastructure failure rather than a guest command exit
    capture = Mock(side_effect=RuntimeError("incus failed"))

    # when resolving a recipe
    with (
        patch(
            "ask.tool_runner.subprocess.run",
            return_value=Mock(returncode=1, stdout="", stderr=""),
        ),
        pytest.raises(RuntimeError, match="incus failed"),
    ):
        Just().resolve("build", (), tmp_path, capture)

    # then the infrastructure error is not mistaken for an unmatched recipe
    capture.assert_called_once()


@pytest.mark.parametrize("name", ["build", "two words", " padded ", "b", "alias"])
def test_task_discovers_exact_names_and_constructs_argv(
    tmp_path: Path, name: str
) -> None:
    # given silent list-all output with tasks, an alias, and names containing spaces
    project_dir = tmp_path / "project"
    capture = Mock(
        return_value=Mock(
            returncode=0,
            stdout="build\nbuild-extra\ntwo words\n padded \nb\nalias\n",
            stderr="",
        )
    )

    # when resolving each complete listed name
    with patch("ask.tool_runner.subprocess.run") as host_run:
        command = _task().resolve(name, (), project_dir, capture)

    # then the complete line is preserved in the Task execution argv
    assert command == ["task", "--dir", str(project_dir), name, "--"]
    capture.assert_called_once_with(
        ["task", "--dir", str(project_dir), "--list-all", "--silent"]
    )
    host_run.assert_not_called()


def test_task_constructs_argv_with_cli_args_after_the_separator(
    tmp_path: Path,
) -> None:
    # given a discovered task and arguments that must not be parsed by Task
    project_dir = tmp_path / "project"
    capture = Mock(return_value=Mock(returncode=0, stdout="build\n", stderr=""))

    # when resolving the task with options, spaces, and assignment-like arguments
    command = _task().resolve(
        "build", ("--verbose", "two words", "NAME=value"), project_dir, capture
    )

    # then every argument follows the CLI_ARGS separator
    assert command == [
        "task",
        "--dir",
        str(project_dir),
        "build",
        "--",
        "--verbose",
        "two words",
        "NAME=value",
    ]


@pytest.mark.parametrize(
    ("name", "stdout"),
    [
        ("build", "build-extra\nprebuild\n"),
        ("build", "build extra\n"),
        ("build", " build \n"),
        ("two", "two words\n"),
        ("two words", "two  words\n"),
        ("internal", "build\n"),
    ],
    ids=[
        "substring",
        "partial-line",
        "surrounding-spaces",
        "prefix",
        "spacing",
        "unlisted-internal",
    ],
)
def test_task_requires_an_entire_listed_line(
    tmp_path: Path, name: str, stdout: str
) -> None:
    # given output that does not contain the requested name as a complete line
    capture = Mock(return_value=Mock(returncode=0, stdout=stdout, stderr=""))

    # when resolving the name
    command = _task().resolve(name, (), tmp_path, capture)

    # then substrings, partial lines, and unlisted internal tasks do not match
    assert command is None


@pytest.mark.parametrize(
    "name", ["-build", "--list", "NAME=value", "two=words", "=value"]
)
def test_task_rejects_option_and_assignment_like_names_before_capture(
    tmp_path: Path, name: str
) -> None:
    # given a name Task would parse as an option or variable assignment
    capture = Mock()

    # when resolving the ambiguous name
    command = _task().resolve(name, (), tmp_path, capture)

    # then no discovery or differently interpreted invocation is attempted
    assert command is None
    capture.assert_not_called()


@pytest.mark.parametrize(
    "returncode", [1, 100, 102], ids=["guest-error", "no-taskfile", "invalid-taskfile"]
)
def test_task_returns_none_for_unsuccessful_guest_discovery(
    tmp_path: Path, returncode: int
) -> None:
    # given an unsuccessful guest result even with the name in partial output
    project_dir = tmp_path / "project"
    capture = Mock(
        return_value=Mock(returncode=returncode, stdout="build\n", stderr="failed")
    )

    # when resolving the task
    command = _task().resolve("build", (), project_dir, capture)

    # then only guest status 0 can produce a match
    assert command is None
    capture.assert_called_once_with(
        ["task", "--dir", str(project_dir), "--list-all", "--silent"]
    )


def test_task_returns_none_when_the_guest_binary_is_missing(tmp_path: Path) -> None:
    # given the guest shell reporting that task is not installed
    capture = Mock(
        return_value=Mock(returncode=127, stdout="build\n", stderr="task: not found")
    )

    # when resolving the task
    command = _task().resolve("build", (), tmp_path, capture)

    # then the partial output is not trusted
    assert command is None
    capture.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [RuntimeError("incus failed"), IncusError("incus status 255")],
    ids=["infrastructure-exception", "status-255"],
)
def test_task_propagates_capture_infrastructure_errors(
    tmp_path: Path, error: Exception
) -> None:
    # given an infrastructure failure rather than a guest command exit
    capture = Mock(side_effect=error)

    # when resolving a task
    with (
        patch("ask.tool_runner.subprocess.run") as host_run,
        pytest.raises(type(error)) as raised,
    ):
        _task().resolve("build", (), tmp_path, capture)

    # then capture failures, including status 255, are not mistaken for no match
    assert raised.value is error
    capture.assert_called_once()
    host_run.assert_not_called()


@pytest.mark.parametrize("name", ["-j4", "--warn-undefined-variables"])
def test_make_rejects_option_like_targets_before_capture(
    tmp_path: Path, name: str
) -> None:
    # given a target name that Make would parse as an option
    capture = Mock()

    # when resolving the option-like name
    command = _make().resolve(name, (), tmp_path, capture)

    # then no discovery or ambiguous native option invocation is attempted
    assert command is None
    capture.assert_not_called()


@pytest.mark.parametrize("returncode", [0, 1], ids=["up-to-date", "out-of-date"])
def test_make_discovers_a_target_and_constructs_make_argv(
    tmp_path: Path, returncode: int
) -> None:
    # given a complete guest database and a normal question-status result
    project_dir = tmp_path / "project"
    discovery = Mock(returncode=returncode, stdout=_MAKE_DATABASE, stderr="")
    capture = Mock(return_value=discovery)

    # when resolving a target with Make command-line arguments
    with patch("ask.tool_runner.subprocess.run", return_value=discovery) as host_run:
        command = _make().resolve(
            "build", ("-j4", "two words", "VARIABLE=value"), project_dir, capture
        )

    # then discovery and execution use the same project root and Make semantics
    assert command == [
        "make",
        "--directory",
        str(project_dir),
        "--no-print-directory",
        "build",
        "-j4",
        "two words",
        "VARIABLE=value",
    ]
    capture.assert_called_once_with(
        [
            "make",
            "--directory",
            str(project_dir),
            "--no-print-directory",
            "--print-data-base",
            "--question",
        ]
    )
    host_run.assert_not_called()


@pytest.mark.parametrize(
    "name",
    [
        "build-extra",
        "clean",
        "two words",
        "foo:bar",
        "first",
        "second",
        "100%",
        ".c",
        ".BUILD",
    ],
)
def test_make_matches_each_complete_explicit_target_record(
    tmp_path: Path, name: str
) -> None:
    # given separate database records, including multi-target and escaped names
    capture = Mock(return_value=Mock(returncode=1, stdout=_MAKE_DATABASE, stderr=""))

    # when resolving each complete target name
    command = _make().resolve(name, (), tmp_path, capture)

    # then the complete record name is matched without splitting it
    assert command is not None
    assert command[-1] == name


def test_make_does_not_match_substrings_prerequisites_comments_or_recipes(
    tmp_path: Path,
) -> None:
    # given no explicit build record, but build in other kinds of database text
    database = _MAKE_DATABASE.replace("build: build-extra\n", "other: build\n")
    capture = Mock(return_value=Mock(returncode=0, stdout=database, stderr=""))

    # when resolving the shorter name
    command = _make().resolve("build", (), tmp_path, capture)

    # then only an actual explicit target record could match
    assert command is None


@pytest.mark.parametrize(
    "name",
    [
        "builtin",
        "built-in-only",
        "not-a-target",
        "%.o",
        "implicit-only.img",
        ".c.o",
        ".PHONY",
        ".DEFAULT",
        ".WAIT",
        ".NOTINTERMEDIATE",
    ],
)
def test_make_excludes_non_explicit_and_special_records(
    tmp_path: Path, name: str
) -> None:
    # given builtin, implicit, suffix, not-a-target, and special records
    capture = Mock(return_value=Mock(returncode=0, stdout=_MAKE_DATABASE, stderr=""))

    # when resolving one of those names
    command = _make().resolve(name, (), tmp_path, capture)

    # then none is exposed as a project target
    assert command is None


@pytest.mark.parametrize(
    "returncode",
    [2, 3, 127],
    ids=["make-error", "other-error", "missing-binary"],
)
def test_make_returns_none_for_unsuccessful_guest_discovery(
    tmp_path: Path, returncode: int
) -> None:
    # given an unsuccessful guest result with a target in partial output
    capture = Mock(
        return_value=Mock(returncode=returncode, stdout=_MAKE_DATABASE, stderr="failed")
    )

    # when resolving the target
    command = _make().resolve("build", (), tmp_path, capture)

    # then the output is not trusted and no command is returned
    assert command is None


def test_make_rejects_partial_database_output(tmp_path: Path) -> None:
    # given a matching record but no completed database marker
    capture = Mock(
        return_value=Mock(
            returncode=0,
            stdout=_MAKE_DATABASE.replace(_MAKE_FINISHED, ""),
            stderr="",
        )
    )

    # when resolving the target
    command = _make().resolve("build", (), tmp_path, capture)

    # then partial output is not a successful discovery
    assert command is None


@pytest.mark.parametrize(("name", "matches"), [("build", True), ("inner-only", False)])
def test_make_selects_the_last_complete_database(
    tmp_path: Path, name: str, matches: bool
) -> None:
    # given an inner recursive Make database followed by the outer database
    inner = _MAKE_DATABASE.replace(
        "build: build-extra\n", "inner-only: build-extra\n", 1
    )
    capture = Mock(
        return_value=Mock(returncode=1, stdout=inner + _MAKE_DATABASE, stderr="")
    )

    # when resolving a name from either database
    command = _make().resolve(name, (), tmp_path, capture)

    # then only the outer/last complete database is considered
    assert (command is not None) is matches


def test_make_rejects_trailing_partial_database_output(tmp_path: Path) -> None:
    # given a complete database followed by an incomplete recursive database
    capture = Mock(
        return_value=Mock(
            returncode=0,
            stdout=_MAKE_DATABASE
            + "# Variables\n\npartial := true\n# Files\n\nbuild:\n",
            stderr="",
        )
    )

    # when resolving a target from the complete database
    command = _make().resolve("build", (), tmp_path, capture)

    # then trailing partial output invalidates discovery
    assert command is None


def test_make_ignores_targets_outside_the_files_section(tmp_path: Path) -> None:
    # given a target-looking variable and implicit rule outside # Files
    database = (
        """\
# Variables

build := from-a-variable

# Implicit Rules

build: build-extra
#  recipe to execute (from 'Makefile', line 1):
	@echo build

# Files

other:
#  Implicit rule search has not been done.

# files hash-table stats:
"""
        + _MAKE_FINISHED
    )
    capture = Mock(return_value=Mock(returncode=0, stdout=database, stderr=""))

    # when resolving the name outside the file records
    command = _make().resolve("build", (), tmp_path, capture)

    # then only the complete Files section is considered
    assert command is None


def test_make_propagates_capture_infrastructure_errors(tmp_path: Path) -> None:
    # given an infrastructure failure rather than a guest command exit
    capture = Mock(side_effect=RuntimeError("incus failed"))

    # when resolving a target
    with (
        patch("ask.tool_runner.subprocess.run") as host_run,
        pytest.raises(RuntimeError, match="incus failed"),
    ):
        _make().resolve("build", (), tmp_path, capture)

    # then the infrastructure error is not mistaken for an unmatched target
    capture.assert_called_once()
    host_run.assert_not_called()
