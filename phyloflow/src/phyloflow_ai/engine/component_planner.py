
from phyloflow_ai.engine.compatibility import (
    CompatibilityResolutionError,
    resolve_format_incompatibilities,
)
from phyloflow_ai.engine.operator_registry import (
    discover_registered_operators,
)


class ComponentPlanningError(RuntimeError):
    pass


def _artifact_format(artifact_name, knowledge):
    artifact = knowledge.get("artifacts", {}).get(artifact_name)

    if not isinstance(artifact, dict):
        raise ComponentPlanningError(
            f"Artifact '{artifact_name}' is missing from the knowledge base."
        )

    artifact_format = artifact.get(
        "semantic_format",
        artifact.get("format"),
    )

    if not isinstance(artifact_format, str) or not artifact_format.strip():
        raise ComponentPlanningError(
            f"Artifact '{artifact_name}' has no valid format."
        )

    return artifact_format.strip()


def _normalize_artifact_names(value, app_name, field):
    if isinstance(value, str):
        return [value]

    if not isinstance(value, list) or not value:
        raise ComponentPlanningError(
            f"Application '{app_name}' has an invalid '{field}' definition."
        )

    normalized = []

    for item in value:
        if isinstance(item, str):
            normalized.append(item)
        elif isinstance(item, list) and len(item) == 1:
            normalized.append(item[0])
        else:
            raise ComponentPlanningError(
                f"Application '{app_name}' has unsupported alternatives "
                f"in '{field}'."
            )

    if not all(
        isinstance(name, str) and name.strip()
        for name in normalized
    ):
        raise ComponentPlanningError(
            f"Application '{app_name}' has invalid artifact names "
            f"in '{field}'."
        )

    return normalized


def _select_app_artifacts(app_name, app, field):
    artifacts = app.get(field, [])

    if not artifacts:
        raise ComponentPlanningError(
            f"Application '{app_name}' has no artifacts in '{field}'."
        )

    planning_field = (
        "planning_requires"
        if field == "requires"
        else "planning_produces"
    )

    selected = app.get(planning_field)

    if selected is not None:
        selected = _normalize_artifact_names(
            selected,
            app_name,
            planning_field,
        )

        available = _normalize_artifact_names(
            artifacts,
            app_name,
            field,
        )

        missing = [
            artifact
            for artifact in selected
            if artifact not in available
        ]

        if missing:
            raise ComponentPlanningError(
                f"Application '{app_name}' references artifacts in "
                f"'{planning_field}' that are not declared in "
                f"'{field}': {missing}"
            )

        return selected

    selected = _normalize_artifact_names(
        artifacts,
        app_name,
        field,
    )

    if len(selected) != 1:
        raise ComponentPlanningError(
            f"Application '{app_name}' has multiple artifacts in "
            f"'{field}'. Define '{planning_field}' to select the "
            "artifact used for workflow planning."
        )

    return selected


def _app_contract(app_name, knowledge):
    app = knowledge.get("apps", {}).get(app_name)

    if not isinstance(app, dict):
        raise ComponentPlanningError(
            f"Application '{app_name}' is missing from the knowledge base."
        )

    requirements = _select_app_artifacts(
        app_name,
        app,
        "requires",
    )

    products = _select_app_artifacts(
        app_name,
        app,
        "produces",
    )

    if len(requirements) != 1 or len(products) != 1:
        raise ComponentPlanningError(
            f"Application '{app_name}' requires explicit linear "
            "planning contracts with one selected input and output."
        )

    return {
        "name": app_name,
        "kind": "hp2net_app",
        "input_artifact": requirements[0],
        "output_artifact": products[0],
        "input_format": _artifact_format(
            requirements[0],
            knowledge,
        ),
        "output_format": _artifact_format(
            products[0],
            knowledge,
        ),
    }


def _select_endpoint_apps(requested_tools, knowledge):
    tools = knowledge.get("tools", {})

    if not requested_tools:
        raise ComponentPlanningError(
            "At least one tool must be requested."
        )

    selected = []

    for index, tool_name in enumerate(requested_tools):
        tool = tools.get(tool_name)

        if not isinstance(tool, dict):
            raise ComponentPlanningError(
                f"Tool '{tool_name}' is missing from the knowledge base."
            )

        apps = tool.get("apps", [])

        if not apps:
            raise ComponentPlanningError(
                f"Tool '{tool_name}' has no mapped applications."
            )

        app_name = apps[0] if index == 0 else apps[-1]

        if app_name not in selected:
            selected.append(app_name)

    return selected


def build_component_catalog(
    operators_directory="phyloflow_ai/operators/generated",
):
    operators = discover_registered_operators(
        operators_directory=operators_directory,
    )

    catalog = []

    for operator in operators.values():
        input_format = operator.get("input_format")
        output_format = operator.get("output_format")

        if not input_format or not output_format:
            continue

        catalog.append({
            "name": operator["name"],
            "kind": "operator",
            "input_format": input_format,
            "output_format": output_format,
            "inputs": operator.get("inputs", []),
            "outputs": operator.get("outputs", []),
        })

    return catalog


def plan_component_chain(
    requested_tools,
    knowledge,
    operators_directory="phyloflow_ai/operators/generated",
):
    selected_apps = _select_endpoint_apps(
        requested_tools,
        knowledge,
    )

    planned_steps = [
        _app_contract(app_name, knowledge)
        for app_name in selected_apps
    ]

    catalog = build_component_catalog(
        operators_directory=operators_directory,
    )

    try:
        result = resolve_format_incompatibilities(
            planned_steps=planned_steps,
            component_catalog=catalog,
        )
    except CompatibilityResolutionError as error:
        raise ComponentPlanningError(
            f"Component compatibility resolution failed: {error}"
        ) from error

    if result.get("status") != "resolved":
        unresolved = [
            resolution.get("gap")
            for resolution in result.get("resolutions", [])
            if resolution.get("status") != "resolved"
        ]

        raise ComponentPlanningError(
            f"Could not resolve all component interfaces: {unresolved}"
        )

    return {
        "status": "resolved",
        "requested_tools": list(requested_tools),
        "steps": result["steps"],
        "resolutions": result["resolutions"],
    }
