
from collections import deque


class CompatibilityResolutionError(ValueError):
    pass


def _normalize_format(value):
    if not isinstance(value, str) or not value.strip():
        raise CompatibilityResolutionError(
            "Artifact formats must be non-empty strings."
        )

    return value.strip().casefold()


def _validate_component(component, label):
    if not isinstance(component, dict):
        raise CompatibilityResolutionError(
            f"{label} must be a dictionary."
        )

    required = ("name", "input_format", "output_format")

    for field in required:
        value = component.get(field)

        if not isinstance(value, str) or not value.strip():
            raise CompatibilityResolutionError(
                f"{label} has an invalid or missing '{field}'."
            )

    return {
        **component,
        "name": component["name"].strip(),
        "input_format": component["input_format"].strip(),
        "output_format": component["output_format"].strip(),
        "kind": component.get("kind", "operator")
    }


def _find_existing_path(source_format, target_format, catalog):
    source = _normalize_format(source_format)
    target = _normalize_format(target_format)

    if source == target:
        return []

    queue = deque([(source, [])])
    visited = {source}

    while queue:
        current_format, path = queue.popleft()

        for component in catalog:
            input_format = _normalize_format(
                component["input_format"]
            )
            output_format = _normalize_format(
                component["output_format"]
            )

            if input_format != current_format:
                continue

            if output_format in visited:
                continue

            next_path = path + [component]

            if output_format == target:
                return next_path

            visited.add(output_format)
            queue.append((output_format, next_path))

    return None


def _validate_proposed_path(
    source_format,
    target_format,
    proposed_components
):
    if not isinstance(proposed_components, list):
        raise CompatibilityResolutionError(
            "The AI resolver must return a list of components."
        )

    if not proposed_components:
        raise CompatibilityResolutionError(
            "The AI resolver returned an empty transformation path."
        )

    validated = []
    current_format = _normalize_format(source_format)

    for index, component in enumerate(proposed_components, start=1):
        component = _validate_component(
            component,
            f"Proposed component {index}"
        )

        input_format = _normalize_format(
            component["input_format"]
        )
        output_format = _normalize_format(
            component["output_format"]
        )

        if input_format != current_format:
            raise CompatibilityResolutionError(
                f"Proposed component '{component['name']}' "
                f"expects '{component['input_format']}', "
                f"but the previous component produces "
                f"'{current_format}'."
            )

        validated.append(component)
        current_format = output_format

    if current_format != _normalize_format(target_format):
        raise CompatibilityResolutionError(
            "The proposed transformation path does not produce "
            f"the required format '{target_format}'."
        )

    return validated


def resolve_format_incompatibilities(
    planned_steps,
    component_catalog,
    ai_resolver=None
):
    if not isinstance(planned_steps, list) or not planned_steps:
        raise CompatibilityResolutionError(
            "Planned steps must be a non-empty list."
        )

    if not isinstance(component_catalog, list):
        raise CompatibilityResolutionError(
            "Component catalog must be a list."
        )

    validated_steps = [
        _validate_component(step, f"Planned step {index}")
        for index, step in enumerate(planned_steps, start=1)
    ]

    catalog = [
        _validate_component(component, f"Catalog component {index}")
        for index, component in enumerate(component_catalog, start=1)
    ]

    resolved_steps = [validated_steps[0]]
    resolutions = []

    for index in range(len(validated_steps) - 1):
        producer = validated_steps[index]
        consumer = validated_steps[index + 1]

        produced_format = producer["output_format"]
        required_format = consumer["input_format"]

        if (
            _normalize_format(produced_format)
            == _normalize_format(required_format)
        ):
            resolved_steps.append(consumer)
            continue

        gap = {
            "producer": producer["name"],
            "consumer": consumer["name"],
            "produced_format": produced_format,
            "required_format": required_format
        }

        path = _find_existing_path(
            produced_format,
            required_format,
            catalog
        )

        resolution_method = "catalog"

        if path is None and ai_resolver is not None:
            proposal = ai_resolver(gap)

            path = _validate_proposed_path(
                produced_format,
                required_format,
                proposal
            )

            resolution_method = "ai"

        if path is None:
            resolutions.append({
                "gap": gap,
                "status": "unresolved",
                "method": None,
                "transformations": []
            })

            return {
                "status": "incomplete",
                "steps": resolved_steps + validated_steps[index + 1:],
                "resolutions": resolutions
            }

        resolved_steps.extend(path)
        resolved_steps.append(consumer)

        resolutions.append({
            "gap": gap,
            "status": "resolved",
            "method": resolution_method,
            "transformations": [
                component["name"] for component in path
            ]
        })

    return {
        "status": "resolved",
        "steps": resolved_steps,
        "resolutions": resolutions
    }


def generate_validated_transformation(
    gap,
    ai_resolver,
    validator,
    max_attempts=3
):
    if not callable(ai_resolver):
        raise CompatibilityResolutionError(
            "AI resolver must be callable."
        )

    if not callable(validator):
        raise CompatibilityResolutionError(
            "Validator must be callable."
        )

    if not isinstance(max_attempts, int) or max_attempts < 1:
        raise CompatibilityResolutionError(
            "max_attempts must be a positive integer."
        )

    feedback = []
    attempts = []

    for attempt in range(1, max_attempts + 1):
        proposal = ai_resolver(gap, feedback)

        try:
            components = _validate_proposed_path(
                gap["produced_format"],
                gap["required_format"],
                proposal
            )

            validation = validator(components)

            if not isinstance(validation, dict):
                raise CompatibilityResolutionError(
                    "Validator must return a dictionary."
                )

            errors = validation.get("errors", [])

            if not isinstance(errors, list):
                raise CompatibilityResolutionError(
                    "Validator errors must be a list."
                )

            if not errors:
                return {
                    "status": "resolved",
                    "attempts": attempt,
                    "components": components,
                    "validation": validation
                }

            feedback = errors

        except (CompatibilityResolutionError, TypeError, ValueError) as error:
            feedback = [str(error)]

        attempts.append({
            "attempt": attempt,
            "feedback": feedback
        })

    return {
        "status": "failed",
        "attempts": max_attempts,
        "components": [],
        "validation": {
            "errors": feedback
        },
        "history": attempts
    }
