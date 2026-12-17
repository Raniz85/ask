import json
import tomllib
from pathlib import Path

from ask import docgen
from ask.cli import INIT_TEMPLATE
from ask.setup import EXAMPLE_FLAVOR

SCHEMA_URL = (
    "https://raw.githubusercontent.com/raniz85/ask/main/docs/config.schema.json"
)
SCHEMA_HEADER = f"#:schema {SCHEMA_URL}\n"


def test_docs_are_up_to_date() -> None:
    root = Path(__file__).parent.parent
    for name, generated in (
        ("config.md", docgen.sections()),
        ("commands.md", docgen._cli_section()),
    ):
        doc = (root / "docs" / name).read_text()
        assert docgen.update(doc, generated) == doc, (
            f"docs/{name} is stale, run `just docs`"
        )


def test_schema_is_up_to_date() -> None:
    root = Path(__file__).parent.parent
    path = root / "docs" / "config.schema.json"
    assert path.exists(), "docs/config.schema.json is missing, run `just docs`"
    assert json.loads(path.read_text()) == docgen.schema()


def test_example_toml_files_have_schema_headers() -> None:
    root = Path(__file__).parent.parent
    for relative in (
        "ask.toml",
        "examples/ask.toml",
        "examples/flavors/arch.toml",
        "examples/flavors/debian.toml",
    ):
        content = (root / relative).read_text()
        assert content.startswith(SCHEMA_HEADER), f"{relative} lacks the schema header"
        tomllib.loads(content)


def test_generated_toml_templates_have_schema_headers() -> None:
    for content in (INIT_TEMPLATE, EXAMPLE_FLAVOR):
        assert content.startswith(SCHEMA_HEADER)
        tomllib.loads(content)
