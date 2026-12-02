import json
from pathlib import Path

from .schema import ManifestSchemaError, validate_json_schema


class BackendManifestError(ValueError):
    pass


def load_backend_manifest(path):
    manifest_path = Path(path)
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BackendManifestError(
            f"Cannot read backend manifest {manifest_path}: {error}"
        ) from error
    schema_path = Path(__file__).with_name("schemas") / "backend.schema.json"
    try:
        validate_json_schema(document, schema_path)
    except ManifestSchemaError as error:
        raise BackendManifestError(
            f"Invalid backend manifest {manifest_path}: {error}"
        ) from error
    _validate_semantics(document, manifest_path)
    return document


def _validate_semantics(document, source):
    errors = []
    trust_levels = set(document["trust_levels"])
    vocabulary = set(document["validator_vocabulary"])
    executor_names = {item["name"] for item in document["executors"]}
    provider_names = {item["name"] for item in document["providers"]}
    if len(executor_names) != len(document["executors"]):
        errors.append("executor names must be unique")
    if len(provider_names) != len(document["providers"]):
        errors.append("provider names must be unique")
    labels = [
        executor.get("label")
        for variant in document["variants"]
        for executor in variant.get("executors", [])
        if executor.get("label")
    ]
    if len(labels) != len(set(labels)):
        errors.append("executor labels must be unique across backend variants")
    for executor in document["executors"]:
        for compatible in executor.get("compatible_providers", []):
            if compatible != "none" and compatible not in provider_names:
                errors.append(
                    f"executor {executor['name']} references unknown provider {compatible}"
                )
    variant_ids = [item["id"] for item in document["variants"]]
    if len(variant_ids) != len(set(variant_ids)):
        errors.append("variant identifiers must be unique")
    for rule in _iter_rules(document):
        trust = rule.get("trust")
        if trust and trust not in trust_levels:
            errors.append(f"rule {rule.get('id')} uses unknown trust level {trust}")
        kind = rule.get("check", {}).get("kind")
        if kind and kind not in vocabulary:
            errors.append(f"rule {rule.get('id')} uses unknown validator kind {kind}")
    if errors:
        raise BackendManifestError(
            f"Invalid backend manifest {source}: " + "; ".join(errors)
        )


def _iter_rules(document):
    for app in document.get("apps", []):
        yield from app.get("rules", [])
    for future in document.get("dataflow", {}).get("future_types", []):
        yield from future.get("rules", [])
    yield from document.get("dataflow", {}).get("artifact_rules", [])
    yield from document.get("lifecycle", {}).get("rules", [])
    yield from document.get("generation", {}).get("rules", [])
    yield from document.get("validation", {}).get("cross_role_rules", [])
