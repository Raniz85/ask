"""Generate the configuration reference and JSON Schema for Ask's TOML files.

The docs carry hand-written prose around
`<!-- ask:gen:<name> -->` markers; the content inside each marker is
generated from the pydantic schemas of the configuration dataclasses
and the cyclopts app's registered commands.
Run `just docs` after changing a configuration struct, CLI signature, or schema.
"""

import importlib
import inspect
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import TypeAdapter

# ask.agent and ask.ide are shadowed by the CLI commands in ask/__init__.py
agent = importlib.import_module("ask.agent")
ide = importlib.import_module("ask.ide")
shell = importlib.import_module("ask.shell")
tool_manager = importlib.import_module("ask.tool_manager")
tool_runner = importlib.import_module("ask.tool_runner")
from ask import app
from ask.config import ALLOWED_SERVICE_STATES, Config, Flavor
from ask.incus import known_distributions
from ask.manifest import Manifest
from ask.schema import SCHEMA_URL

_BEGIN = "<!-- ask:gen:{name} -->"
_MARK_RE = re.compile(
    r"<!-- ask:gen:(?P<name>[\w-]+) -->\n(?P<body>.*?)<!-- /ask:gen -->\n",
    re.DOTALL,
)

_TYPE_HINTS = {
    "string": "string",
    "boolean": "boolean",
    "integer": "integer",
    "array": "list",
    "object": "table",
    "regex": "pattern",
}


def _type(node: dict, defs: dict) -> str:
    """A TOML-ish type name for a (possibly $ref/anyOf) schema node."""
    if "$ref" in node:
        return _type(defs[node["$ref"].split("/")[-1]], defs)
    if "anyOf" in node:
        parts = [
            part
            for part in node["anyOf"]
            if part.get("type") != "null" or "anyOf" not in node
        ]
        return " or ".join(_type(part, defs) for part in parts) or "none"
    extra = node.get("additionalProperties")
    if isinstance(extra, dict):
        return f"table of {_type(extra, defs)}"
    if node.get("format") == "regex":
        return "pattern"
    return _TYPE_HINTS.get(node.get("type", ""), node.get("type", "any"))


def _default(prop: dict) -> str:
    if "default" not in prop:
        return ""
    value = prop["default"]
    if isinstance(value, bool):
        return f" Defaults to `{str(value).lower()}`."
    if value is None:
        return " Defaults to `null`."
    return f" Defaults to `{value!r}`."


def _padded(header: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> list[str]:
    """Render rows as a width-aligned Markdown table.

    Columns are padded to equal width so the output survives dprint fmt
    unchanged (dprint aligns markdown tables).
    """
    widths = [
        max(len(row[column]) for row in (header, *rows))
        for column in range(len(header))
    ]
    padded = [
        "| "
        + " | ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        + " |"
        for row in (header, *rows)
    ]
    separator = "| " + " | ".join("-" * width for width in widths) + " |"
    return [padded[0], separator, *padded[1:]]


def _table(schema: dict, defs: dict) -> list[str]:
    """Render an object schema's properties as a Markdown table."""
    required = set(schema.get("required", []))
    rows = [
        (
            f"`{name}`",
            _type(prop, defs),
            "yes" if name in required else "no",
            f"{prop.get('description', '')}{_default(prop)}",
        )
        for name, prop in schema["properties"].items()
    ]
    return _padded(("Key", "Type", "Required", "Description"), rows)


def _enum(kind: str, names: list[str]) -> str:
    return f"Known {kind}: {', '.join(f'`{name}`' for name in names)}."


def _argument_default(argument) -> str:
    """A 'Defaults to' suffix for an argument, or an empty string."""
    info = argument.field_info
    if info.required or info.default is inspect.Parameter.empty:
        return ""
    value = (
        str(info.default).lower() if isinstance(info.default, bool) else info.default
    )
    return f" Defaults to `{value}`."


def _command(name: str, sub) -> list[str]:
    """Render one CLI command: heading, description, and an argument table."""
    lines = [f"### `ask {name}`", "", sub.help]
    rows = []
    for a in sub.assemble_argument_collection():
        kind = a.field_info.kind
        label = (
            f"{a.names[0].lstrip('-').upper()} {' '.join(a.names)}"
            if kind.name == "POSITIONAL_OR_KEYWORD"
            else f"{' '.join(a.names)}{'...' if kind.name == 'VAR_POSITIONAL' else ''}"
        )
        rows.append(
            (
                f"`{label}`",
                f"{(a.parameter.help or '')}{_argument_default(a)}",
            )
        )
    if rows:
        lines += ["", *_padded(("Argument", "Description"), rows)]
    return lines


def _cli_commands():
    """The app's commands as (name, sub-app) pairs, in registration order."""
    return [
        (name, sub)
        for name, sub in app._registered_commands.items()
        if not name.startswith("-")
    ]


def _agent_options() -> list[str]:
    return [
        f"- `{name}`: {', '.join(f'`{key}`' for key in sorted(resolved.option_keys()))}"
        for name in agent.known_names()
        if (resolved := agent.resolve(name))
    ]


def _merge_defs(*schemas: dict) -> dict:
    defs: dict[str, dict] = {}
    for schema in schemas:
        for name, definition in schema.get("$defs", {}).items():
            if name in defs and defs[name] != definition:
                raise ValueError(f"conflicting definitions for {name}")
            defs[name] = definition
    return defs


def _toml_bind_mounts(schema: dict) -> None:
    """Describe the string shorthand accepted before BindMount validation."""
    schema["properties"]["bind_mounts"]["items"] = {
        "anyOf": [
            {"type": "string"},
            {"$ref": "#/$defs/BindMount"},
        ]
    }


def _toml_services(defs: dict) -> None:
    """Describe the TOML services table rather than its normalized form."""
    state = {"type": "string", "enum": sorted(ALLOWED_SERVICE_STATES)}
    defs["Services"] = {
        "title": "Services",
        "description": "Systemd units to manage, with per-user units under `user`.",
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "additionalProperties": state,
                "description": "Per-user units managed with `systemctl --user`.",
            }
        },
        "additionalProperties": state,
    }


def _toml_shell_option(defs: dict) -> None:
    """Describe string and flattened-table shell options."""
    names = shell.known_names()
    tables = []
    for name in names:
        properties = {"name": {"type": "string", "const": name}}
        properties.update(
            {
                key: {"type": "boolean"}
                for key in sorted(shell.resolve(name).option_keys())
            }
        )
        tables.append(
            {
                "type": "object",
                "properties": properties,
                "required": ["name"],
                "additionalProperties": False,
            }
        )
    defs["ShellOption"] = {
        "title": "ShellOption",
        "description": "A shell name or a table with per-shell options.",
        "anyOf": [{"type": "string", "enum": names}, *tables],
    }


def _toml_agent_table(defs: dict) -> None:
    """Describe agent names and flattened settings in a TOML layer."""
    table = defs["AgentTable"]
    default = table["properties"]["default"]
    for choice in default["anyOf"]:
        if choice.get("type") == "string":
            choice.pop("enum", None)
            choice["description"] = (
                "A supported agent name or a custom agent name declared in a layer."
            )
    env = table["properties"]["env"]
    command = defs["AgentSettings"]["properties"]["command"]
    extensions = defs["AgentSettings"]["properties"]["extensions"]
    common = {"env": env, "extensions": extensions, "command": command}

    def settings_schema(base_name: str, *, custom: bool) -> dict:
        resolved = agent.resolve(base_name)
        option_keys = set(resolved.option_keys())
        if (
            custom
            and resolved.agent_instructions_path is not None
            and resolved.agent_instructions_key != "agents_md"
        ):
            option_keys.add("agents_md")
        properties = {
            **common,
            "type": {
                "type": "string",
                **({"const": base_name} if custom else {"enum": agent.known_names()}),
            },
            **{key: {"type": "boolean"} for key in sorted(option_keys)},
        }
        schema = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if custom:
            schema["required"] = ["type"]
        return schema

    properties = {"default": default, "env": env, "command": command}
    for name in agent.known_names():
        properties[name] = {
            "anyOf": [{"type": "boolean"}, settings_schema(name, custom=False)]
        }
    defs["AgentTable"] = {
        "title": "AgentTable",
        "description": "Agents to enable in the layer, plus shared defaults and environment.",
        "type": "object",
        "properties": properties,
        "additionalProperties": {
            "anyOf": [
                settings_schema(name, custom=True) for name in agent.known_names()
            ]
        },
    }


def schema() -> dict:
    """Generate a JSON Schema for manifest and flavour TOML input."""
    manifest_schema = TypeAdapter(Manifest).json_schema()
    flavor_schema = TypeAdapter(Flavor).json_schema()
    defs = _merge_defs(manifest_schema, flavor_schema)

    # Pydantic describes normalized Python values for BeforeValidator fields;
    # editor schemas need the shapes accepted from TOML instead.
    _toml_bind_mounts(manifest_schema)
    _toml_bind_mounts(defs["Layer"])
    _toml_services(defs)
    _toml_shell_option(defs)
    _toml_agent_table(defs)

    manifest_schema["properties"]["tool_managers"]["items"]["enum"] = (
        tool_manager.known_names()
    )
    manifest_schema["properties"]["tool_runners"]["items"]["enum"] = (
        tool_runner.known_names()
    )
    flavor_schema["properties"]["distribution"]["enum"] = known_distributions()
    defs["Layer"]["properties"]["ides"]["items"]["enum"] = ide.known_names()

    manifest_schema.pop("$defs")
    flavor_schema.pop("$defs")
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_URL,
        "title": "Ask configuration",
        "description": "Project ask.toml manifests and individual flavour files.",
        "oneOf": [
            {"$ref": "#/$defs/Manifest"},
            {"$ref": "#/$defs/Flavor"},
        ],
        "$defs": {
            "Manifest": manifest_schema,
            "Flavor": flavor_schema,
            **defs,
        },
    }


def _write_schema(path: Path) -> None:
    path.write_text(json.dumps(schema(), indent=2) + "\n")


def sections() -> dict[str, str]:
    """Render each generation marker's content, keyed by marker name."""
    flavor_schema = TypeAdapter(Config).json_schema()
    defs = flavor_schema["$defs"]
    manifest_schema = TypeAdapter(Manifest).json_schema()

    def config_def(name: str) -> dict:
        return defs[name]

    # shortcut: blank lines mirror what dprint fmt emits, so generated
    # sections survive `just format` unchanged
    return {
        "manifest": "\n".join(
            [
                *_table(manifest_schema, manifest_schema["$defs"]),
                "",
                _enum("tool managers", tool_manager.known_names()),
                "",
                _enum("tool runners", tool_runner.known_names()),
            ]
        ),
        "flavor": "\n".join(
            [
                *_table(config_def("Flavor"), defs),
                "",
                _enum("distributions", known_distributions()),
            ]
        ),
        "user": "\n".join(_table(config_def("User"), defs)),
        "layer": "\n".join(
            [
                *_table(config_def("Layer"), defs),
                "",
                f"{_enum('IDEs', ide.known_names())} In a flavour, `ides` are configured per layer; the manifest has no `ides` key.",
            ]
        ),
        "services": "\n".join(
            [
                "_Unit state tables (`[services]` for system units, `[services.user]` for per-user units):_",
                "",
                *_table(config_def("Services"), defs),
                "",
                _enum("unit states", sorted(ALLOWED_SERVICE_STATES)),
            ]
        ),
        "bind-mounts": "\n".join(
            [
                "_Bind mount tables (entries of `bind_mounts` in ask.toml or a flavour layer):_",
                "",
                *_table(config_def("BindMount"), defs),
            ]
        ),
        "volumes": "\n".join(
            [
                "_Volume tables (`[[volumes]]` in ask.toml or `[[layers.<layer>.volumes]]` in a flavour):_",
                "",
                *_table(config_def("Volume"), defs),
            ]
        ),
        "files": "\n".join(
            [
                "_Files to write in the container (`[[files]]` in ask.toml, `[[layers.<layer>.files]]` in a flavour):_",
                "",
                *_table(config_def("ManagedFile"), defs),
            ]
        ),
        "agents": "\n".join(
            [
                "_Per-agent settings (`[layers.<layer>.agents.<name>]`, or `true`/`false` shorthand):_",
                "",
                *_table(config_def("AgentSettings"), defs),
                "",
                "_Layer-level agent table (`[layers.<layer>.agents]`):_",
                "",
                *_table(config_def("AgentTable"), defs),
                "",
                "_Agent options:_",
                "",
                *_agent_options(),
                "",
                (
                    'Custom agents use `type = "<supported-agent>"` with a custom table key. '
                    "They also accept `agents_md` as an alias for the base agent's instructions option."
                ),
            ]
        ),
    }


def _cli_section() -> dict[str, str]:
    return {
        "commands": "\n\n".join(
            "\n".join(_command(name, sub)) for name, sub in _cli_commands()
        ),
    }


def update(doc: str, generated: dict[str, str]) -> str:
    """Replace the body inside each marker with generated content."""

    def replacement(match: re.Match) -> str:
        name = match.group("name")
        assert name in generated, f"doc has unknown marker ask:gen:{name}"
        return f"{_BEGIN.format(name=name)}\n\n{generated[name]}\n\n<!-- /ask:gen -->\n"

    updated, count = _MARK_RE.subn(replacement, doc)
    missing = generated.keys() - {
        match.group("name") for match in _MARK_RE.finditer(doc)
    }
    assert not missing, f"doc lacks markers: {', '.join(sorted(missing))}"
    assert count, "doc has no generation markers"
    return updated


if __name__ == "__main__":
    args = sys.argv[1:]
    paths = args or ["docs/config.md", "docs/commands.md"]
    if not args:
        _write_schema(Path("docs/config.schema.json"))
    for path in paths:
        generated = _cli_section() if path.endswith("commands.md") else sections()
        with open(path) as f:
            doc = f.read()
        with open(path, "w") as f:
            f.write(update(doc, generated))
