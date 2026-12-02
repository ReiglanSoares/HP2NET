import json
import re
from string import Formatter
from pathlib import Path

from .schema import ManifestSchemaError, validate_json_schema
from .types import DataTypeRegistry


class PluginManifestError(ValueError):
    pass


_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_RUNTIMES = {"python", "external_cli", "julia", "java"}
_CARDINALITIES = {"one", "many"}


def load_plugin_manifest(path, data_types=None):
    manifest_path = Path(path)
    try:
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PluginManifestError(f"Cannot read plugin manifest {manifest_path}: {error}") from error
    schema_path = Path(__file__).with_name("schemas") / "plugin.schema.json"
    try:
        validate_json_schema(document, schema_path)
    except ManifestSchemaError as error:
        raise PluginManifestError(f"Invalid plugin manifest {manifest_path}: {error}") from error
    validate_plugin_manifest(document, data_types=data_types, source=manifest_path)
    return document


def validate_plugin_manifest(document, data_types=None, source="<memory>"):
    """Validate schema-critical structure plus scientific port semantics."""
    registry = data_types or DataTypeRegistry()
    errors = []
    if document.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    for section in ("plugin", "runtime", "execution", "ports", "parameters", "configuration", "resources", "smoke_test", "validation", "provenance"):
        if section not in document:
            errors.append(f"missing required section: {section}")
    if errors:
        raise PluginManifestError(f"Invalid plugin manifest {source}: " + "; ".join(errors))

    identity = document["plugin"]
    plugin_id = identity.get("id", "")
    if not _ID.fullmatch(plugin_id):
        errors.append("plugin.id must be lowercase snake_case")
    for name in ("name", "version", "description"):
        if not str(identity.get(name, "")).strip():
            errors.append(f"plugin.{name} must be nonempty")

    runtime = document["runtime"]
    if runtime.get("kind") not in _RUNTIMES:
        errors.append(f"unsupported runtime.kind: {runtime.get('kind')}")
    if not str(runtime.get("entrypoint", "")).strip():
        errors.append("runtime.entrypoint must be nonempty")
    if runtime.get("kind") != "python" and not runtime.get("command"):
        errors.append("non-Python plugins require runtime.command")
    source_template = runtime.get("source_template")
    if source_template:
        relative_template = Path(source_template)
        if relative_template.is_absolute() or ".." in relative_template.parts:
            errors.append("runtime.source_template must stay inside the plugin package")
        else:
            source_path = Path(source)
            if source_path.is_file():
                plugins_root = source_path.resolve().parent.parent
                resolved_template = (plugins_root / relative_template).resolve()
                if plugins_root not in resolved_template.parents or not resolved_template.is_file():
                    errors.append(f"runtime.source_template not found: {source_template}")
    execution = document["execution"]
    if execution.get("pattern") == "parameter_sweep":
        sweep = execution.get("sweep_parameter")
        if not sweep:
            errors.append("parameter_sweep plugins require execution.sweep_parameter")

    names = set()
    for direction in ("inputs", "outputs"):
        ports = document["ports"].get(direction, [])
        if direction == "outputs" and not ports:
            errors.append("ports.outputs must not be empty")
        for port in ports:
            name = port.get("name", "")
            if not _ID.fullmatch(name):
                errors.append(f"invalid {direction} port name: {name!r}")
            if name in names:
                errors.append(f"duplicate port name: {name}")
            names.add(name)
            data_type = port.get("data_type")
            try:
                registry.require(data_type)
            except ValueError as error:
                errors.append(str(error))
                continue
            if port.get("cardinality") not in _CARDINALITIES:
                errors.append(f"invalid cardinality for port {name}")
            formats = port.get("formats", [])
            if not formats:
                errors.append(f"port {name} must declare formats")
            for file_format in formats:
                if not registry.validate_format(data_type, file_format):
                    errors.append(
                        f"port {name} declares format {file_format!r} outside data type {data_type}"
                    )

    parameter_names = set()
    for parameter in document["parameters"]:
        name = parameter.get("name", "")
        if name in parameter_names:
            errors.append(f"duplicate parameter: {name}")
        parameter_names.add(name)
        if parameter.get("required") and parameter.get("default") is None:
            errors.append(f"required parameter {name} needs a reviewed default or explicit binding")
    sweep_parameter = document["execution"].get("sweep_parameter")
    if sweep_parameter and sweep_parameter not in parameter_names:
        errors.append(f"execution sweeps unknown parameter: {sweep_parameter}")
    cpu_parameter = document["resources"].get("cpu_parameter")
    if cpu_parameter:
        if cpu_parameter not in parameter_names:
            errors.append(f"resources.cpu_parameter references unknown parameter: {cpu_parameter}")
        else:
            descriptor = next(
                item for item in document["parameters"] if item["name"] == cpu_parameter
            )
            if descriptor.get("type") != "integer":
                errors.append("resources.cpu_parameter must reference an integer parameter")
    port_names = {
        port["name"]
        for direction in ("inputs", "outputs")
        for port in document["ports"][direction]
    }
    allowed_placeholders = parameter_names | port_names | {
        "output_dir", "run_name", "locus", "project_root"
    }
    command = runtime.get("command") or {}
    commands = [command] + [item.get("command", {}) for item in runtime.get("command_variants", [])]
    templated_values = []
    for command_item in commands:
        templated_values.extend([
            command_item.get("executable", ""),
            command_item.get("working_directory") or "",
        ])
        templated_values.extend(command_item.get("arguments", []))
    templated_values.extend(
        port.get("path_template", "") for port in document["ports"]["outputs"]
    )
    for template in templated_values:
        for _, field_name, _, _ in Formatter().parse(template):
            if field_name and field_name not in allowed_placeholders:
                errors.append(f"unknown command/path placeholder: {field_name}")
    input_names = {item["name"] for item in document["ports"]["inputs"]}
    output_names = {item["name"] for item in document["ports"]["outputs"]}
    for variant in runtime.get("command_variants", []):
        condition_parameter = variant.get("when", {}).get("parameter")
        if condition_parameter not in parameter_names:
            errors.append(f"command variant {variant.get('id')} tests unknown parameter: {condition_parameter}")
        unknown_ports = set(variant.get("requires_ports", [])) - input_names
        if unknown_ports:
            errors.append(
                f"command variant {variant.get('id')} requires unknown ports: "
                + ", ".join(sorted(unknown_ports))
            )
        for operation in variant.get("postprocess", []):
            if operation.get("source") not in output_names or operation.get("target") not in output_names:
                errors.append(f"command variant {variant.get('id')} postprocess references unknown output")
    overrides = set(document["smoke_test"].get("parameter_overrides", {}))
    unknown_overrides = overrides - parameter_names
    if unknown_overrides:
        errors.append("smoke_test overrides unknown parameters: " + ", ".join(sorted(unknown_overrides)))
    bindings = document["configuration"].get("bindings", {})
    unknown_bindings = set(bindings) - parameter_names
    if unknown_bindings:
        errors.append("configuration binds unknown parameters: " + ", ".join(sorted(unknown_bindings)))

    source_ids = set()
    for source_item in document["provenance"].get("sources", []):
        source_id = source_item.get("id")
        if not source_id or source_id in source_ids:
            errors.append(f"invalid or duplicate provenance source id: {source_id!r}")
        source_ids.add(source_id)
        if not str(source_item.get("url", "")).startswith(("https://", "http://")):
            errors.append(f"source {source_id!r} must use an HTTP(S) URL")

    if errors:
        raise PluginManifestError(f"Invalid plugin manifest {source}: " + "; ".join(errors))
    return True
