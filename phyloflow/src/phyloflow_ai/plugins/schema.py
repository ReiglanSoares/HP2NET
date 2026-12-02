import json
import re
from pathlib import Path


class ManifestSchemaError(ValueError):
    pass


def validate_json_schema(document, schema_path):
    """Validate the JSON-Schema features used by bundled plugin manifests."""
    path = Path(schema_path)
    schema = json.loads(path.read_text(encoding="utf-8"))
    _validate(document, schema, schema, "$")
    return True


def _resolve_pointer(root, pointer):
    value = root
    for part in pointer.removeprefix("#/").split("/"):
        value = value[part.replace("~1", "/").replace("~0", "~")]
    return value


def _validate(value, schema, root, location):
    if "$ref" in schema:
        reference = schema["$ref"]
        if not reference.startswith("#/"):
            raise ManifestSchemaError(f"{location}: only local schema references are supported")
        return _validate(value, _resolve_pointer(root, reference), root, location)
    expected = schema.get("type")
    if expected is not None:
        accepted = expected if isinstance(expected, list) else [expected]
        type_map = {
            "object": dict, "array": list, "string": str, "integer": int,
            "number": (int, float), "boolean": bool, "null": type(None),
        }
        if not any(isinstance(value, type_map[item]) and not (
            item in {"integer", "number"} and isinstance(value, bool)
        ) for item in accepted):
            raise ManifestSchemaError(f"{location} must have type {' or '.join(accepted)}")
    if "const" in schema and value != schema["const"]:
        raise ManifestSchemaError(f"{location} must equal {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise ManifestSchemaError(f"{location} must be one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise ManifestSchemaError(f"{location} is shorter than minLength")
        if schema.get("pattern") and not re.fullmatch(schema["pattern"], value):
            raise ManifestSchemaError(f"{location} does not match {schema['pattern']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ManifestSchemaError(f"{location} is below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ManifestSchemaError(f"{location} exceeds maximum {schema['maximum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ManifestSchemaError(f"{location} has too few items")
        if "items" in schema:
            for index, item in enumerate(value):
                _validate(item, schema["items"], root, f"{location}[{index}]")
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                raise ManifestSchemaError(f"{location}.{name} is required")
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for name, item in value.items():
            if name in properties:
                _validate(item, properties[name], root, f"{location}.{name}")
            elif additional is False:
                raise ManifestSchemaError(f"{location}.{name} is not allowed")
            elif isinstance(additional, dict):
                _validate(item, additional, root, f"{location}.{name}")
