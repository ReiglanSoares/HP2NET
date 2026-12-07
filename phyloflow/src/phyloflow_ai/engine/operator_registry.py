
import json
import os
import tempfile
from pathlib import Path

from phyloflow_ai.engine.operator_validation import validate_operator


class OperatorRegistryError(RuntimeError):
    pass


def _validate_metadata(metadata):
    if metadata is None:
        return {}

    if not isinstance(metadata, dict):
        raise OperatorRegistryError(
            "Operator metadata must be a dictionary."
        )

    allowed_fields = {
        "input_format",
        "output_format"
    }

    unknown_fields = set(metadata) - allowed_fields

    if unknown_fields:
        raise OperatorRegistryError(
            "Unsupported operator metadata fields: "
            + ", ".join(sorted(unknown_fields))
        )

    validated = {}

    for field in allowed_fields:
        value = metadata.get(field)

        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise OperatorRegistryError(
                    f"Operator metadata field '{field}' "
                    "must be a non-empty string."
                )

            validated[field] = value.strip()

    if bool(validated.get("input_format")) != bool(
        validated.get("output_format")
    ):
        raise OperatorRegistryError(
            "Input and output formats must be declared together."
        )

    return validated


def register_operator(
    source,
    spec,
    operators_directory="phyloflow_ai/operators/generated",
    metadata=None
):
    if not isinstance(source, str) or not source.strip():
        raise OperatorRegistryError(
            "Operator source must be a non-empty string."
        )

    if not isinstance(spec, dict):
        raise OperatorRegistryError(
            "Operator specification must be a dictionary."
        )

    errors = validate_operator(source, spec)

    if errors:
        raise OperatorRegistryError(
            "Operator validation failed: " + "; ".join(errors)
        )

    name = spec["name"]

    if not isinstance(name, str) or not name.isidentifier():
        raise OperatorRegistryError(
            "Operator name must be a valid Python identifier."
        )

    validated_metadata = _validate_metadata(metadata)

    directory = Path(operators_directory)
    source_path = directory / f"{name}.py"
    manifest_path = directory / f"{name}.json"

    directory.mkdir(parents=True, exist_ok=True)

    if os.path.lexists(source_path) or os.path.lexists(manifest_path):
        raise OperatorRegistryError(
            f"Operator '{name}' is already registered or has conflicting files."
        )

    manifest = {
        "name": name,
        "kind": spec["kind"],
        "inputs": spec["inputs"],
        "outputs": spec["outputs"],
        "source_file": source_path.name,
        **validated_metadata
    }

    temporary_paths = []
    registered_paths = []

    try:
        source_fd, source_temp = tempfile.mkstemp(
            prefix=f".{name}_",
            suffix=".py.tmp",
            dir=directory
        )

        temporary_paths.append(Path(source_temp))

        with os.fdopen(source_fd, "w", encoding="utf-8") as file:
            file.write(source)
            file.flush()
            os.fsync(file.fileno())

        manifest_fd, manifest_temp = tempfile.mkstemp(
            prefix=f".{name}_",
            suffix=".json.tmp",
            dir=directory
        )

        temporary_paths.append(Path(manifest_temp))

        with os.fdopen(manifest_fd, "w", encoding="utf-8") as file:
            json.dump(manifest, file, indent=4)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        os.link(source_temp, source_path)
        registered_paths.append(source_path)

        os.link(manifest_temp, manifest_path)
        registered_paths.append(manifest_path)

    except Exception as error:
        for path in registered_paths:
            path.unlink(missing_ok=True)

        raise OperatorRegistryError(
            f"Could not register operator '{name}': {error}"
        ) from error

    finally:
        for path in temporary_paths:
            path.unlink(missing_ok=True)

    return {
        "status": "registered",
        "name": name,
        "source_file": str(source_path),
        "manifest_file": str(manifest_path),
        "spec": spec,
        "metadata": validated_metadata
    }


def discover_registered_operators(
    operators_directory="phyloflow_ai/operators/generated"
):
    directory = Path(operators_directory)

    if not directory.is_dir():
        return {}

    discovered = {}

    for manifest_path in sorted(directory.glob("*.json")):
        try:
            manifest = json.loads(
                manifest_path.read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise OperatorRegistryError(
                f"Could not read operator manifest "
                f"'{manifest_path}': {error}"
            ) from error

        if not isinstance(manifest, dict):
            raise OperatorRegistryError(
                f"Operator manifest '{manifest_path}' "
                "must contain a JSON object."
            )

        name = manifest.get("name")

        if not isinstance(name, str) or not name.isidentifier():
            raise OperatorRegistryError(
                f"Operator manifest '{manifest_path}' "
                "has an invalid name."
            )

        if name != manifest_path.stem:
            raise OperatorRegistryError(
                f"Operator name '{name}' does not match "
                f"manifest filename '{manifest_path.name}'."
            )

        source_file = manifest.get("source_file")

        if (
            not isinstance(source_file, str)
            or not source_file.strip()
            or Path(source_file).name != source_file
        ):
            raise OperatorRegistryError(
                f"Operator '{name}' has an invalid source_file."
            )

        source_path = manifest_path.parent / source_file

        if not source_path.is_file():
            raise OperatorRegistryError(
                f"Operator source not found: {source_path}"
            )

        try:
            source = source_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise OperatorRegistryError(
                f"Could not read operator source "
                f"'{source_path}': {error}"
            ) from error

        spec = {
            "name": name,
            "kind": manifest.get("kind"),
            "inputs": manifest.get("inputs"),
            "outputs": manifest.get("outputs")
        }

        errors = validate_operator(source, spec)

        if errors:
            raise OperatorRegistryError(
                f"Registered operator '{name}' is invalid: "
                + "; ".join(errors)
            )

        metadata = _validate_metadata({
            field: manifest[field]
            for field in ("input_format", "output_format")
            if field in manifest
        })

        contract = {
            "kind": "operator",
            "name": name,
            "inputs": list(spec["inputs"]),
            "outputs": list(spec["outputs"])
        }

        contract.update(metadata)
        discovered[name] = contract

    return discovered
