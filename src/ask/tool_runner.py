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


@dataclass(frozen=True)
class Task:
    name: str = "task"

    def resolve(
        self,
        name: str,
        args: Sequence[str],
        project_dir: Path,
        capture: CaptureCommand,
    ) -> list[str] | None:
        if name.startswith("-") or "=" in name:
            return None
        discovery = capture(
            ["task", "--dir", str(project_dir), "--list-all", "--silent"]
        )
        if discovery.returncode != 0 or name not in discovery.stdout.splitlines():
            return None
        return ["task", "--dir", str(project_dir), name, "--", *args]


def _make_header(line: str) -> tuple[str, str] | None:
    """Return a database target name and its prerequisites, if line is a header."""
    if not line or line[0].isspace() or line.startswith("#"):
        return None
    for index, character in enumerate(line):
        if character != ":":
            continue
        end = index + 1
        if end < len(line) and line[end] == ":":
            end += 1
        if end == len(line) or line[end].isspace():
            target = line[:index]
            if target:
                return target, line[end:]
    return None


# https://www.gnu.org/software/make/manual/html_node/Special-Targets.html
_MAKE_SPECIAL_TARGETS = frozenset(
    {
        ".DEFAULT",
        ".DELETE_ON_ERROR",
        ".EXPORT_ALL_VARIABLES",
        ".IGNORE",
        ".INTERMEDIATE",
        ".LOW_RESOLUTION_TIME",
        ".NOTINTERMEDIATE",
        ".NOTPARALLEL",
        ".ONESHELL",
        ".PHONY",
        ".POSIX",
        ".PRECIOUS",
        ".SECONDEXPANSION",
        ".SECONDARY",
        ".SILENT",
        ".SUFFIXES",
        ".WAIT",
    }
)


def _is_suffix_rule(target: str, suffixes: set[str]) -> bool:
    if not target.startswith("."):
        return False
    return any(
        target.startswith(suffix) and target[len(suffix) :] in suffixes
        for suffix in suffixes
    )


def _make_database_has_target(output: str, name: str) -> bool:
    lines = output.splitlines()
    try:
        finished = next(
            index
            for index in range(len(lines) - 1, -1, -1)
            if lines[index].startswith("# Finished Make data base")
        )
        files_start = next(
            index for index in range(finished - 1, -1, -1) if lines[index] == "# Files"
        )
    except StopIteration:
        return False
    if any(line.strip() for line in lines[finished + 1 :]):
        return False

    files_end = next(
        (
            index
            for index in range(files_start + 1, finished)
            if lines[index].startswith("# files hash-table stats:")
        ),
        finished,
    )
    section = lines[files_start + 1 : files_end]

    suffixes: set[str] = set()
    for line in section:
        header = _make_header(line)
        if header is not None and header[0] == ".SUFFIXES":
            suffixes.update(header[1].split())

    current_target: str | None = None
    current_excluded = False
    pending_not_target = False
    found = False

    def finish_record() -> None:
        nonlocal current_target, current_excluded, found
        if current_target == name and not current_excluded:
            found = True
        current_target = None
        current_excluded = False

    for line in section:
        if line == "# Not a target:":
            finish_record()
            pending_not_target = True
            continue

        header = _make_header(line)
        if header is not None:
            finish_record()
            target, _ = header
            current_target = target
            current_excluded = (
                pending_not_target
                or target in _MAKE_SPECIAL_TARGETS
                or _is_suffix_rule(target, suffixes)
            )
            pending_not_target = False
            continue

        if current_target is not None and line.startswith(
            ("#  Builtin rule", "#  Implicit/static pattern stem:")
        ):
            current_excluded = True
        if line and not line[0].isspace() and not line.startswith("#"):
            finish_record()
            pending_not_target = False

    finish_record()
    return found


@dataclass(frozen=True)
class Make:
    name: str = "make"

    def resolve(
        self,
        name: str,
        args: Sequence[str],
        project_dir: Path,
        capture: CaptureCommand,
    ) -> list[str] | None:
        if name.startswith("-"):
            return None
        discovery = capture(
            [
                "make",
                "--directory",
                str(project_dir),
                "--no-print-directory",
                "--print-data-base",
                "--question",
            ]
        )
        if discovery.returncode not in (0, 1):
            return None
        if not _make_database_has_target(discovery.stdout, name):
            return None
        return [
            "make",
            "--directory",
            str(project_dir),
            "--no-print-directory",
            name,
            *args,
        ]


_TOOL_RUNNERS: dict[str, ToolRunner] = {
    "just": Just(),
    "make": Make(),
    "task": Task(),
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
