
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


class FunctionalValidationError(RuntimeError):
    pass


def _validate_test_case(spec, test_case):
    if not isinstance(test_case, dict):
        raise FunctionalValidationError(
            "Test case must be a dictionary."
        )

    inputs = test_case.get("inputs")
    outputs = test_case.get("outputs")
    checks = test_case.get("checks")

    if not isinstance(inputs, dict):
        raise FunctionalValidationError(
            "Test case inputs must be a dictionary."
        )

    if not isinstance(outputs, dict):
        raise FunctionalValidationError(
            "Test case outputs must be a dictionary."
        )

    if not isinstance(checks, list) or not checks:
        raise FunctionalValidationError(
            "At least one functional check is required."
        )

    if set(inputs) != set(spec["inputs"]):
        raise FunctionalValidationError(
            "Test inputs must match the operator input contract."
        )

    if set(outputs) != set(spec["outputs"]):
        raise FunctionalValidationError(
            "Test outputs must match the operator output contract."
        )

    for name, path in inputs.items():
        if not isinstance(path, str) or not Path(path).is_file():
            raise FunctionalValidationError(
                f"Input fixture '{name}' does not exist."
            )

    for name, path in outputs.items():
        if not isinstance(path, str) or not path.strip():
            raise FunctionalValidationError(
                f"Output path '{name}' must be a non-empty string."
            )

        output_path = Path(path)

        if output_path.is_absolute() or ".." in output_path.parts:
            raise FunctionalValidationError(
                f"Unsafe output path for '{name}'."
            )

    for check in checks:
        if not isinstance(check, dict):
            raise FunctionalValidationError(
                "Each functional check must be a dictionary."
            )

        if check.get("target") not in outputs:
            raise FunctionalValidationError(
                "Each check must reference a declared output."
            )

        if check.get("type") not in {
            "exists",
            "non_empty",
            "different_from_input",
            "contains_text",
            "min_lines"
        }:
            raise FunctionalValidationError(
                f"Unsupported functional check: {check.get('type')}."
            )

        if (
            check["type"] == "different_from_input"
            and check.get("input") not in inputs
        ):
            raise FunctionalValidationError(
                "different_from_input must reference a declared input."
            )

        if (
            check["type"] == "contains_text"
            and not isinstance(check.get("value"), str)
        ):
            raise FunctionalValidationError(
                "contains_text requires a string value."
            )

        if (
            check["type"] == "min_lines"
            and (
                not isinstance(check.get("value"), int)
                or check["value"] < 1
            )
        ):
            raise FunctionalValidationError(
                "min_lines requires a positive integer."
            )


def _sha256(path):
    digest = hashlib.sha256()

    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(65536), b""):
            digest.update(chunk)

    return digest.hexdigest()


def _run_check(check, output_paths, input_paths):
    check_type = check["type"]
    target = output_paths[check["target"]]

    if check_type == "exists":
        return target.is_file()

    if check_type == "non_empty":
        return target.is_file() and target.stat().st_size > 0

    if not target.is_file():
        return False

    if check_type == "different_from_input":
        source = input_paths[check["input"]]

        return _sha256(target) != _sha256(source)

    if check_type == "contains_text":
        content = target.read_text(encoding="utf-8")

        return check["value"] in content

    if check_type == "min_lines":
        with open(target, encoding="utf-8") as file:
            line_count = sum(1 for _ in file)

        return line_count >= check["value"]

    return False


def validate_operator_functionally(
    source,
    spec,
    test_case,
    timeout=30
):
    try:
        _validate_test_case(spec, test_case)
    except (KeyError, TypeError, ValueError) as error:
        return {
            "status": "failed",
            "errors": [str(error)],
            "checks": []
        }

    results = []

    with tempfile.TemporaryDirectory(
        prefix="phyloflow_functional_"
    ) as temporary_directory:

        root = Path(temporary_directory)
        input_directory = root / "inputs"
        output_directory = root / "outputs"

        input_directory.mkdir()
        output_directory.mkdir()

        input_paths = {}
        output_paths = {}
        arguments = {}

        for name, fixture in test_case["inputs"].items():
            fixture_path = Path(fixture)
            destination = (
                input_directory
                / f"{name}{''.join(fixture_path.suffixes)}"
            )

            shutil.copy2(fixture_path, destination)

            input_paths[name] = destination
            arguments[name] = str(destination)

        for name, relative_path in test_case["outputs"].items():
            destination = output_directory / relative_path
            destination.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            output_paths[name] = destination
            arguments[name] = str(destination)

        operator_path = root / "generated_operator.py"
        operator_path.write_text(source, encoding="utf-8")

        runner = """
import importlib.util
import json
import sys

module_path = sys.argv[1]
function_name = sys.argv[2]

module_spec = importlib.util.spec_from_file_location(
    "generated_operator",
    module_path
)

module = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(module)

function = getattr(module, function_name)
arguments = json.load(sys.stdin)

function(**arguments)
"""

        try:
            execution = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    runner,
                    str(operator_path),
                    spec["name"]
                ],
                input=json.dumps(arguments),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=root
            )

        except subprocess.TimeoutExpired:
            return {
                "status": "failed",
                "errors": [
                    f"Operator execution exceeded {timeout} seconds."
                ],
                "checks": []
            }

        except OSError as error:
            return {
                "status": "failed",
                "errors": [str(error)],
                "checks": []
            }

        if execution.returncode != 0:
            return {
                "status": "failed",
                "errors": [
                    "Operator execution failed.",
                    execution.stderr.strip()
                ],
                "checks": [],
                "stdout": execution.stdout,
                "stderr": execution.stderr
            }

        for check in test_case["checks"]:
            try:
                passed = _run_check(
                    check,
                    output_paths,
                    input_paths
                )
                error = None

            except Exception as exception:
                passed = False
                error = str(exception)

            results.append({
                "type": check["type"],
                "target": check["target"],
                "passed": passed,
                "error": error
            })

    errors = [
        (
            f"Functional check failed: {result['type']} "
            f"on '{result['target']}'."
        )
        for result in results
        if not result["passed"]
    ]

    return {
        "status": "passed" if not errors else "failed",
        "errors": errors,
        "checks": results,
        "stdout": execution.stdout,
        "stderr": execution.stderr
    }

