
import ast
from pathlib import Path

VALID_KINDS = {"python", "parsl_bash", "parsl_python"}

def _decorator_name(node):
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None

def _validate_spec(spec):
    errors = []
    if not isinstance(spec, dict):
        return ["Operator specification must be a dictionary."]
    for field in ("name", "kind", "inputs", "outputs"):
        if field not in spec:
            errors.append(f"Missing specification field: {field}.")
    if errors:
        return errors
    if not isinstance(spec["name"], str) or not spec["name"].isidentifier():
        errors.append("Operator name must be a valid Python identifier.")
    if not isinstance(spec["kind"], str) or spec["kind"] not in VALID_KINDS:
        errors.append(f"Invalid operator kind: {spec['kind']}.")
    valid_values = {}
    for field in ("inputs", "outputs"):
        values = spec[field]
        if not isinstance(values, list):
            errors.append(f"Field '{field}' must be a list.")
            continue
        if any(not isinstance(value, str) or not value.strip() for value in values):
            errors.append(f"Field '{field}' must contain non-empty strings.")
            continue
        if len(values) != len(set(values)):
            errors.append(f"Field '{field}' contains duplicate values.")
        valid_values[field] = set(values)
    if "inputs" in valid_values and "outputs" in valid_values:
        overlap = valid_values["inputs"] & valid_values["outputs"]
        if overlap:
            errors.append(
                "Input and output names must be distinct: "
                + ", ".join(sorted(overlap))
                + "."
            )
    return errors

def _function_arguments(function):
    arguments = (
        function.args.posonlyargs
        + function.args.args
        + function.args.kwonlyargs
    )
    return {argument.arg for argument in arguments}

def _references_name(function, name):
    return any(
        isinstance(node, ast.Name)
        and node.id == name
        and isinstance(node.ctx, ast.Load)
        for node in ast.walk(function)
    )

def _validate_parsl_contract(function, spec, decorators):
    errors = []
    expected = {
        "parsl_bash": "bash_app",
        "parsl_python": "python_app"
    }[spec["kind"]]
    parsl_decorators = {"bash_app", "python_app"}
    if expected not in decorators:
        errors.append(
            f"Operator kind '{spec['kind']}' requires "
            f"the '@{expected}' decorator."
        )
    unexpected = decorators & parsl_decorators - {expected}
    if unexpected:
        errors.append(
            "Unexpected Parsl decorator: "
            + ", ".join(sorted(unexpected))
            + "."
        )
    arguments = _function_arguments(function)
    for field in ("inputs", "outputs"):
        if field not in arguments:
            errors.append(
                f"Parsl operator must declare the '{field}' parameter."
            )
        elif spec[field] and not _references_name(function, field):
            errors.append(
                f"Parsl operator declares {field} but does not use it."
            )
    return errors

def validate_operator(source, spec):
    errors = _validate_spec(spec)
    if errors:
        return errors
    if not isinstance(source, str) or not source.strip():
        return ["Operator source must be a non-empty string."]
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"Invalid Python syntax: {error}"]
    functions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == spec["name"]
    ]
    if len(functions) != 1:
        return [
            f"Expected exactly one top-level function named "
            f"'{spec['name']}', found {len(functions)}."
        ]
    function = functions[0]
    arguments = _function_arguments(function)
    decorators = {
        _decorator_name(decorator)
        for decorator in function.decorator_list
    }
    if spec["kind"] == "python":
        parsl_decorators = {"bash_app", "python_app"}
        if decorators & parsl_decorators:
            errors.append(
                "A Python operator must not use a Parsl app decorator."
            )
        missing_inputs = set(spec["inputs"]) - arguments
        missing_outputs = set(spec["outputs"]) - arguments
        if missing_inputs:
            errors.append(
                "Declared inputs are missing from the function signature: "
                + ", ".join(sorted(missing_inputs))
                + "."
            )
        if missing_outputs:
            errors.append(
                "Declared outputs are missing from the function signature: "
                + ", ".join(sorted(missing_outputs))
                + "."
            )
    else:
        errors.extend(
            _validate_parsl_contract(function, spec, decorators)
        )
    if not function.body:
        errors.append("Operator function has an empty body.")
    return errors

def validate_operator_file(path, spec):
    path = Path(path)
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as error:
        return [f"Could not read operator file: {error}"]
    return validate_operator(source, spec)