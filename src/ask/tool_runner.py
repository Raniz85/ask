import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pydantic_core import PydanticCustomError

from ask.problems import unknown_name
from ask.removal import is_removal

CaptureCommand = Callable[[list[str]], subprocess.CompletedProcess[str]]


class ToolRunner(Protocol):
    def resolve(
        self,
        name: str,
        args: Sequence[str],
        project_dir: Path,
        capture: CaptureCommand,
    ) -> list[str] | None: ...


@dataclass(frozen=True)
class Just:
    name: str = "just"

    def resolve(
        self,
        name: str,
        args: Sequence[str],
        project_dir: Path,
        capture: CaptureCommand,
    ) -> list[str] | None:
        discovery = capture(["just", "--ceiling", str(project_dir), "--summary"])
        if discovery.returncode != 0 or name not in discovery.stdout.split():
            return None
        return ["just", "--ceiling", str(project_dir), name, *args]


_TOOL_RUNNERS: dict[str, ToolRunner] = {
    "just": Just(),
}


def known_names() -> list[str]:
    return sorted(_TOOL_RUNNERS)


def resolve(name: str) -> ToolRunner:
    try:
        return _TOOL_RUNNERS[name]
    except KeyError:
        raise ValueError(f"no known tool runner named {name!r}") from None


def check_name(name: str) -> str:
    if is_removal(name):
        raise PydanticCustomError(
            "tool_runner_removal",
            "tool runners are only enabled by ask.toml and cannot be removed with '-'",
        )
    if name not in _TOOL_RUNNERS:
        raise unknown_name("tool runner", name, known_names())
    return name
