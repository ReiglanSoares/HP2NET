
import json
import tempfile
from pathlib import Path

from .operator_validation import validate_operator


def generate_operator(source, spec, output_dir, overwrite=False):
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Operator source must be a non-empty string.")

    errors = validate_operator(source, spec)

    if errors:
        raise ValueError("Invalid operator:\n" + "\n".join(errors))

    directory = Path(output_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)

    name = spec["name"]
    source_path = directory / f"{name}.py"
    manifest_path = directory / f"{name}.json"

    if not overwrite and (source_path.exists() or manifest_path.exists()):
        raise FileExistsError(f"Operator '{name}' already exists.")

    manifest = {
        "name": name,
        "kind": spec["kind"],
        "inputs": spec["inputs"],
        "outputs": spec["outputs"],
        "source_file": source_path.name
    }

    manifest_content = json.dumps(
        manifest,
        indent=4,
        ensure_ascii=False
    )

    with tempfile.TemporaryDirectory(dir=directory) as temporary_dir:
        temporary_dir = Path(temporary_dir)

        temporary_source = temporary_dir / source_path.name
        temporary_manifest = temporary_dir / manifest_path.name

        temporary_source.write_text(source, encoding="utf-8")
        temporary_manifest.write_text(
            manifest_content + "\n",
            encoding="utf-8"
        )

        temporary_source.replace(source_path)
        temporary_manifest.replace(manifest_path)

    return {
        "name": name,
        "source": str(source_path),
        "manifest": str(manifest_path)
    }

