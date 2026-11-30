"""Small standard-library validator for the four local workflow contracts."""
from datetime import datetime
import json
import math
from pathlib import Path
import re

ARTIFACTS = ("job_state", "selection_manifest", "preset", "delivery_manifest")
ANNOTATIONS = {"$schema", "title", "description", "examples", "$comment"}
KEYWORDS = {"type", "additionalProperties", "required", "properties", "items",
            "const", "enum", "pattern", "format", "minimum", "maximum",
            "minLength", "anyOf", "allOf", "if", "then", "else"}


def same_json(left, right):
    # JSON booleans are distinct from numeric zero and one.
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    return left == right


def check(schema, value, path="$"):
    """Validate only the JSON Schema keywords used by these four documents."""
    def require(ok, detail):
        if not ok:
            raise ValueError(f"{path}: {detail}")

    if isinstance(schema, bool):
        require(schema, "property is forbidden")
        return
    extra = schema.keys() - ANNOTATIONS - KEYWORDS
    if extra:
        raise NotImplementedError(f"Unhandled schema keyword(s): {sorted(extra)}")

    if "type" in schema:
        numeric = type(value) is int or (type(value) is float and math.isfinite(value))
        matches = {
            "number": numeric,
            "integer": numeric and (type(value) is int or value.is_integer()),
            "null": value is None, "boolean": type(value) is bool,
            "string": isinstance(value, str), "object": isinstance(value, dict),
            "array": isinstance(value, list),
        }
        require(matches[schema["type"]], f"expected {schema['type']}")
    if "const" in schema:
        require(same_json(value, schema["const"]), "unexpected constant")
    if "enum" in schema:
        require(any(same_json(value, option) for option in schema["enum"]), "unexpected enum")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        require(set(schema.get("required", ())) <= value.keys(), "missing required field")
        if schema.get("additionalProperties") is False:
            require(value.keys() <= props.keys(), "unknown field")
        for key in value.keys() & props.keys():
            check(props[key], value[key], f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            check(schema["items"], item, f"{path}[{i}]")
    if isinstance(value, str):
        require(len(value) >= schema.get("minLength", 0), "string too short")
        if "pattern" in schema:
            require(re.search(schema["pattern"], value) is not None, "pattern mismatch")
        if "format" in schema:
            if schema["format"] != "date-time":
                raise NotImplementedError(schema["format"])
            require(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", value),
                    "expected UTC timestamp")
            datetime.fromisoformat(value.replace("Z", "+00:00"))
    if type(value) in (int, float):
        require(schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf),
                "number out of range")
    for child in schema.get("allOf", ()):
        check(child, value, path)
    if "anyOf" in schema:
        for child in schema["anyOf"]:
            try:
                check(child, value, path)
            except ValueError:
                continue
            break
        else:
            require(False, "no matching alternative")
    if "if" in schema:
        try:
            check(schema["if"], value, path)
        except ValueError:
            branch = "else"
        else:
            branch = "then"
        if branch in schema:
            check(schema[branch], value, path)


def artifact_schema(name):
    if name not in ARTIFACTS:
        raise ValueError("Unknown contract")
    schema = Path(__file__).parent / "contracts" / (name + ".schema.json")
    return json.loads(schema.read_text(encoding="utf-8"))


def validate_artifact(name, payload):
    """Raise ValueError when the payload violates its local artifact schema."""
    check(artifact_schema(name), payload)
