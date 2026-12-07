
import json
import urllib.request
import urllib.error

from phyloflow_ai.engine.operator_validation import validate_operator
from phyloflow_ai.engine.functional_validation import (
    validate_operator_functionally
)


class OperatorGenerationError(RuntimeError):
    pass


def _extract_errors(result):
    if isinstance(result, dict):
        return result.get("errors", [])

    if isinstance(result, list):
        return result

    if result is False:
        return ["Operator validation failed."]

    return []

def _normalize_validation(result):
    errors = _extract_errors(result)

    return {
        "status": "failed" if errors else "passed",
        "errors": errors,
        "checks": (
            result.get("checks", [])
            if isinstance(result, dict)
            else []
        )
    }

def _parse_generated_response(content):
    if not isinstance(content, str):
        raise OperatorGenerationError(
            "The model response must be a string."
        )

    try:
        generated = json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}")

        if start < 0 or end <= start:
            raise OperatorGenerationError(
                "The model did not return a JSON object."
            )

        try:
            generated = json.loads(content[start:end + 1])
        except json.JSONDecodeError as error:
            raise OperatorGenerationError(
                f"Could not parse the model response: {error}"
            ) from error

    if not isinstance(generated, dict):
        raise OperatorGenerationError(
            "The model response must be a JSON object."
        )

    return generated


def _validate_implementation_source(source):
    import ast
    import io
    import tokenize

    errors = []

    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return [f"Invalid Python syntax: {error}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Pass):
            errors.append(
                "Implementation contains a pass statement."
            )

        if isinstance(node, ast.Raise):
            if isinstance(node.exc, ast.Call):
                if (
                    isinstance(node.exc.func, ast.Name)
                    and node.exc.func.id == "NotImplementedError"
                ):
                    errors.append(
                        "Implementation raises NotImplementedError."
                    )

    try:
        comments = [
            token.string.casefold()
            for token in tokenize.generate_tokens(
                io.StringIO(source).readline
            )
            if token.type == tokenize.COMMENT
        ]

        placeholder_terms = (
            "placeholder",
            "implement here",
            "todo",
            "to be implemented",
            "not implemented"
        )

        for comment in comments:
            if any(term in comment for term in placeholder_terms):
                errors.append(
                    "Implementation contains a placeholder comment."
                )

    except (tokenize.TokenError, IndentationError):
        errors.append(
            "Could not inspect source comments."
        )

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        if not isinstance(node.func, ast.Attribute):
            continue

        if node.func.attr != "write" or not node.args:
            continue

        argument = node.args[0]

        if (
            isinstance(argument, ast.Call)
            and isinstance(argument.func, ast.Attribute)
            and argument.func.attr == "read"
        ):
            errors.append(
                "Implementation directly copies input data to output "
                "without performing a transformation."
            )

    return list(dict.fromkeys(errors))


def create_operator_generator(
    model,
    base_url="http://localhost:11434",
    timeout=240
):
    if not isinstance(model, str) or not model.strip():
        raise ValueError("An Ollama model name is required.")

    endpoint = base_url.rstrip("/") + "/api/chat"

    def generate(
        gap,
        proposal,
        max_attempts=3,
        test_case=None,
        functional_timeout=30
    ):
        if not isinstance(max_attempts, int) or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer.")

        feedback = []
        history = []
        last_response = None

        for attempt in range(1, max_attempts + 1):
            prompt = {
                "task": (
                    "Generate one reusable Python operator that resolves "
                    "the specified artifact format incompatibility."
                ),
                "incompatibility": gap,
                "transformation_proposal": proposal,
                "previous_errors": feedback,
                "requirements": [
                    "Return exactly one JSON object.",
                    "Do not use Markdown or code fences.",
                    "The JSON object must contain name, kind, inputs, outputs and source.",
                    "The name must be a valid Python function identifier.",
                    "The kind must be python.",
                    "Inputs and outputs must be lists of strings.",
                    "Source must contain one complete Python function.",
                    "The function arguments must include every declared input.",
                    "The function must implement the proposed transformation.",
                    "Do not generate workflow code.",
                    "Do not modify existing applications.",
                    "Do not use eval or exec.",
                    "Do not use shell commands.",
                    "Do not return explanations outside the JSON object.",
                    "Do not generate placeholder implementations.",
                    "Do not copy input data directly to output.",
                    "Address all previous validation errors."
                ],
                "expected_output": {
                    "name": "convert_format",
                    "kind": "python",
                    "inputs": ["input_file"],
                    "outputs": ["output_file"],
                    "source": (
                        "def convert_format(input_file, output_file): ..."
                    )
                }
            }

            payload = {
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Return only a valid JSON object. "
                            "Never omit required fields. "
                            "Generate executable Python functions. "
                            "The implementation must perform the actual "
                            "requested transformation."
                        )
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            prompt,
                            ensure_ascii=False
                        )
                    }
                ],
                "stream": False,
                "format": "json",
                "options": {
                    "temperature": 0
                }
            }

            request = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST"
            )

            try:
                with urllib.request.urlopen(
                    request,
                    timeout=timeout
                ) as response:
                    result = json.loads(
                        response.read().decode("utf-8")
                    )

                last_response = result.get(
                    "message", {}
                ).get("content", "")

                generated = _parse_generated_response(
                    last_response
                )

            except (
                urllib.error.URLError,
                TimeoutError,
                KeyError,
                TypeError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                OperatorGenerationError
            ) as error:
                feedback = [str(error)]

                history.append({
                    "attempt": attempt,
                    "errors": feedback,
                    "response": last_response
                })
                continue

            required_fields = {
                "name",
                "kind",
                "inputs",
                "outputs",
                "source"
            }

            missing = required_fields - set(generated)

            if missing:
                feedback = [
                    "Missing required fields: "
                    + ", ".join(sorted(missing)),
                    "Return all five fields in the expected JSON structure."
                ]

                history.append({
                    "attempt": attempt,
                    "errors": feedback,
                    "response": generated
                })
                continue

            spec = {
                "name": generated["name"],
                "kind": generated["kind"],
                "inputs": generated["inputs"],
                "outputs": generated["outputs"]
            }

            source = generated["source"]

            if not isinstance(source, str):
                feedback = [
                    "The source field must be a string."
                ]

                history.append({
                    "attempt": attempt,
                    "errors": feedback,
                    "response": generated
                })
                continue

            try:
                validation = validate_operator(source, spec)

                errors = _extract_errors(validation)
                errors.extend(
                    _validate_implementation_source(source)
                )

                errors = list(dict.fromkeys(errors))

                validation = _normalize_validation({
                    "errors": errors
                })

            except Exception as error:
                errors = [str(error)]

                validation = {
                    "status": "failed",
                    "errors": errors,
                    "checks": []
                }

            if errors:
                feedback = errors

                history.append({
                    "attempt": attempt,
                    "stage": "structural_validation",
                    "errors": errors,
                    "response": generated
                })
                continue

            if test_case is None:
                return {
                    "status": "structurally_validated",
                    "attempts": attempt,
                    "spec": spec,
                    "source": source,
                    "validation": validation,
                    "functional_validation": None,
                    "history": history
                }

            functional_validation = (
                validate_operator_functionally(
                    source=source,
                    spec=spec,
                    test_case=test_case,
                    timeout=functional_timeout
                )
            )

            functional_errors = _extract_errors(
                functional_validation
            )

            if functional_validation.get("status") != "passed":
                feedback = functional_errors or [
                    "Functional validation failed."
                ]

                history.append({
                    "attempt": attempt,
                    "stage": "functional_validation",
                    "errors": feedback,
                    "response": generated,
                    "functional_validation": functional_validation
                })
                continue

            return {
                "status": "validated",
                "attempts": attempt,
                "spec": spec,
                "source": source,
                "validation": validation,
                "functional_validation": functional_validation,
                "history": history
            }

        return {
            "status": "failed",
            "attempts": max_attempts,
            "spec": None,
            "source": None,
            "validation": {
                "status": "failed",
                "errors": feedback,
                "checks": []
            },
            "functional_validation": None,
            "history": history,
            "last_response": last_response
        }

    return generate
