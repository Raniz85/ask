from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import ANY, Mock, patch

import pytest

from ask import app, main, run
from ask.cli import _prepared_run, _Shortcut
from ask.config import ConfigError
from ask.errors import AskError
from ask.incus import InstanceSnapshot


@contextmanager
def _app_raising(error: BaseException) -> Iterator[None]:
    with patch("ask.app", side_effect=error):
        yield


@pytest.fixture(autouse=True)
def _terminal_width(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "60")


def test_run_reports_config_errors_without_a_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # given a command that fails on an invalid configuration
    error = ConfigError(Path("/cfg/config.toml"), ["shell.name: bad"])

    # when running the CLI
    with _app_raising(error), pytest.raises(SystemExit) as exit_info:
        run([], debug=False)

    # then the error is printed to stderr and the process exits with status 1
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == (
        "╭─ Error ──────────────────────────────────────────────────╮\n"
        "│ Invalid configuration in /cfg/config.toml:               │\n"
        "│   shell.name: bad                                        │\n"
        "╰──────────────────────────────────────────────────────────╯\n"
    )


def test_run_reports_ask_errors_without_a_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # given a command that fails with an error meant for the user
    error = AskError("something the user can fix")

    # when running the CLI
    with _app_raising(error), pytest.raises(SystemExit) as exit_info:
        run([], debug=False)

    # then the error is printed to stderr and the process exits with status 1
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == (
        "╭─ Error ──────────────────────────────────────────────────╮\n"
        "│ something the user can fix                               │\n"
        "╰──────────────────────────────────────────────────────────╯\n"
    )


def test_run_reports_unexpected_errors_without_a_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # given a command that fails with an error ask does not anticipate
    error = RuntimeError("boom")

    # when running the CLI without debugging enabled
    with _app_raising(error), pytest.raises(SystemExit) as exit_info:
        run([], debug=False)

    # then the error type and message are printed along with how to get the
    # traceback, and the process exits with status 1
    assert exit_info.value.code == 1
    assert capsys.readouterr().err == (
        "╭─ Error ──────────────────────────────────────────────────╮\n"
        "│ Unexpected error: RuntimeError: boom                     │\n"
        "│ Run with --debug or ASK_DEBUG=1 for the full traceback.  │\n"
        "╰──────────────────────────────────────────────────────────╯\n"
    )


def test_run_reports_interruption_without_a_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # given a command interrupted by the user pressing Ctrl-C
    error = KeyboardInterrupt()

    # when running the CLI
    with _app_raising(error), pytest.raises(SystemExit) as exit_info:
        run([], debug=False)

    # then the interruption is reported and the process exits with status 130
    assert exit_info.value.code == 130
    assert capsys.readouterr().err == (
        "╭─ Error ──────────────────────────────────────────────────╮\n"
        "│ Interrupted.                                             │\n"
        "╰──────────────────────────────────────────────────────────╯\n"
    )


@pytest.mark.parametrize(
    "error", [AskError("user error"), RuntimeError("boom")], ids=repr
)
def test_run_reraises_errors_when_debugging(error: Exception) -> None:
    # given a command that fails

    # when running the CLI with debugging enabled
    with _app_raising(error), pytest.raises(Exception) as raised:
        run([], debug=True)

    # then the original error propagates so Python prints its traceback
    assert raised.value is error


def test_run_configures_debug_logging_when_debugging() -> None:
    # given a command that fails
    error = RuntimeError("boom")

    # when running the CLI with debugging enabled
    with (
        _app_raising(error),
        patch("ask.configure_debug") as configure,
        pytest.raises(Exception) as raised,
    ):
        run([], debug=True)

    # then the original error propagates and debug logging is configured
    assert raised.value is error
    configure.assert_called_once_with()


def test_run_does_not_configure_debug_logging_without_debugging() -> None:
    # given a command that fails
    error = AskError("user error")

    # when running the CLI without debugging enabled
    with (
        _app_raising(error),
        patch("ask.configure_debug") as configure,
        pytest.raises(SystemExit),
    ):
        run([], debug=False)

    # then debug logging is not configured
    configure.assert_not_called()


def test_run_dispatches_an_unknown_command_that_matches_one_agent() -> None:
    # given an unknown command that resolves to the agent command
    with (
        patch("ask.app") as app_mock,
        patch("ask.resolve_shortcut", return_value=_Shortcut("agent")) as resolve_mock,
    ):
        app_mock.resolved_commands.return_value = []
        run(["claude", "--gui"], debug=False)

    # then the command is re-dispatched as `ask agent` with the arguments passed through
    resolve_mock.assert_called_once_with("claude", ("--gui",))
    app_mock.assert_called_once_with(["agent", "--", "claude", "--gui"])


def test_run_dispatches_an_unknown_command_that_matches_one_script() -> None:
    # given an unknown command that resolves to the run command
    with (
        patch("ask.app") as app_mock,
        patch("ask.resolve_shortcut", return_value=_Shortcut("run")) as resolve_mock,
    ):
        app_mock.resolved_commands.return_value = []
        run(["build", "-v"], debug=False)

    # then the command is re-dispatched as `ask run` with the arguments passed through
    resolve_mock.assert_called_once_with("build", ("-v",))
    app_mock.assert_called_once_with(["run", "--", "build", "-v"])


def test_run_executes_a_just_shortcut_with_one_prepared_discovery(
    tmp_path: Path,
) -> None:
    # given a stopped container, a child cwd, distinct identity and merged env
    project_dir = tmp_path / "my-project"
    child_dir = project_dir / "child"
    child_dir.mkdir(parents=True)
    (project_dir / "ask.toml").write_text(
        'tool_runners = ["just"]\nenv = { HOME = "configured", LANG = "C.UTF-8" }\n'
    )
    flavors_dir = tmp_path / "flavors"
    flavors_dir.mkdir()
    (flavors_dir / "arch.toml").write_text(
        'distribution = "arch"\ndefault = true\n'
        '[user]\nname = "raniz"\nuid = 1000\n[user.group]\ngid = 2000\n'
    )
    discovery = Mock(returncode=0, stdout="build\n", stderr="")
    expected_env = {
        "HOME": "/home/raniz",
        "LANG": "C.UTF-8",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
    }

    # when dispatching a bare recipe shortcut with trailing arguments
    with (
        patch("ask.tool_runner.subprocess.run", return_value=discovery) as host_run,
        patch("ask.cli.Path.cwd", return_value=child_dir),
        patch("ask.cli.config.default_dir", return_value=flavors_dir),
        patch("ask.cli.incus.Container") as container_cls,
        patch("ask.cli._configuration_changed", return_value=False),
        patch("ask.cli._convergence_is_stale", return_value=False),
        patch("ask.cli.gui_support.session") as session,
        pytest.raises(SystemExit) as exit_info,
    ):
        container = container_cls.return_value
        container.snapshot.return_value = InstanceSnapshot(status="Stopped", config={})
        container.capture_command.return_value = discovery
        container.exec_command.return_value = 7
        session.return_value.__enter__.return_value = {}
        run(["build", "--verbose", "two words"], debug=False)

    # then startup, discovery, session and execution each happen exactly once
    host_run.assert_not_called()
    container.snapshot.assert_called_once_with()
    container.start.assert_called_once_with()
    container.capture_command.assert_called_once_with(
        1000,
        2000,
        child_dir,
        ["just", "--ceiling", str(project_dir), "--summary"],
        env=expected_env,
    )
    container.start_user_manager.assert_called_once_with(1000)
    container.exec_command.assert_called_once_with(
        1000,
        2000,
        child_dir,
        [
            "just",
            "--ceiling",
            str(project_dir),
            "build",
            "--verbose",
            "two words",
        ],
        env=expected_env,
    )
    assert exit_info.value.code == 7
    session.return_value.__exit__.assert_called_once()
    assert _prepared_run.get() is None


def test_run_reports_an_error_when_an_unknown_command_is_ambiguous(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # given an unknown command that matches both an agent and a script
    with (
        patch("ask.app") as app_mock,
        patch(
            "ask.resolve_shortcut",
            side_effect=AskError(
                "Ambigous command 'claude'; use `ask agent claude` or `ask run claude`."
            ),
        ),
    ):
        app_mock.resolved_commands.return_value = []
        with pytest.raises(SystemExit) as exit_info:
            run(["claude"], debug=False)

    # then the error is printed to stderr, pointing at ask agent and ask run
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "ask agent" in err
    assert "ask run" in err
    app_mock.assert_not_called()


def test_run_passes_an_unmatched_command_through_to_cyclopts() -> None:
    # given an unknown command that matches neither an agent nor a script
    with (
        patch("ask.app") as app_mock,
        patch("ask.resolve_shortcut", return_value=None) as resolve_mock,
    ):
        app_mock.resolved_commands.return_value = []
        run(["nope"], debug=False)

    # then the tokens are passed to the app untouched for cyclopts to reject
    resolve_mock.assert_called_once_with("nope", ())
    app_mock.assert_called_once_with(["nope"])


def test_run_passes_known_commands_through_unchanged() -> None:
    # given a token that is already a registered command
    with (
        patch("ask.app") as app_mock,
        patch("ask.resolve_shortcut") as resolve_mock,
    ):
        app_mock.resolved_commands.return_value = ["converge"]
        run(["converge", "--create"], debug=False)

    # then the tokens are passed to the app untouched
    resolve_mock.assert_not_called()
    app_mock.assert_called_once_with(["converge", "--create"])


def test_run_passes_flags_through_unchanged() -> None:
    # given a token that is a flag, not a command name
    with (
        patch("ask.app") as app_mock,
        patch("ask.resolve_shortcut") as resolve_mock,
    ):
        app_mock.resolved_commands.return_value = []
        run(["--help"], debug=False)

    # then the tokens are passed to the app untouched
    resolve_mock.assert_not_called()
    app_mock.assert_called_once_with(["--help"])


@pytest.mark.parametrize(
    ("tokens", "env", "expected_tokens", "expected_debug"),
    [
        (["converge"], {}, ("converge",), False),
        (["--debug", "converge"], {}, ("converge",), True),
        (["converge"], {"ASK_DEBUG": "1"}, ("converge",), True),
        (["converge"], {"ASK_DEBUG": ""}, ("converge",), False),
        (["exec", "--", "ls", "--debug"], {}, ("exec", "--", "ls", "--debug"), False),
    ],
)
def test_main_runs_the_command_with_the_resolved_debug_setting(
    monkeypatch: pytest.MonkeyPatch,
    tokens: list[str],
    env: dict[str, str],
    expected_tokens: tuple[str, ...],
    expected_debug: bool,
) -> None:
    # given an environment that may enable debugging
    monkeypatch.delenv("ASK_DEBUG", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    # when running the CLI with the given arguments
    with patch("ask.run") as run_mock, pytest.raises(SystemExit) as exit_info:
        main(tokens)

    # then the command tokens after --debug are run with the resolved debug
    # setting, and the process exits successfully
    run_mock.assert_called_once_with(expected_tokens, debug=expected_debug)
    assert exit_info.value.code == 0


@pytest.mark.parametrize(
    ("tokens", "expected_tokens"),
    [
        (["exec", "foo", "--option"], ("exec", "--", "foo", "--option")),
        (["exec", "--gui", "foo", "--gui"], ("exec", "--gui", "--", "foo", "--gui")),
        (["exec", "--gui=true", "foo"], ("exec", "--gui=true", "--", "foo")),
        (["exec", "--", "foo", "--gui"], ("exec", "--", "foo", "--gui")),
        (["exec", "foo", "--help"], ("exec", "--", "foo", "--help")),
        (["exec", "--gui"], ("exec", "--gui")),
        (["run", "test", "-v"], ("run", "--", "test", "-v")),
        (
            ["run", "--create", "--no-converge", "test", "--create"],
            ("run", "--create", "--no-converge", "--", "test", "--create"),
        ),
        (["agent", "--resume"], ("agent", "--", "--resume")),
        (["agent", "claude", "--gui"], ("agent", "--", "claude", "--gui")),
        (["converge", "--create"], ("converge", "--create")),
        (["--debug", "exec", "ls", "--debug"], ("exec", "--", "ls", "--debug")),
        (
            ["-p", "/project", "exec", "ls", "-la"],
            ("exec", "--", "ls", "-la"),
        ),
        (
            ["--path=/project", "run", "test", "-v"],
            ("run", "--", "test", "-v"),
        ),
        (["-p", "/project", "converge"], ("converge",)),
        (["-p", "/project"], ()),
    ],
)
def test_main_passes_everything_after_the_command_through_unparsed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tokens: list[str],
    expected_tokens: tuple[str, ...],
) -> None:
    # given an environment without debugging enabled, and a real directory
    # for the global --path option to change to
    monkeypatch.delenv("ASK_DEBUG", raising=False)
    (tmp_path / "project").mkdir()
    tokens = [token.replace("/project", str(tmp_path / "project")) for token in tokens]
    expected_tokens = tuple(
        token.replace("/project", str(tmp_path / "project"))
        for token in expected_tokens
    )

    # when running a command whose trailing arguments belong to another program
    with patch("ask.run") as run_mock, pytest.raises(SystemExit):
        main(tokens)

    # then ask's own options are kept, and everything from the first other
    # argument onwards is separated so ask does not parse it
    run_mock.assert_called_once_with(expected_tokens, debug=ANY)


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (
            ["enter", "--create", "--converge"],
            {"create_missing": True, "converge_changed": True},
        ),
        (["exec", "--no-converge", "true"], {"converge_changed": False}),
        (["converge", "--create"], {"create_missing": True}),
        (["exec", "--", "ls", "--create"], {}),
    ],
)
def test_commands_accept_create_and_converge_flags(
    tokens: list[str], expected: dict[str, bool]
) -> None:
    # given the ask CLI app

    # when parsing a command with create and converge flags
    _, bound, _ = app.parse_args(tokens)

    # then the flags are bound to the command's keyword arguments
    assert bound.kwargs == expected


def test_config_command_is_registered() -> None:
    # given the ask CLI app
    # then the resolved configuration dump is available as `ask config`
    assert "config" in app.resolved_commands()


@pytest.mark.parametrize("command", ["restart", "create", "stop", "destroy"])
def test_create_and_converge_flags_do_not_appear_in_help_for_commands_that_do_not_accept_them(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    # given a command that does not accept --create or --converge

    # when getting the help for the command
    with pytest.raises(SystemExit):
        app.meta([command, "--help"])

    # then the help output does not contain --create or --converge
    help_output = capsys.readouterr().out
    assert "--create" not in help_output
    assert "--converge" not in help_output


def test_main_changes_directory_before_running_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # given a directory to run from, run from elsewhere
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "project"
    target.mkdir()

    # when running ask -p <target> with a command
    with patch("ask.run") as run_mock, pytest.raises(SystemExit):
        main(["-p", str(target), "converge"])

    # then the working directory is the given path while the command runs
    assert Path.cwd() == target
    run_mock.assert_called_once_with(("converge",), debug=ANY)


def test_main_reports_an_unusable_path_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # given a path that is not a directory
    monkeypatch.chdir(tmp_path)
    missing = tmp_path / "missing"

    # when running ask -p <missing>
    with pytest.raises(SystemExit) as exit_info:
        main(["-p", str(missing), "converge"])

    # then the error is reported without a traceback, and the directory is
    # left unchanged
    assert exit_info.value.code == 1
    assert "Cannot run from" in capsys.readouterr().err
    assert Path.cwd() == tmp_path
