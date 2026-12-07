
import ast
import json
from pathlib import Path


class ContractValidationError(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("\n".join(errors))


def _argument_names(arguments):
    return {
        argument["name"]: argument
        for argument in arguments
    }


def _validate_hp2net_step(step, runtime):
    errors = []
    warnings = []

    try:
        application = runtime.get_app(step["name"])
    except Exception as error:
        return [str(error)], warnings

    arguments = _argument_names(application["arguments"])
    parameters = step.get("parameters", {})
    inputs = step.get("inputs", {})
    outputs = step.get("outputs", {})

    supplied = set(parameters) | set(inputs)

    for name in parameters:
        if name not in arguments:
            errors.append(
                f"Step '{step['id']}': unknown parameter "
                f"'{name}' for HP2Net application '{step['name']}'."
            )

    for name in inputs:
        if name not in arguments:
            errors.append(
                f"Step '{step['id']}': input '{name}' is not "
                f"a parameter of HP2Net application '{step['name']}'."
            )

    conflicts = set(parameters) & set(inputs)

    for name in sorted(conflicts):
        errors.append(
            f"Step '{step['id']}': '{name}' cannot be declared "
            "in both parameters and inputs."
        )

    for name, argument in arguments.items():
        if argument["required"] and name not in supplied:
            errors.append(
                f"Step '{step['id']}': missing required parameter "
                f"'{name}' for HP2Net application '{step['name']}'."
            )

    if outputs and "outputs" not in arguments:
        warnings.append(
            f"Step '{step['id']}': application '{step['name']}' "
            "does not declare a Parsl outputs parameter. "
            "Its output artifacts require an external production mechanism."
        )

    return errors, warnings


def _load_operator_manifest(name, operators_directory):
    manifest_path = Path(operators_directory) / f"{name}.json"

    if not manifest_path.is_file():
        raise ContractValidationError([
            f"Operator manifest not found: {manifest_path}"
        ])

    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ContractValidationError([
            f"Could not read operator manifest '{manifest_path}': {error}"
        ]) from error

    if not isinstance(manifest, dict):
        raise ContractValidationError([
            f"Operator manifest '{manifest_path}' must contain an object."
        ])

    return manifest, manifest_path


def _inspect_operator_source(manifest, manifest_path):
    source_file = manifest.get("source_file")

    if not isinstance(source_file, str) or not source_file.strip():
        raise ContractValidationError([
            f"Operator manifest '{manifest_path}' has no valid source_file."
        ])

    source_path = manifest_path.parent / source_file

    if not source_path.is_file():
        raise ContractValidationError([
            f"Operator source not found: {source_path}"
        ])

    try:
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_path))
    except (OSError, UnicodeError, SyntaxError) as error:
        raise ContractValidationError([
            f"Could not inspect operator source '{source_path}': {error}"
        ]) from error

    functions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == manifest.get("name")
    ]

    if len(functions) != 1:
        raise ContractValidationError([
            f"Expected exactly one top-level function named "
            f"'{manifest.get('name')}' in '{source_path}'."
        ])

    function = functions[0]
    positional = function.args.posonlyargs + function.args.args
    arguments = {
        argument.arg: {
            "required": index >= len(positional) - len(function.args.defaults)
        }
        for index, argument in enumerate(positional)
    }

    for argument, default in zip(
        function.args.kwonlyargs,
        function.args.kw_defaults
    ):
        arguments[argument.arg] = {
            "required": default is None
        }

    return arguments


def _validate_operator_step(step, operators_directory):
    errors = []
    warnings = []

    try:
        manifest, manifest_path = _load_operator_manifest(
            step["name"],
            operators_directory
        )
        arguments = _inspect_operator_source(manifest, manifest_path)
    except ContractValidationError as error:
        return error.errors, warnings

    if manifest.get("name") != step["name"]:
        errors.append(
            f"Step '{step['id']}': operator name does not match its manifest."
        )

    declared_inputs = manifest.get("inputs")
    declared_outputs = manifest.get("outputs")

    if not isinstance(declared_inputs, list):
        errors.append(
            f"Operator '{step['name']}' has an invalid inputs specification."
        )
        declared_inputs = []

    if not isinstance(declared_outputs, list):
        errors.append(
            f"Operator '{step['name']}' has an invalid outputs specification."
        )
        declared_outputs = []

    inputs = step.get("inputs", {})
    outputs = step.get("outputs", {})
    parameters = step.get("parameters", {})

    for name in inputs:
        if name not in declared_inputs:
            errors.append(
                f"Step '{step['id']}': input '{name}' is not declared "
                f"by operator '{step['name']}'."
            )

    for name in outputs:
        if name not in declared_outputs:
            errors.append(
                f"Step '{step['id']}': output '{name}' is not declared "
                f"by operator '{step['name']}'."
            )

    for name in declared_inputs:
        if name not in inputs:
            errors.append(
                f"Step '{step['id']}': missing operator input '{name}'."
            )

    for name in declared_outputs:
        if name not in outputs:
            errors.append(
                f"Step '{step['id']}': missing operator output '{name}'."
            )

    supplied = set(parameters) | {"inputs", "outputs"}

    for name in parameters:
        if name not in arguments:
            errors.append(
                f"Step '{step['id']}': unknown parameter "
                f"'{name}' for operator '{step['name']}'."
            )

    for name, argument in arguments.items():
        if argument["required"] and name not in supplied:
            errors.append(
                f"Step '{step['id']}': missing required operator "
                f"parameter '{name}'."
            )

    return errors, warnings


def validate_step_contract(
    step,
    runtime,
    operators_directory="phyloflow_ai/operators/generated"
):
    if not isinstance(step, dict):
        return {
            "errors": ["Step must be a dictionary."],
            "warnings": []
        }

    if step.get("kind") == "hp2net_app":
        errors, warnings = _validate_hp2net_step(step, runtime)

    elif step.get("kind") == "operator":
        errors, warnings = _validate_operator_step(
            step,
            operators_directory
        )

    else:
        errors = [
            f"Step '{step.get('id', '<unknown>')}' has an unsupported kind."
        ]
        warnings = []

    return {
        "errors": errors,
        "warnings": warnings
    }


def validate_workflow_contracts(
    workflow,
    runtime,
    operators_directory="phyloflow_ai/operators/generated"
):
    errors = []
    warnings = []

    if not isinstance(workflow, dict):
        return {
            "errors": ["Workflow must be a dictionary."],
            "warnings": []
        }

    steps = workflow.get("steps")

    if not isinstance(steps, list):
        return {
            "errors": ["Workflow steps must be a list."],
            "warnings": []
        }

    for step in steps:
        result = validate_step_contract(
            step,
            runtime,
            operators_directory
        )

        errors.extend(result["errors"])
        warnings.extend(result["warnings"])

    return {
        "errors": errors,
        "warnings": warnings
    }


def assert_workflow_contracts(
    workflow,
    runtime,
    operators_directory="phyloflow_ai/operators/generated"
):
    result = validate_workflow_contracts(
        workflow,
        runtime,
        operators_directory
    )

    if result["errors"]:
        raise ContractValidationError(result["errors"])

    return result

