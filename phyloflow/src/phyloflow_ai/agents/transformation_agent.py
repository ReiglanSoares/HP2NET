
from phyloflow_ai.engine.compatibility import (
    generate_validated_transformation,
    resolve_format_incompatibilities
)


class TransformationAgentError(RuntimeError):
    pass


def _extract_operator_errors(result):
    errors = []

    validation = result.get("validation")

    if isinstance(validation, dict):
        validation_errors = validation.get("errors", [])
        if isinstance(validation_errors, list):
            errors.extend(validation_errors)
    elif isinstance(validation, list):
        errors.extend(validation)

    functional_validation = result.get("functional_validation")

    if isinstance(functional_validation, dict):
        functional_errors = functional_validation.get("errors", [])
        if isinstance(functional_errors, list):
            errors.extend(functional_errors)

    return list(dict.fromkeys(errors))


def create_transformation_agent(
    compatibility_resolver,
    operator_generator,
    component_catalog=None,
    max_attempts=3,
    operator_registrar=None
):
    if not callable(compatibility_resolver):
        raise ValueError(
            "A compatibility resolver must be callable."
        )

    if not callable(operator_generator):
        raise ValueError(
            "An operator generator must be callable."
        )

    if operator_registrar is not None and not callable(operator_registrar):
        raise ValueError(
            "The operator registrar must be callable."
        )

    if not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError(
            "max_attempts must be a positive integer."
        )

    component_catalog = component_catalog or []

    def resolve(gap, test_case=None):
        source_format = gap.get("produced_format")
        target_format = gap.get("required_format")

        if not source_format or not target_format:
            raise TransformationAgentError(
                "The incompatibility must declare source and target formats."
            )

        planned_steps = [
            {
                "name": gap.get("producer", "Producer"),
                "input_format": source_format,
                "output_format": source_format
            },
            {
                "name": gap.get("consumer", "Consumer"),
                "input_format": target_format,
                "output_format": target_format
            }
        ]

        catalog_result = resolve_format_incompatibilities(
            planned_steps=planned_steps,
            component_catalog=component_catalog
        )

        if catalog_result["status"] == "resolved":
            transformations = catalog_result["steps"][1:-1]

            return {
                "status": "resolved",
                "method": "catalog",
                "components": transformations,
                "operator": None,
                "registration": None,
                "validation": None
            }

        if test_case is None:
            return {
                "status": "failed",
                "method": "ai",
                "components": [],
                "operator": None,
                "registration": None,
                "validation": {
                    "errors": [
                        "A functional test case is required to approve "
                        "a newly generated operator."
                    ]
                }
            }

        def generate_proposal(current_gap, feedback=None):
            proposal = compatibility_resolver(
                current_gap,
                feedback
            )

            if isinstance(proposal, dict):
                proposal = proposal.get("components")

            if not isinstance(proposal, list):
                raise TransformationAgentError(
                    "The compatibility resolver must return a list "
                    "of components or a dictionary containing "
                    "a components list."
                )

            return proposal

        def validate_proposal(components):
            if len(components) != 1:
                return {
                    "errors": [
                        "Only one generated operator is supported "
                        "per transformation at this stage."
                    ]
                }

            component = components[0]

            try:
                result = operator_generator(
                    gap=gap,
                    proposal=components,
                    test_case=test_case,
                    max_attempts=max_attempts
                )
            except Exception as error:
                return {
                    "errors": [
                        f"Operator generation failed: {error}"
                    ]
                }

            if not isinstance(result, dict):
                return {
                    "errors": [
                        "Operator generator returned an invalid result."
                    ]
                }

            if result.get("status") != "validated":
                errors = _extract_operator_errors(result)

                return {
                    "errors": errors or [
                        "Generated operator did not pass validation."
                    ]
                }

            spec = result.get("spec")
            source = result.get("source")

            if not isinstance(spec, dict) or not isinstance(source, str):
                return {
                    "errors": [
                        "Validated operator must include its specification "
                        "and source code."
                    ]
                }

            validated_component = {
                **component,
                "input_format": source_format,
                "output_format": target_format,
                "implementation": {
                    "spec": spec,
                    "source": source
                }
            }

            return {
                "errors": [],
                "operator": result,
                "component": validated_component
            }

        result = generate_validated_transformation(
            gap=gap,
            ai_resolver=generate_proposal,
            validator=validate_proposal,
            max_attempts=max_attempts
        )

        if result["status"] != "resolved":
            return {
                "status": "failed",
                "method": "ai",
                "components": [],
                "operator": None,
                "registration": None,
                "validation": result
            }

        validated = result["validation"]
        operator = validated["operator"]
        component = validated["component"]
        registration = None

        if operator_registrar is not None:
            try:
                registration = operator_registrar(
                    source=operator["source"],
                    spec=operator["spec"],
                    metadata={
                        "input_format": source_format,
                        "output_format": target_format
                    }
                )
            except Exception as error:
                return {
                    "status": "failed",
                    "method": "ai",
                    "components": [],
                    "operator": operator,
                    "registration": None,
                    "validation": {
                        "errors": [
                            f"Operator registration failed: {error}"
                        ],
                        "transformation": result
                    }
                }

            if not isinstance(registration, dict):
                return {
                    "status": "failed",
                    "method": "ai",
                    "components": [],
                    "operator": operator,
                    "registration": None,
                    "validation": {
                        "errors": [
                            "Operator registrar returned an invalid result."
                        ],
                        "transformation": result
                    }
                }

            if registration.get("status") != "registered":
                return {
                    "status": "failed",
                    "method": "ai",
                    "components": [],
                    "operator": operator,
                    "registration": registration,
                    "validation": {
                        "errors": [
                            "Operator registrar did not confirm registration."
                        ],
                        "transformation": result
                    }
                }

            component["implementation"]["registration"] = registration
            operator["registration"] = registration

        return {
            "status": "resolved",
            "method": "ai",
            "components": [component],
            "operator": operator,
            "registration": registration,
            "validation": result
        }

    return resolve
