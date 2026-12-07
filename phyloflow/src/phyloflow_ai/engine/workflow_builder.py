
from collections import deque

from phyloflow_ai.engine.operator_registry import (
    discover_registered_operators
)


VALID_STEP_KINDS = {"hp2net_app", "operator"}


class WorkflowValidationError(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("\n".join(errors))


def _is_nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def _binding_artifacts(binding):
    if _is_nonempty_string(binding):
        return [binding]

    if isinstance(binding, dict):
        if set(binding) == {"many"}:
            artifacts = binding["many"]
            if (
                isinstance(artifacts, list)
                and artifacts
                and all(_is_nonempty_string(item) for item in artifacts)
            ):
                return artifacts

    return None


def _step_dependencies(step, producers):
    dependencies = set()

    for binding in step["inputs"].values():
        artifacts = _binding_artifacts(binding) or []
        for artifact in artifacts:
            producer = producers.get(artifact)
            if producer is not None:
                dependencies.add(producer)

    return dependencies


def validate_workflow(
    workflow,
    available_apps=None,
    available_operators=None
):
    errors = []

    if not isinstance(workflow, dict):
        return ["Workflow must be a dictionary."]

    for field in ("name", "initial_inputs", "steps"):
        if field not in workflow:
            errors.append(f"Missing workflow field: {field}.")

    if errors:
        return errors

    if not _is_nonempty_string(workflow["name"]):
        errors.append("Workflow name must be a non-empty string.")

    initial_inputs = workflow["initial_inputs"]
    steps = workflow["steps"]

    if not isinstance(initial_inputs, list):
        errors.append("Workflow field 'initial_inputs' must be a list.")
        initial_inputs = []

    if not isinstance(steps, list):
        errors.append("Workflow field 'steps' must be a list.")
        steps = []

    initial_set = set()

    for artifact in initial_inputs:
        if not _is_nonempty_string(artifact):
            errors.append(
                "Initial inputs must contain non-empty strings."
            )
        elif artifact in initial_set:
            errors.append(
                f"Duplicate initial input: '{artifact}'."
            )
        else:
            initial_set.add(artifact)

    step_ids = set()
    normalized_steps = []

    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            errors.append(
                f"Step at index {index} must be a dictionary."
            )
            continue

        required = ("id", "kind", "name", "inputs", "outputs")
        missing = [field for field in required if field not in step]

        if missing:
            errors.append(
                f"Step at index {index} is missing fields: "
                + ", ".join(missing)
                + "."
            )
            continue

        step_id = step["id"]
        kind = step["kind"]
        name = step["name"]
        inputs = step["inputs"]
        outputs = step["outputs"]
        parameters = step.get("parameters", {})
        execution = step.get("execution", {})

        if not _is_nonempty_string(step_id):
            errors.append(
                f"Step at index {index} has an invalid ID."
            )
        elif step_id in step_ids:
            errors.append(f"Duplicate step ID: '{step_id}'.")
        else:
            step_ids.add(step_id)

        if not isinstance(kind, str) or kind not in VALID_STEP_KINDS:
            errors.append(
                f"Step '{step_id}' has invalid kind: '{kind}'."
            )

        if not _is_nonempty_string(name):
            errors.append(
                f"Step '{step_id}' must have a non-empty name."
            )

        if not isinstance(parameters, dict):
            errors.append(
                f"Step '{step_id}' parameters must be a dictionary."
            )
            parameters = {}

        if not isinstance(execution, dict):
            errors.append(
                f"Step '{step_id}' execution must be a dictionary."
            )
            execution = {}

        if not isinstance(inputs, dict):
            errors.append(
                f"Step '{step_id}' inputs must be a dictionary."
            )
            inputs = {}

        if not isinstance(outputs, dict):
            errors.append(
                f"Step '{step_id}' outputs must be a dictionary."
            )
            outputs = {}

        for port, binding in inputs.items():
            if not _is_nonempty_string(port):
                errors.append(
                    f"Step '{step_id}' has an invalid input port."
                )
                continue

            if _binding_artifacts(binding) is None:
                errors.append(
                    f"Step '{step_id}' has an invalid binding "
                    f"for input '{port}'. Use an artifact name or "
                    "{'many': [artifact names]}."
                )

        for port, artifact in outputs.items():
            if not _is_nonempty_string(port):
                errors.append(
                    f"Step '{step_id}' has an invalid output port."
                )
            if not _is_nonempty_string(artifact):
                errors.append(
                    f"Step '{step_id}' has an invalid artifact "
                    f"in output '{port}'."
                )

        mode = execution.get("mode", "once")
        if mode not in {"once", "map"}:
            errors.append(
                f"Step '{step_id}' has unsupported execution mode "
                f"'{mode}'."
            )

        if mode == "map":
            map_port = execution.get("over")
            if (
                not _is_nonempty_string(map_port)
                or map_port not in inputs
            ):
                errors.append(
                    f"Mapped step '{step_id}' must define "
                    "'execution.over' as an input port."
                )
            elif len(_binding_artifacts(inputs[map_port]) or []) != 1:
                errors.append(
                    f"Mapped step '{step_id}' must map over one "
                    "collection artifact binding."
                )

        if (
            kind == "hp2net_app"
            and available_apps is not None
            and _is_nonempty_string(name)
            and name not in available_apps
        ):
            errors.append(
                f"Unknown HP2Net application: '{name}'."
            )

        if (
            kind == "operator"
            and available_operators is not None
            and _is_nonempty_string(name)
            and name not in available_operators
        ):
            errors.append(
                f"Unknown operator: '{name}'."
            )

        normalized_steps.append({
            "id": step_id,
            "kind": kind,
            "name": name,
            "parameters": parameters,
            "execution": execution,
            "inputs": inputs,
            "outputs": outputs,
            "_index": index
        })

    if errors:
        return errors

    producers = {}

    for step in normalized_steps:
        for artifact in step["outputs"].values():
            if artifact in initial_set:
                errors.append(
                    f"Artifact '{artifact}' is both an initial input "
                    "and a workflow output."
                )
            elif artifact in producers:
                errors.append(
                    f"Artifact '{artifact}' has multiple producers: "
                    f"'{producers[artifact]}' and '{step['id']}'."
                )
            else:
                producers[artifact] = step["id"]

    for step in normalized_steps:
        for port, binding in step["inputs"].items():
            artifacts = _binding_artifacts(binding) or []

            for artifact in artifacts:
                if artifact in initial_set:
                    continue

                producer = producers.get(artifact)

                if producer is None:
                    errors.append(
                        f"Step '{step['id']}' requires artifact "
                        f"'{artifact}', but no producer or initial "
                        "input was declared."
                    )
                elif producer == step["id"]:
                    errors.append(
                        f"Step '{step['id']}' consumes its own output "
                        f"'{artifact}'."
                    )

    return errors


def build_workflow(
    workflow,
    available_apps=None,
    available_operators=None
):
    errors = validate_workflow(
        workflow,
        available_apps=available_apps,
        available_operators=available_operators
    )

    if errors:
        raise WorkflowValidationError(errors)

    steps = workflow["steps"]

    producers = {
        artifact: step["id"]
        for step in steps
        for artifact in step["outputs"].values()
    }

    step_by_id = {step["id"]: step for step in steps}

    dependencies = {
        step["id"]: _step_dependencies(step, producers)
        for step in steps
    }

    dependents = {
        step_id: set()
        for step_id in step_by_id
    }

    for step_id, required_steps in dependencies.items():
        for required_step in required_steps:
            dependents[required_step].add(step_id)

    original_order = {
        step["id"]: index
        for index, step in enumerate(steps)
    }

    ready = deque(
        step["id"]
        for step in steps
        if not dependencies[step["id"]]
    )

    ordered_ids = []

    while ready:
        current = ready.popleft()
        ordered_ids.append(current)

        for next_step in sorted(
            dependents[current],
            key=original_order.get
        ):
            dependencies[next_step].remove(current)

            if not dependencies[next_step]:
                ready.append(next_step)

    if len(ordered_ids) != len(steps):
        raise WorkflowValidationError([
            "Workflow contains a dependency cycle."
        ])

    ordered_steps = []

    for step_id in ordered_ids:
        step = step_by_id[step_id]

        ordered_steps.append({
            "id": step["id"],
            "kind": step["kind"],
            "name": step["name"],
            "parameters": dict(step.get("parameters", {})),
            "execution": dict(step.get("execution", {})),
            "inputs": dict(step["inputs"]),
            "outputs": dict(step["outputs"]),
            "dependencies": sorted(
                _step_dependencies(step, producers),
                key=original_order.get
            )
        })

    return {
        "name": workflow["name"],
        "initial_inputs": list(workflow["initial_inputs"]),
        "steps": ordered_steps
    }


def _merge_step_contracts(
    step_contracts,
    operators_directory
):
    if step_contracts is None:
        step_contracts = {}

    if not isinstance(step_contracts, dict):
        raise ValueError(
            "Step contracts must be a dictionary."
        )

    discovered_operators = discover_registered_operators(
        operators_directory=operators_directory
    )

    merged_contracts = {
        name: contract.copy()
        for name, contract in discovered_operators.items()
    }

    for name, explicit_contract in step_contracts.items():
        if not isinstance(explicit_contract, dict):
            raise ValueError(
                f"Contract for '{name}' must be a dictionary."
            )

        discovered_contract = merged_contracts.get(name)

        if discovered_contract is not None:
            for field in ("kind", "name", "inputs", "outputs"):
                if (
                    field in explicit_contract
                    and explicit_contract[field]
                    != discovered_contract[field]
                ):
                    raise ValueError(
                        f"Explicit contract for '{name}' conflicts "
                        f"with its registered operator in field '{field}'."
                    )

            merged_contracts[name] = {
                **discovered_contract,
                **explicit_contract
            }
        else:
            merged_contracts[name] = explicit_contract.copy()

    return merged_contracts


def compile_workflow_plan(
    plan,
    step_contracts=None,
    initial_inputs=None,
    artifact_bindings=None,
    operators_directory="phyloflow_ai/operators/generated"
):
    if not isinstance(plan, dict):
        raise ValueError("Plan must be a dictionary.")

    steps = plan.get("steps")

    if not isinstance(steps, list) or not steps:
        raise ValueError(
            "Plan must contain a non-empty steps list."
        )

    if initial_inputs is None:
        initial_inputs = []

    if not isinstance(initial_inputs, list):
        raise ValueError("Initial inputs must be a list.")

    if not isinstance(artifact_bindings, dict):
        raise ValueError("Artifact bindings must be a dictionary.")

    available_contracts = _merge_step_contracts(
        step_contracts=step_contracts,
        operators_directory=operators_directory
    )

    workflow_name = (
        plan.get("workflow_name")
        or plan.get("name")
        or "generated_workflow"
    )

    compiled_steps = []
    expected_bindings = set()

    for index, planned_step in enumerate(steps, start=1):
        if isinstance(planned_step, str):
            tool_name = planned_step
            planned_parameters = {}
            planned_execution = {}
        elif isinstance(planned_step, dict):
            tool_name = planned_step.get("name")
            planned_parameters = planned_step.get("parameters", {})
            planned_execution = planned_step.get("execution", {})
        else:
            raise ValueError(
                f"Plan step {index} must be a string or dictionary."
            )

        if not _is_nonempty_string(tool_name):
            raise ValueError(
                f"Plan step {index} has an invalid tool name."
            )

        if tool_name not in available_contracts:
            raise ValueError(
                f"No contract found for planned tool '{tool_name}'."
            )

        contract = available_contracts[tool_name]

        kind = contract.get("kind")
        name = contract.get("name")
        input_ports = contract.get("inputs")
        output_ports = contract.get("outputs")
        contract_parameters = contract.get("parameters", {})
        contract_execution = contract.get("execution", {})

        if kind not in VALID_STEP_KINDS:
            raise ValueError(
                f"Tool '{tool_name}' has unsupported kind '{kind}'."
            )

        if not _is_nonempty_string(name):
            raise ValueError(
                f"Tool '{tool_name}' has an invalid implementation name."
            )

        if not isinstance(input_ports, list):
            raise ValueError(
                f"Tool '{tool_name}' must declare its inputs as a list."
            )

        if not isinstance(output_ports, list):
            raise ValueError(
                f"Tool '{tool_name}' must declare its outputs as a list."
            )

        if not isinstance(contract_parameters, dict):
            raise ValueError(
                f"Tool '{tool_name}' parameters must be a dictionary."
            )

        if not isinstance(planned_parameters, dict):
            raise ValueError(
                f"Plan parameters for '{tool_name}' must be a dictionary."
            )

        if not isinstance(contract_execution, dict):
            raise ValueError(
                f"Execution contract for '{tool_name}' must be a dictionary."
            )

        if not isinstance(planned_execution, dict):
            raise ValueError(
                f"Execution settings for '{tool_name}' must be a dictionary."
            )

        if not all(
            _is_nonempty_string(port)
            for port in input_ports + output_ports
        ):
            raise ValueError(
                f"Tool '{tool_name}' contains an invalid port name."
            )

        if len(set(input_ports)) != len(input_ports):
            raise ValueError(
                f"Tool '{tool_name}' contains duplicated input ports."
            )

        if len(set(output_ports)) != len(output_ports):
            raise ValueError(
                f"Tool '{tool_name}' contains duplicated output ports."
            )

        if set(input_ports) & set(output_ports):
            raise ValueError(
                f"Tool '{tool_name}' has ports declared as both inputs "
                "and outputs."
            )

        parameters = {
            **contract_parameters,
            **planned_parameters
        }

        execution = {
            **contract_execution,
            **planned_execution
        }

        step_id = f"step_{index}"
        step_inputs = {}
        step_outputs = {}

        for port in input_ports:
            binding_key = f"{step_id}.{port}"
            expected_bindings.add(binding_key)

            if binding_key not in artifact_bindings:
                raise ValueError(
                    f"Missing artifact binding for '{binding_key}'."
                )

            step_inputs[port] = artifact_bindings[binding_key]

        for port in output_ports:
            binding_key = f"{step_id}.{port}"
            expected_bindings.add(binding_key)

            if binding_key not in artifact_bindings:
                raise ValueError(
                    f"Missing artifact binding for '{binding_key}'."
                )

            step_outputs[port] = artifact_bindings[binding_key]

        compiled_steps.append({
            "id": step_id,
            "kind": kind,
            "name": name,
            "parameters": parameters,
            "execution": execution,
            "inputs": step_inputs,
            "outputs": step_outputs
        })

    unexpected_bindings = set(artifact_bindings) - expected_bindings

    if unexpected_bindings:
        raise ValueError(
            "Artifact bindings reference unknown ports: "
            + ", ".join(sorted(unexpected_bindings))
        )

    workflow = {
        "name": workflow_name,
        "initial_inputs": initial_inputs,
        "steps": compiled_steps
    }

    errors = validate_workflow(workflow)

    if errors:
        raise ValueError(
            "Compiled workflow is invalid:\n"
            + "\n".join(errors)
        )

    return build_workflow(workflow)
