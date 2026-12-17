from pydantic import ConfigDict

FORBID_UNKNOWN_KEYS = ConfigDict(extra="forbid")

SCHEMA_URL = (
    "https://raw.githubusercontent.com/raniz85/ask/main/docs/config.schema.json"
)
SCHEMA_HEADER = f"#:schema {SCHEMA_URL}"
