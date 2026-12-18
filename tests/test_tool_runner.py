from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from pydantic_core import PydanticCustomError

from ask import tool_runner
from ask.tool_runner import Just


def test_registry_contains_only_just() -> None:
    assert tool_runner.known_names() == ["just"]
    assert tool_runner.resolve("just") == Just()


@pytest.mark.parametrize("name", ["make", "task"])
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
