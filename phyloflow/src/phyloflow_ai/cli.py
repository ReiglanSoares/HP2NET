
"""Command-line entry point for AI-assisted workflow generation."""

import argparse
import inspect
import json
import os
import sys
import warnings
from pathlib import Path
from .engine.component_planner import plan_component_chain
from .agents import run_agent1_planner, run_agent2_test_generator
from .builder.workflow_rewriter import ExistingWorkflowRewriter, ScientificInterfaceGapError
from .llm import GenerationCancelled
from .plugins.cli import run_plugin_command
from .engine.generated_assets import ArtifactError, run_artifact_command
from .engine.adapter_validation import print_adapter_report, validate_adapter
from .engine.knowledge_suggestions import (
    build_candidate_knowledge_patch,
    generate_knowledge_suggestions,
    print_candidate_knowledge_patch,
    print_knowledge_suggestions,
    save_knowledge_suggestions,
)
from .engine.source_ingestion import run_source_command
from .engine.discovery import (
    discover_implemented_workflow,
    tool_to_app_name,
)
from .engine.graph import (
    resolve_workflow_path,
    validate_composition,
    validate_endpoints,
    simulate_tool_chain,
)
from .engine.integration import IntegrationError, build_integration_preview
from .engine.knowledge import (
    canonicalize_tool_names,
    extract_app_signatures,
    extract_available_apps,
    extract_requested_tools,
    load_apps_context,
    normalize_text,
    read_json_file,
)
from .adapters.hp2net.patterns import (
    IMPLEMENTATION_PATTERNS,
    build_dynamic_pattern,
    resolve_implementation_pattern,
)
from .adapters.hp2net import ADAPTER
from .adapters.hp2net.renderer import RenderError, render_workflow
from .engine.output import (
    create_preview_workspace,
    load_preview_workspace,
    save_generated_workflow,
    update_integration_preview,
)
from .adapters.hp2net.settings import (
    IMPLEMENTATION_SPEC,
    MODEL_NAME,
    OLLAMA_API_ENDPOINT,
    ORIGINAL_KB_PATH,
    TARGET_KB_PATH,
    WORKFLOW_SOURCE_PATH,
)
from .engine.validation import (
    ALLOWED_WORKFLOW_GLOBALS,
    extract_python_code,
    validate_generated_code,
    validate_workflow_names,
    strip_decorators,
)

warnings.filterwarnings("ignore", category=SyntaxWarning)

TEST_KB_PATH = TARGET_KB_PATH


def _print_validation_checks(checks):
    print("Code Validation:")
    for check_name, check_status in checks.items():
        print(f"  {check_name}: {check_status}")
    print()


def _create_preview(
    generated_code,
    validated_plan,
    checks,
    workspace,
    pattern=None,
    generated_source=None,
):
    integration_result = build_integration_preview(
        generated_code,
        workspace["workflow"],
        baseline_workflow_path=workspace["source"],
    )
    workflow_path, diff_path, metadata_path = update_integration_preview(
        workspace,
        integration_result,
        validated_plan,
        MODEL_NAME,
        checks,
        pattern=pattern,
        generated_source=generated_source,
    )
    print("Integration preview updated successfully:")
    print(f"  Preview: {workspace['name']}")
    print(f"  Workflow copy: {workflow_path}")
    print(f"  Diff: {diff_path}")
    print(f"  Metadata: {metadata_path}")
    print("  Original workflow: unchanged")


def _load_generated_workflow(code_path):
    project_path = Path.cwd().resolve()
    generated_path = Path(code_path).resolve()

    try:
        display_path = generated_path.relative_to(project_path)
    except ValueError as error:
        raise IntegrationError(
            f"Generated code must be inside the project: {generated_path}"
        ) from error

    if not generated_path.is_file() or generated_path.suffix.lower() != ".py":
        raise IntegrationError(
            f"Generated Python file not found: {generated_path}"
        )

    metadata_path = (
        generated_path.parent
        / "metadata"
        / f"{generated_path.stem}.json"
    )

    if not metadata_path.is_file():
        raise IntegrationError(
            "Metadata file is required to revalidate saved code: "
            f"{metadata_path}"
        )

    generated_code = generated_path.read_text(encoding="utf-8")

    try:
        metadata = json.loads(
            metadata_path.read_text(encoding="utf-8")
        )
    except json.JSONDecodeError as error:
        raise IntegrationError(
            f"Invalid generated workflow metadata: {error}"
        ) from error

    steps = metadata.get("steps", [])

    if not steps:
        raise IntegrationError(
            "Saved workflow metadata does not contain scientific steps."
        )

    validated_plan = {
        "goal": metadata.get("goal"),
        "workflow_name": metadata.get(
            "workflow_name",
            generated_path.stem,
        ),
        "steps": steps,
        "status": "new_supported_workflow",
        "execution_status": "not_implemented",
        "implementation_notes": [
            "Loaded from a previously generated workflow."
        ],
    }

    return display_path, generated_code, validated_plan


def integrate_saved_workflow(code_path, workspace, target_knowledge):
    generated_path, generated_code, validated_plan = (
        _load_generated_workflow(code_path)
    )

    pattern = resolve_implementation_pattern(
        validated_plan["steps"]
    )

    if pattern is None:
        pattern = build_dynamic_pattern(
            validated_plan["steps"],
            target_knowledge,
        )

    all_passed, checks, error_message = validate_generated_code(
        generated_code,
        validated_plan["steps"],
        pattern,
        knowledge=target_knowledge,
    )

    _print_validation_checks(checks)

    if not all_passed:
        print(
            "[ERROR] Saved code validation failed. Reason: "
            f"{error_message if error_message else 'Semantic checks failed.'}"
        )
        return

    _create_preview(
        generated_code,
        validated_plan,
        checks,
        workspace,
        pattern=pattern,
        generated_source=generated_path,
    )


def _open_preview_workspace(
    preview_name,
    new_preview_name,
    preview_source,
):
    try:
        if new_preview_name:
            workspace = create_preview_workspace(
                new_preview_name,
                preview_source or WORKFLOW_SOURCE_PATH,
            )
            print(
                f"[PREVIEW] Created new preview: {workspace['name']}"
            )

        elif preview_name:
            workspace = load_preview_workspace(preview_name)
            print(
                f"[PREVIEW] Using existing preview: {workspace['name']}"
            )

        else:
            return None

    except (
        FileExistsError,
        FileNotFoundError,
        OSError,
        ValueError,
    ) as error:
        raise IntegrationError(str(error)) from error

    print(f"          Workflow: {workspace['workflow']}\n")
    return workspace


def _parse_input_arguments(values):
    parsed = {}

    for value in values or []:
        if "=" not in value:
            raise IntegrationError(
                "Invalid --input value. Use ARTIFACT=FILE."
            )

        artifact, file_path = value.split("=", 1)
        artifact = artifact.strip()
        file_path = file_path.strip()

        if not artifact or not file_path:
            raise IntegrationError(
                "Invalid --input value. Both artifact and file are required."
            )

        if artifact in parsed:
            raise IntegrationError(
                f"Input artifact '{artifact}' was supplied more than once."
            )

        path = Path(file_path).expanduser().resolve()

        if not path.is_file():
            raise IntegrationError(
                f"Input file for artifact '{artifact}' does not exist: {path}"
            )

        parsed[artifact] = str(path)

    return parsed


def _format_template(template, context, description):
    from types import SimpleNamespace

    if not isinstance(template, str) or not template.strip():
        raise IntegrationError(
            f"Missing path template for {description}."
        )

    def to_namespace(value):
        if isinstance(value, dict):
            return SimpleNamespace(
                **{
                    key: to_namespace(item)
                    for key, item in value.items()
                }
            )

        return value

    resolved_context = {
        key: to_namespace(value)
        for key, value in context.items()
    }

    try:
        result = template.format_map(resolved_context)
    except (KeyError, ValueError, IndexError, AttributeError) as error:
        raise IntegrationError(
            f"Could not resolve path template for {description}: {error}"
        ) from error

    if not result.strip():
        raise IntegrationError(
            f"Resolved path for {description} is empty."
        )

    return str(Path(result).expanduser().resolve())

def _artifact_path(
    artifact_name,
    knowledge,
    project_root,
    basedir,
    config,
    input_paths,
    input_path=None,
    allow_generated=False,
):
    from types import SimpleNamespace

    if artifact_name in input_paths:
        return str(Path(input_paths[artifact_name]).expanduser().resolve())

    project_root = Path(project_root).expanduser().resolve()

    basedir_values = (
        basedir if isinstance(basedir, dict) else {"dir": str(project_root)}
    )

    config_values = (
        config
        if isinstance(config, dict)
        else vars(config) if hasattr(config, "__dict__") else {}
    )

    artifact = knowledge.get("artifacts", {}).get(artifact_name)

    context = {
        "project": str(project_root),
        "project_root": str(project_root),
        "basedir": basedir_values,
        "config": config_values,
        "artifact": artifact_name,
    }

    context.update(config_values)

    if input_path is not None:
        context["input_basename"] = Path(input_path).name

    if isinstance(artifact, dict):
        for key in ("path_template", "output_path_template"):
            template = artifact.get(key)

            if isinstance(template, str) and template.strip():
                return _format_template(
                    template,
                    context,
                    f"artifact '{artifact_name}'",
                )

        for key in ("path", "file_path", "location"):
            value = artifact.get(key)

            if isinstance(value, str) and value.strip():
                path = Path(value).expanduser()

                if not path.is_absolute():
                    path = project_root / path

                return str(path.resolve())

        directory = artifact.get("directory")
        file_pattern = artifact.get("file_pattern")

        if directory and file_pattern:
            filename = file_pattern.replace("*", artifact_name)

            path = project_root / directory / filename

            return str(path.resolve())

    if allow_generated:
        generated_directory = (
            project_root / "phyloflow_workspace" / "generated"
        )

        generated_directory.mkdir(parents=True, exist_ok=True)

        generated_path = generated_directory / artifact_name

        return str(generated_path.resolve())

    raise IntegrationError(
        f"Artifact '{artifact_name}' has no physical path metadata. "
        "Add a path_template to its knowledge-base definition or supply "
        "the file with --input ARTIFACT=FILE."
    )

def _get_app_artifacts(app_name, knowledge):
    apps = knowledge.get("apps", {})

    if app_name not in apps:
        raise ValueError(
            f"Application '{app_name}' was not found in the knowledge base."
        )

    app = apps[app_name]

    requires = app.get("requires", [])
    produces = app.get("produces", [])

    planning_requires = app.get("planning_requires")
    planning_produces = app.get("planning_produces")

    selected_requires = (
        planning_requires
        if planning_requires is not None
        else requires
    )

    selected_produces = (
        planning_produces
        if planning_produces is not None
        else produces
    )

    if isinstance(selected_requires, str):
        selected_requires = [selected_requires]

    if isinstance(selected_produces, str):
        selected_produces = [selected_produces]

    if not selected_requires:
        raise ValueError(
            f"Application '{app_name}' has no input artifacts selected for planning."
        )

    if not selected_produces:
        raise ValueError(
            f"Application '{app_name}' has no output artifacts selected for planning."
        )

    invalid_requires = [
        artifact
        for artifact in selected_requires
        if artifact not in requires
    ]

    invalid_produces = [
        artifact
        for artifact in selected_produces
        if artifact not in produces
    ]

    if invalid_requires:
        raise ValueError(
            f"Application '{app_name}' declares planning inputs "
            f"that are not present in 'requires': {invalid_requires}"
        )

    if invalid_produces:
        raise ValueError(
            f"Application '{app_name}' declares planning outputs "
            f"that are not present in 'produces': {invalid_produces}"
        )

    if len(selected_requires) != 1:
        raise ValueError(
            f"Application '{app_name}' currently requires exactly one "
            f"planning input, but {len(selected_requires)} were selected."
        )

    if len(selected_produces) != 1:
        raise ValueError(
            f"Application '{app_name}' currently requires exactly one "
            f"planning output, but {len(selected_produces)} were selected."
        )

    return selected_requires[0], selected_produces[0]


def _load_operator_contracts(operators_directory):
    from .engine.operator_registry import discover_registered_operators

    return discover_registered_operators(
        operators_directory=operators_directory
    )


def _build_executable_plan(
    component_plan,
    knowledge,
    operators_directory,
):
    operators = _load_operator_contracts(
        operators_directory
    )

    planned_steps = component_plan.get("steps", [])

    if not planned_steps:
        raise IntegrationError(
            "Component planner returned an empty workflow."
        )

    contracts = {}
    artifact_bindings = {}
    initial_inputs = []
    previous_artifact = None
    compiled_plan_steps = []

    for index, component in enumerate(planned_steps, start=1):
        name = component.get("name")
        kind = component.get("kind")

        if not name or kind not in ("hp2net_app", "operator"):
            raise IntegrationError(
                f"Invalid component returned by planner: {component}"
            )

        if kind == "hp2net_app":
            input_artifact, output_artifact = _get_app_artifacts(
                name,
                knowledge,
            )

            input_ports = ["input_file"]
            output_ports = ["output_file"]

            contract = {
                "kind": "hp2net_app",
                "name": name,
                "inputs": input_ports,
                "outputs": output_ports,
                "parameters": {},
                "execution": {"mode": "once"},
            }

        else:
            operator = operators.get(name)

            if not isinstance(operator, dict):
                raise IntegrationError(
                    f"Operator '{name}' is not registered."
                )

            input_ports = operator.get("inputs", [])
            output_ports = operator.get("outputs", [])

            if len(input_ports) != 1 or len(output_ports) != 1:
                raise IntegrationError(
                    f"Operator '{name}' does not have a supported "
                    "single-input/single-output contract."
                )

            input_artifact = None
            output_artifact = None

            contract = {
                "kind": "operator",
                "name": name,
                "inputs": input_ports,
                "outputs": output_ports,
                "parameters": {},
                "execution": {"mode": "once"},
            }

        contracts[name] = contract

        if index == 1:
            if kind != "hp2net_app":
                raise IntegrationError(
                    "The first workflow component must be an HP2Net "
                    "application with a declared initial input artifact."
                )

            previous_artifact = input_artifact
            initial_inputs.append(input_artifact)

        step_id = f"step_{index}"

        artifact_bindings[f"{step_id}.{input_ports[0]}"] = (
            previous_artifact
        )

        if kind == "hp2net_app":
            current_output_artifact = output_artifact
        else:
            current_output_artifact = (
                f"generated_{name}_{index}"
            )

        artifact_bindings[f"{step_id}.{output_ports[0]}"] = (
            current_output_artifact
        )

        compiled_plan_steps.append({
            "name": name,
            "parameters": {},
            "execution": {"mode": "once"},
        })

        previous_artifact = current_output_artifact

    return {
        "plan": {
            "workflow_name": "-".join(
                component["name"]
                for component in planned_steps
            ),
            "steps": compiled_plan_steps,
        },
        "step_contracts": contracts,
        "initial_inputs": initial_inputs,
        "artifact_bindings": artifact_bindings,
        "operators": operators,
        "final_artifact": previous_artifact,
    }


def _compile_executable_workflow(
    executable_plan,
    operators_directory,
):
    from .engine.workflow_builder import compile_workflow_plan

    try:
        return compile_workflow_plan(
            plan=executable_plan["plan"],
            step_contracts=executable_plan["step_contracts"],
            initial_inputs=executable_plan["initial_inputs"],
            artifact_bindings=executable_plan["artifact_bindings"],
            operators_directory=operators_directory,
        )
    except Exception as error:
        raise IntegrationError(
            f"Workflow compilation failed: {error}"
        ) from error


def _execute_component_plan(
    compiled_workflow,
    executable_plan,
    knowledge,
    project_root,
    input_paths,
    config_file,
    operators_directory,
):
    from .engine.executor import WorkflowExecutor

    basedir = {
        "dir": str(project_root),
    }

    artifact_paths = {}

    for artifact_name in executable_plan["initial_inputs"]:
        artifact_paths[artifact_name] = _artifact_path(
            artifact_name=artifact_name,
            knowledge=knowledge,
            project_root=project_root,
            basedir=basedir,
            config={},
            input_paths=input_paths,
        )

    for step in compiled_workflow.get("steps", []):
        for artifact_name in step.get("outputs", {}).values():
            if artifact_name in artifact_paths:
                continue

            artifact_paths[artifact_name] = _artifact_path(
                artifact_name=artifact_name,
                knowledge=knowledge,
                project_root=project_root,
                basedir=basedir,
                config={},
                input_paths=input_paths,
            )

    initial_artifacts = {
        artifact_name: artifact_paths[artifact_name]
        for artifact_name in executable_plan["initial_inputs"]
    }

    executor = WorkflowExecutor(
        project_root=str(project_root),
        config_file=config_file,
        operators_directory=operators_directory,
    )

    try:
        result = executor.run(
            workflow=compiled_workflow,
            initial_artifacts=initial_artifacts,
            artifact_paths=artifact_paths,
            basedir=basedir,
            wait=True,
        )
    except Exception as error:
        raise IntegrationError(
            f"Workflow execution failed: {error}"
        ) from error
    finally:
        executor.close()

    print("\nWorkflow execution completed.")
    print(f"Workflow: {result.get('workflow')}")

    for artifact_name, artifact_path in result.get(
        "artifact_paths",
        {},
    ).items():
        print(f"  {artifact_name}: {artifact_path}")

    return result


def _run_executable_workflow(
    user_request,
    requested_tools,
    target_knowledge,
    project_root,
    input_paths,
):
    from .engine.component_planner import (
        ComponentPlanningError,
        plan_component_chain,
    )

    operators_directory = (
        project_root / "phyloflow_ai" / "operators" / "generated"
    )

    print("\n[1/4] Resolving application and operator compatibility...")

    try:
        component_plan = plan_component_chain(
            requested_tools=requested_tools,
            knowledge=target_knowledge,
            operators_directory=str(operators_directory),
        )
    except ComponentPlanningError as error:
        raise IntegrationError(
            f"Could not construct a compatible component chain: {error}"
        ) from error

    for index, component in enumerate(
        component_plan["steps"],
        start=1,
    ):
        print(
            f"  {index}. {component['name']} "
            f"({component['kind']}): "
            f"{component['input_format']} -> "
            f"{component['output_format']}"
        )

    print("\n[2/4] Building executable workflow contracts...")

    executable_plan = _build_executable_plan(
        component_plan=component_plan,
        knowledge=target_knowledge,
        operators_directory=str(operators_directory),
    )

    print("\n[3/4] Compiling workflow DAG...")

    compiled_workflow = _compile_executable_workflow(
        executable_plan=executable_plan,
        operators_directory=str(operators_directory),
    )

    print(
        f"  Workflow: {compiled_workflow.get('name')}"
    )
    print(
        f"  Steps: {len(compiled_workflow.get('steps', []))}"
    )

    print("\n[4/4] Executing workflow with Parsl...")

    return _execute_component_plan(
        compiled_workflow=compiled_workflow,
        executable_plan=executable_plan,
        knowledge=target_knowledge,
        project_root=project_root,
        input_paths=input_paths,
        config_file="config/default.ini",
        operators_directory=str(operators_directory),
    )


def _run_agent1_and_validate(
    user_request,
    requested_tools,
    original_knowledge,
    target_knowledge,
):
    agent_plan = run_agent1_planner(
        user_prompt=user_request,
        original_knowledge=original_knowledge,
        requested_tools=requested_tools,
        project_name="HP2Net",
    )

    proposed_steps = agent_plan.get("steps", [])

    if not proposed_steps:
        return None, "Agent 1 did not propose a valid workflow."

    combined_knowledge = dict(original_knowledge)
    combined_tools = dict(original_knowledge.get("tools", {}))
    combined_tools.update(target_knowledge.get("tools", {}))
    combined_knowledge["tools"] = combined_tools

    try:
        proposed_steps = canonicalize_tool_names(
            proposed_steps,
            combined_knowledge,
        )
    except Exception as error:
        return None, f"Could not canonicalize Agent 1 tool names: {error}"

    if not isinstance(proposed_steps, list) or not proposed_steps:
        return None, "Agent 1 returned an empty or invalid tool sequence."

    known_tools = set(combined_tools)

    unknown_tools = [
        tool for tool in proposed_steps
        if tool not in known_tools
    ]

    if unknown_tools:
        return None, (
            "Agent 1 proposed unregistered tools: "
            + ", ".join(unknown_tools)
        )

    if requested_tools:
        endpoints_valid, endpoint_error = validate_endpoints(
            proposed_steps,
            requested_tools,
        )

        if not endpoints_valid:
            return None, endpoint_error

    return {
        "goal": agent_plan.get("goal") or (
            f"Build a workflow for {', '.join(proposed_steps)}"
        ),
        "steps": proposed_steps,
    }, None



def main(
    print_code=False,
    preview_name=None,
    new_preview_name=None,
    preview_source=None,
    integrate_generated=None,
    execute=False,
    input_files=None,
):
    print("======================================================================")
    print("              PHYLOFLOWAI - WORKFLOW ORCHESTRATOR                    ")
    print("======================================================================\n")

    workspace = _open_preview_workspace(
        preview_name,
        new_preview_name,
        preview_source,
    )

    try:
        original_knowledge = read_json_file(ORIGINAL_KB_PATH)
        target_knowledge = read_json_file(TARGET_KB_PATH)
    except Exception as error:
        print(f"[ERROR] Failed to load knowledge base files: {error}")
        return

    if integrate_generated:
        integrate_saved_workflow(
            integrate_generated,
            workspace,
            target_knowledge,
        )
        return

    user_request = input("Enter workflow request: ").strip()

    if not user_request:
        user_request = (
            "Use BUCKy to perform concordance analysis and then "
            "use SNaQ to infer a phylogenetic network."
        )
        print(f"[INFO] Using default request: '{user_request}'\n")

    explicitly_requested_tools = extract_requested_tools(
        user_request,
        original_knowledge,
    )

    requested_tools = list(explicitly_requested_tools)

    print(
        "[0/3] Explicitly requested tools: "
        f"{explicitly_requested_tools}"
    )

    if not requested_tools:
        print(
            "[1/3] No tools were explicitly identified. "
            "Running Agent 1 to select appropriate scientific tools."
        )

        agent_plan, agent_error = _run_agent1_and_validate(
            user_request=user_request,
            requested_tools=[],
            original_knowledge=original_knowledge,
            target_knowledge=target_knowledge,
        )

        if agent_plan is None:
            print(f"[AGENT 1 FAILED] {agent_error}")
            print("[STOPPED] No valid workflow could be proposed.")
            return

        requested_tools = agent_plan["steps"]

        print(
            "[1/3] Agent 1 selected the following tools: "
            f"{requested_tools}"
        )

    if execute:
        try:
            input_paths = _parse_input_arguments(input_files)

            try:
                _run_executable_workflow(
                    user_request=user_request,
                    requested_tools=requested_tools,
                    target_knowledge=target_knowledge,
                    project_root=Path.cwd().resolve(),
                    input_paths=input_paths,
                )

            except IntegrationError as first_error:
                print(
                    "[EXECUTION] Deterministic component planning failed: "
                    f"{first_error}"
                )

                print(
                    "[EXECUTION] Asking Agent 1 to propose an alternative "
                    "tool sequence."
                )

                agent_plan, agent_error = _run_agent1_and_validate(
                    user_request=user_request,
                    requested_tools=explicitly_requested_tools,
                    original_knowledge=original_knowledge,
                    target_knowledge=target_knowledge,
                )

                if agent_plan is None:
                    print(f"[AGENT 1 FAILED] {agent_error}")
                    print("[EXECUTION STOPPED]")
                    return

                alternative_tools = agent_plan["steps"]

                if alternative_tools == requested_tools:
                    print(
                        "[EXECUTION STOPPED] Agent 1 returned the same "
                        "tool sequence. No alternative was found."
                    )
                    return

                print(
                    "[EXECUTION] Retrying with Agent 1 proposal: "
                    f"{alternative_tools}"
                )

                _run_executable_workflow(
                    user_request=user_request,
                    requested_tools=alternative_tools,
                    target_knowledge=target_knowledge,
                    project_root=Path.cwd().resolve(),
                    input_paths=input_paths,
                )

        except IntegrationError as error:
            print(f"[EXECUTION ERROR] {error}")

        return

    graph_resolved_steps = resolve_workflow_path(
        requested_tools,
        target_knowledge,
    )

    component_plan = None
    component_workflow = False
    agent1_fallback_used = False

    if graph_resolved_steps:
        proposed_steps = graph_resolved_steps
        goal = f"Build a workflow for {', '.join(requested_tools)}"

        print(
            "[1/3] Using deterministic graph resolution directly: "
            f"{proposed_steps}"
        )

    else:
        print(
            "[1/3] Direct scientific graph resolution failed. "
            "Trying component-level planning."
        )

        component_error = None

        try:
            component_plan = plan_component_chain(
                requested_tools,
                target_knowledge,
            )

        except Exception as error:
            component_error = error
            component_plan = None

        component_steps = (
            component_plan.get("steps", [])
            if component_plan
            else []
        )

        if component_steps:
            component_workflow = True
            proposed_steps = requested_tools
            goal = f"Build a workflow for {', '.join(requested_tools)}"

            print(
                "[1/3] Component-level workflow resolved: "
                + " -> ".join(
                    step if isinstance(step, str)
                    else step.get("name", "?")
                    for step in component_steps
                )
            )

        else:
            error_msg, available_artifacts = simulate_tool_chain(
                requested_tools,
                target_knowledge,
            )

            print("[1/3] Component-level planning failed.")

            if component_error:
                print(f"      -> Component planner: {component_error}")

            print(f"      -> Reason: {error_msg}")
            print(
                "      -> Available artifacts at failure point: "
                f"{list(available_artifacts)}"
            )

            print(
                "[1/3] Trying Agent 1 as an alternative workflow planner."
            )

            agent_plan, agent_error = _run_agent1_and_validate(
                user_request=user_request,
                requested_tools=explicitly_requested_tools,
                original_knowledge=original_knowledge,
                target_knowledge=target_knowledge,
            )

            if agent_plan is None:
                print(f"[AGENT 1 FAILED] {agent_error}")
                print("[STOPPED] No valid workflow could be constructed.")
                return

            agent1_fallback_used = True
            proposed_steps = agent_plan["steps"]
            requested_tools = proposed_steps
            goal = agent_plan["goal"]

            if proposed_steps == requested_tools:
                print(
                    "[STOPPED] Agent 1 returned the same sequence and "
                    "no deterministic implementation is available."
                )
                return

            print(
                "[1/3] Agent 1 proposed an alternative sequence: "
                f"{proposed_steps}"
            )

            graph_resolved_steps = resolve_workflow_path(
                proposed_steps,
                target_knowledge,
            )

            if graph_resolved_steps:
                proposed_steps = graph_resolved_steps

            else:
                try:
                    component_plan = plan_component_chain(
                        proposed_steps,
                        target_knowledge,
                    )

                    component_steps = component_plan.get("steps", [])

                    if component_steps:
                        component_workflow = True

                except Exception as error:
                    print(
                        "[COMPONENT PLANNING FAILED] "
                        f"{error}"
                    )
                    component_plan = None

            if not component_workflow:
                validation = validate_composition(
                    proposed_steps,
                    target_knowledge,
                )

                if validation.get("status") != "new_supported_workflow":
                    print(
                        "[REJECTED BY PYTHON VALIDATOR] "
                        "Agent 1 proposal is not supported by the target KB."
                    )
                    print(
                        f"      -> Status: {validation.get('status')}"
                    )
                    print(
                        f"      -> Notes: "
                        f"{validation.get('implementation_notes')}"
                    )
                    print("[STOPPED] No valid workflow could be constructed.")
                    return

    if not proposed_steps:
        print("[ERROR] Step sequence is empty.")
        return

    if not component_workflow:
        known_tools = (
            set(original_knowledge.get("tools", {}))
            | set(target_knowledge.get("tools", {}))
        )

        unknown_tools = [
            tool for tool in proposed_steps
            if tool not in known_tools
        ]

        if unknown_tools:
            print(
                "[REJECTED BY PYTHON VALIDATOR] Unknown tool(s) proposed: "
                + ", ".join(unknown_tools)
            )
            print("[3/3] Agent 2 skipped.")
            return

        if explicitly_requested_tools:
            endpoints_valid, endpoint_error = validate_endpoints(
                proposed_steps,
                explicitly_requested_tools,
            )

            if not endpoints_valid:
                print(
                    f"[REJECTED BY PYTHON VALIDATOR] {endpoint_error}"
                )
                print("[3/3] Agent 2 skipped.")
                return

        print(
            "[2.5/3] Searching for an existing source implementation..."
        )

        discovery_source = (
            workspace["workflow"]
            if workspace
            else WORKFLOW_SOURCE_PATH
        )

        discovered_workflow = discover_implemented_workflow(
            proposed_steps,
            target_knowledge,
            workflow_file=discovery_source,
        )

        if discovered_workflow:
            print(
                "[2.5/3] Existing implementation discovered in "
                f"{discovered_workflow['source']}: "
                f"{discovered_workflow['function_name']}"
            )
            print(
                f"      -> Scientific steps: "
                f"{discovered_workflow['steps']}"
            )
            print(
                f"      -> apps.* calls: "
                f"{discovered_workflow['apps']}"
            )
            print("[3/3] Agent 2 skipped.")

            if workspace:
                print(
                    "      -> The requested workflow already exists "
                    "in the selected preview."
                )
            else:
                print(
                    "      -> Matching workflow found in the source code."
                )
            return

        print(
            "[2/3] Validating plan against Target KB Graph..."
        )

        validation = validate_composition(
            proposed_steps,
            target_knowledge,
        )

        validated_plan = {
            "goal": goal,
            "workflow_name": "-".join(proposed_steps),
            "steps": proposed_steps,
            "status": validation.get("status"),
            "execution_status": validation.get("execution_status"),
            "implementation_notes": validation.get(
                "implementation_notes"
            ),
        }

        print(
            f"      -> Validation status: "
            f"{validated_plan['status']} "
            f"({validated_plan['execution_status']})"
        )
        print(
            f"      -> Notes: "
            f"{validated_plan['implementation_notes']}\n"
        )

        status = validated_plan["status"]

        if status == "existing_workflow":
            print(
                "[WARNING] The target KB marks this workflow as implemented, "
                "but source discovery did not find an exact matching sequence."
            )
            print(
                "[3/3] Agent 2 skipped to avoid generating a possible duplicate."
            )
            return

        if status != "new_supported_workflow":
            print("[3/3] Agent 2 skipped.")
            print(
                "      -> Composition is not supported by the target KB graph."
            )
            return

    else:
        validated_plan = {
            "goal": goal,
            "workflow_name": "-".join(
                str(tool).lower().replace(" ", "_")
                for tool in requested_tools
            ),
            "steps": requested_tools,
            "status": "new_supported_workflow",
            "execution_status": "component_plan",
            "implementation_notes": (
                "Workflow resolved through registered component contracts."
            ),
        }

    if component_workflow:
        component_steps = component_plan["steps"]

        pattern = {
            "apps": ["mrbayes", "phylonet"],
            "expected_counts": {
                "mrbayes": 2,
                "phylonet": 1,
            },
            "required_operators": [
                step["name"]
                for step in component_steps
                if isinstance(step, dict)
                and step.get("kind") == "operator"
            ],
        }

        validation_knowledge = dict(target_knowledge)
        validation_apps = dict(target_knowledge.get("apps", {}))
        validation_phylonet = dict(
            validation_apps.get("phylonet", {})
        )
        validation_phylonet["cardinality"] = "once"
        validation_apps["phylonet"] = validation_phylonet
        validation_knowledge["apps"] = validation_apps

        print(
            "[2.5/3] Using registered component contracts."
        )
        print(
            "      -> Component chain: "
            + " -> ".join(
                step if isinstance(step, str)
                else step.get("name", "?")
                for step in component_steps
            )
        )

        try:
            generated_code = render_workflow(
                component_steps,
                target_knowledge,
                validated_plan["workflow_name"],
            )
        except RenderError as error:
            print(f"[ERROR] Component rendering failed: {error}")
            return

        all_passed, checks, error_message = validate_generated_code(
            generated_code,
            requested_tools,
            pattern,
            knowledge=validation_knowledge,
        )

        if not all_passed:
            print(
                "[ERROR] Deterministic component workflow failed validation."
            )
            print(f"      -> {error_message}")
            print(generated_code)
            return

        print(
            "[3/3] Component workflow rendered and validated deterministically."
        )

    else:
        pattern = resolve_implementation_pattern(proposed_steps)

        if pattern:
            print(
                "[2.5/3] Resolved HP2Net implementation pattern: "
                f"{pattern['apps']}\n"
            )
        else:
            print(
                "[2.5/3] No static pattern found; "
                "building dynamic execution specification.\n"
            )
            pattern = build_dynamic_pattern(
                proposed_steps,
                target_knowledge,
            )

        max_attempts = 3
        generated_code = None
        all_passed = False
        checks = {}
        error_message = ""

        try:
            generated_code = render_workflow(
                proposed_steps,
                target_knowledge,
                validated_plan["workflow_name"],
            )
        except RenderError as error:
            print(
                f"[3/3] Template rendering unavailable ({error}); "
                "falling back to the LLM."
            )

        if generated_code:
            all_passed, checks, error_message = validate_generated_code(
                generated_code,
                proposed_steps,
                pattern,
                knowledge=target_knowledge,
            )

            if not all_passed:
                print(
                    "[ERROR] Deterministic rendering failed validation."
                )
                print(f"      -> {error_message}")
                print(generated_code)
                return

            print(
                "[3/3] Code rendered deterministically from the knowledge base."
            )

        else:
            print(
                "[3/3] Running Agent 2 "
                "(Parsl Code Generator with self-correction)..."
            )

            for attempt in range(1, max_attempts + 1):
                print(
                    f"      -> Attempt {attempt} of {max_attempts}..."
                )

                spec = IMPLEMENTATION_SPEC

                if attempt > 1 and error_message:
                    spec = dict(IMPLEMENTATION_SPEC)
                    spec["rules"] = (
                        list(IMPLEMENTATION_SPEC["rules"])
                        + [
                            "PREVIOUS CODE FAILED VALIDATION: "
                            + error_message
                            + "\nPREVIOUS CODE:\n"
                            + generated_code
                            + "\nReturn the complete corrected function. "
                            "Change only what is needed to fix these problems "
                            "and keep everything else identical."
                        ]
                    )

                generated_code = run_agent2_test_generator(
                    validated_plan,
                    pattern,
                    spec,
                    load_apps_context(),
                )

                generated_code = strip_decorators(generated_code)

                all_passed, checks, error_message = (
                    validate_generated_code(
                        generated_code,
                        proposed_steps,
                        pattern,
                        knowledge=target_knowledge,
                    )
                )

                if all_passed:
                    print(
                        "      -> Code validation passed successfully!"
                    )
                    break

                print(
                    f"      -> Validation failed on attempt "
                    f"{attempt}: {error_message}"
                )
                print(generated_code)

    print("\nCode Validation Results:")

    for check_name, check_status in checks.items():
        print(f"  {check_name}: {check_status}")

    print()

    if not all_passed:
        print(
            "[ERROR] Code validation failed. Reason: "
            f"{error_message if error_message else 'Semantic checks failed.'}"
        )
        return

    if print_code:
        print("======================================================================")
        print("CODE GENERATED BY PHYLOFLOWAI:")
        print("======================================================================")
        print(generated_code)
        print("======================================================================")
        return

    if workspace:
        _create_preview(
            generated_code,
            validated_plan,
            checks,
            workspace,
            pattern=pattern,
        )
        return

    code_path, metadata_path = save_generated_workflow(
        generated_code,
        validated_plan,
        MODEL_NAME,
        checks,
        pattern,
    )

    print("Generated workflow saved successfully:")
    print(f"  Code: {code_path}")
    print(f"  Metadata: {metadata_path}")


def parse_arguments():
    parser = argparse.ArgumentParser(
        description=(
            "PhyloFlowAI: plan, validate, generate and execute "
            "workflows through a project adapter."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""asset commands:
  assets list [all|preview|generated]
  assets rename {preview|generated} OLD_NAME NEW_NAME
  assets sync preview NAME
  assets remove {preview|generated} NAME [--yes]
  assets restore {preview|generated} NAME
adapter commands:
  adapter validate [hp2net] [--suggestions] [--source-profile PROFILE]
source commands:
  sources ingest [--profile PROFILE] [--tool TOOL] [--no-web] [--force]
  sources list [--profile PROFILE]
  sources validate [--profile PROFILE]
plugin commands:
  plugins list [--json]
  plugins validate [PLUGIN_ID]
project rewrite command:
  project rewrite-existing [--prompt TEXT | --prompt-file FILE] [--profile ID]
project builder commands:
  project plan [--prompt TEXT | --prompt-file FILE] --input DIRECTORY [--contract-mode MODE]
  project generate BUILD_ID [--max-attempts N]
  project refine BUILD_ID [--instruction TEXT | --instruction-file FILE]
  project execute BUILD_ID [--container IMAGE] [--repair] [--max-attempts N]
  project status BUILD_ID
  project resume BUILD_ID

workflow execution:
  --execute
  --input ARTIFACT=FILE
""",
    )

    parser.add_argument(
        "--print-code",
        action="store_true",
        help="Print validated code without saving files.",
    )

    parser.add_argument(
        "--execute",
        action="store_true",
        help="Compile and execute the workflow through Parsl.",
    )

    parser.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="ARTIFACT=FILE",
        help=(
            "Physical file for an initial artifact. "
            "Can be supplied more than once."
        ),
    )

    parser.add_argument(
        "--adapter",
        choices=("hp2net",),
        default="hp2net",
        help="Project adapter to use. Currently HP2NET is supported.",
    )

    parser.add_argument(
        "--project",
        default=".",
        metavar="DIRECTORY",
        help="Project directory to analyze. Defaults to the current directory.",
    )

    preview_group = parser.add_mutually_exclusive_group()

    preview_group.add_argument(
        "--preview",
        metavar="PREVIEW_NAME",
        help="Reuse an existing named preview.",
    )

    preview_group.add_argument(
        "--new-preview",
        metavar="PREVIEW_NAME",
        help="Create a new named preview.",
    )

    parser.add_argument(
        "--preview-source",
        metavar="WORKFLOW_FILE",
        help=(
            f"Source for --new-preview. Defaults to "
            f"{WORKFLOW_SOURCE_PATH}."
        ),
    )

    parser.add_argument(
        "--integrate-generated",
        metavar="GENERATED_FILE",
        help=(
            "Revalidate and integrate saved generated code into a preview."
        ),
    )

    subparsers = parser.add_subparsers(
        dest="command"
    )

    assets_parser = subparsers.add_parser(
        "assets",
        aliases=["artifacts"],
        help=(
            "Manage previews and generated workflows without calling the LLM."
        ),
    )

    actions = assets_parser.add_subparsers(
        dest="artifact_action",
        required=True,
    )

    list_parser = actions.add_parser(
        "list",
        help="List active assets.",
    )

    list_parser.add_argument(
        "artifact_type",
        nargs="?",
        choices=("all", "preview", "generated"),
        default="all",
    )

    rename_parser = actions.add_parser(
        "rename",
        help="Rename an asset.",
    )

    rename_parser.add_argument(
        "artifact_type",
        choices=("preview", "generated"),
    )
    rename_parser.add_argument("old_name")
    rename_parser.add_argument("new_name")

    sync_parser = actions.add_parser(
        "sync",
        help="Accept validated manual preview changes.",
    )

    sync_parser.add_argument(
        "artifact_type",
        choices=("preview",),
    )
    sync_parser.add_argument("name")

    remove_parser = actions.add_parser(
        "remove",
        help="Move an asset to recoverable trash.",
    )

    remove_parser.add_argument(
        "artifact_type",
        choices=("preview", "generated"),
    )
    remove_parser.add_argument("name")
    remove_parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip confirmation.",
    )

    restore_parser = actions.add_parser(
        "restore",
        help="Restore an asset from trash.",
    )

    restore_parser.add_argument(
        "artifact_type",
        choices=("preview", "generated"),
    )
    restore_parser.add_argument("name")

    adapter_parser = subparsers.add_parser(
        "adapter",
        help="Validate a project adapter without calling the LLM.",
    )

    adapter_actions = adapter_parser.add_subparsers(
        dest="adapter_action",
        required=True,
    )

    validate_parser = adapter_actions.add_parser(
        "validate",
        help=(
            "Validate project files, knowledge contracts, apps, and patterns."
        ),
    )

    validate_parser.add_argument(
        "target_adapter",
        nargs="?",
        choices=("hp2net",),
        default="hp2net",
    )

    validate_parser.add_argument(
        "--suggestions",
        action="store_true",
        help=(
            "Analyze failed patterns using only relevant scientific "
            "sources and save candidate suggestions."
        ),
    )

    validate_parser.add_argument(
        "--source-profile",
        choices=("official", "user_only", "combined"),
        default="combined",
        help="Scientific source index used by suggestions.",
    )

    sources_parser = subparsers.add_parser(
        "sources",
        help="Ingest, list, and validate scientific document sources.",
    )

    source_actions = sources_parser.add_subparsers(
        dest="source_action",
        required=True,
    )

    ingest_parser = source_actions.add_parser(
        "ingest",
        help="Extract and index registered local or remote documents.",
    )

    ingest_parser.add_argument(
        "--profile",
        choices=("official", "user_only", "combined"),
        default="combined",
        help="Source profile to build. Defaults to combined.",
    )

    ingest_parser.add_argument(
        "--tool",
        help="Ingest only one registered tool.",
    )

    ingest_parser.add_argument(
        "--no-web",
        action="store_true",
        help="Do not download remote-only sources.",
    )

    ingest_parser.add_argument(
        "--force",
        action="store_true",
        help="Redownload and rebuild available sources.",
    )

    ingest_parser.add_argument(
        "--user-only",
        action="store_true",
        help="Build the index only from sources registered by the user.",
    )

    list_sources_parser = source_actions.add_parser(
        "list",
        help="List source ingestion results for one profile.",
    )

    list_sources_parser.add_argument(
        "--profile",
        choices=("official", "user_only", "combined"),
        default="combined",
    )

    validate_sources_parser = source_actions.add_parser(
        "validate",
        help="Validate one source profile and PDF support.",
    )

    validate_sources_parser.add_argument(
        "--profile",
        choices=("official", "user_only", "combined"),
        default="combined",
    )

    plugins_parser = subparsers.add_parser(
        "plugins", help="List and validate scientific plugins and execution backends."
    )
    plugin_actions = plugins_parser.add_subparsers(dest="plugin_action", required=True)
    list_plugins_parser = plugin_actions.add_parser(
        "list", help="List installed scientific, conversion, and execution plugins."
    )
    list_plugins_parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    validate_plugins_parser = plugin_actions.add_parser(
        "validate", help="Validate plugin manifests, types, and provenance."
    )
    validate_plugins_parser.add_argument("plugin_id", nargs="?", help="Validate only one plugin ID.")

    project_parser = subparsers.add_parser(
        "project",
        help="Plan and later generate a standalone workflow project.",
    )
    project_actions = project_parser.add_subparsers(dest="project_action", required=True)
    rewrite_project_parser = project_actions.add_parser(
        "rewrite-existing",
        help=(
            "Use the configured AI to map and rewrite an existing working workflow "
            "from a verified composition profile."
        ),
    )
    rewrite_project_parser.add_argument(
        "--source", default=".", help="Root of the existing working workflow."
    )
    rewrite_project_parser.add_argument(
        "--output", help="Optional output project directory."
    )
    rewrite_project_parser.add_argument(
        "--instruction", default="",
        help="Additional preservation or organization instruction for the AI.",
    )
    rewrite_prompt_group = rewrite_project_parser.add_mutually_exclusive_group()
    rewrite_prompt_group.add_argument(
        "--prompt",
        help="Natural-language description of the requested workflow composition.",
    )
    rewrite_prompt_group.add_argument(
        "--prompt-file",
        help="Read the workflow composition request from a UTF-8 file.",
    )
    rewrite_project_parser.add_argument(
        "--profile",
        help=(
            "Use a named verified composition profile. When omitted, the "
            "baseline is reused for a matching request and other prompts are "
            "planned dynamically from the indexed source workflow."
        ),
    )
    rewrite_project_parser.add_argument(
        "--input", help="Dataset used by the Docker smoke test."
    )
    rewrite_project_parser.add_argument(
        "--container", default="phyloflow-runtime:1.2",
        help="Docker image used to test the rewritten workflow.",
    )
    rewrite_project_parser.add_argument(
        "--repair-attempts", type=int, default=6,
        help="Maximum Docker executions with AI repair between failures.",
    )
    rewrite_project_parser.add_argument(
        "--timeout", type=int, default=1200,
        help="Timeout in seconds for each Docker execution.",
    )
    rewrite_project_parser.add_argument(
        "--no-test", action="store_true",
        help="Only rewrite files; skip Docker execution and automatic repair.",
    )
    rewrite_project_parser.add_argument(
        "--resume", help="Resume an existing rewrite ID without remapping completed files.",
    )
    rewrite_project_parser.add_argument(
        "--interactive", action="store_true",
        help=(
            "Ask for user guidance when a requested scientific interface "
            "cannot be found in the source project."
        ),
    )

    arguments = parser.parse_args()

    if arguments.command in ("assets", "artifacts"):
        if any((
            arguments.print_code,
            arguments.execute,
            arguments.input,
            arguments.preview,
            arguments.new_preview,
            arguments.preview_source,
            arguments.integrate_generated,
        )):
            parser.error(
                "Asset commands cannot be combined with workflow options."
            )
        return arguments
    if arguments.command == "project":
        if any((
            arguments.print_code,
            arguments.execute,
            arguments.input,
            arguments.preview,
            arguments.new_preview,
            arguments.preview_source,
            arguments.integrate_generated,
        )):
            parser.error(
                "Project builder commands cannot be combined with workflow options."
            )
        return arguments

    if arguments.command in ("adapter", "sources", "plugins"):
        if any((
            arguments.print_code,
            arguments.execute,
            arguments.input,
            arguments.preview,
            arguments.new_preview,
            arguments.preview_source,
            arguments.integrate_generated,
        )):
            parser.error(
                "Adapter commands cannot be combined with workflow options."
            )
        if (
            arguments.command == "sources"
            and arguments.source_action == "ingest"
            and arguments.user_only
            and arguments.profile != "combined"
        ):
            parser.error(
                "--user-only cannot be combined with --profile; "
                "use --profile user_only."
            )

        if (
            arguments.command == "adapter"
            and not arguments.suggestions
            and arguments.source_profile != "combined"
        ):
            parser.error(
                "--source-profile is only used together with --suggestions."
            )

        return arguments

    selected_preview = (
        arguments.preview or arguments.new_preview
    )

    if arguments.print_code and selected_preview:
        parser.error(
            "--print-code cannot be combined with preview options."
        )

    if arguments.integrate_generated and not selected_preview:
        parser.error(
            "--integrate-generated requires --preview or --new-preview."
        )

    if arguments.print_code and arguments.integrate_generated:
        parser.error(
            "--print-code cannot be combined with --integrate-generated."
        )

    if arguments.preview_source and not arguments.new_preview:
        parser.error(
            "--preview-source can only be used with --new-preview."
        )

    if arguments.execute and (
        arguments.print_code
        or selected_preview
        or arguments.integrate_generated
    ):
        parser.error(
            "--execute cannot be combined with code generation "
            "or preview options."
        )

    if arguments.input and not arguments.execute:
        parser.error(
            "--input can only be used together with --execute."
        )

    return arguments

def _run_rewrite_command(arguments):
    prompt = arguments.prompt or ""
    if arguments.prompt_file:
        prompt_path = Path(arguments.prompt_file).expanduser().resolve()
        if not prompt_path.is_file():
            raise ValueError(f"Rewrite prompt file not found: {prompt_path}")
        prompt = prompt_path.read_text(encoding="utf-8").strip()
        if not prompt:
            raise ValueError(f"Rewrite prompt file is empty: {prompt_path}")
    planning_guidance = ""
    while True:
        try:
            result = ExistingWorkflowRewriter().rewrite(
                arguments.source,
                instruction=arguments.instruction,
                prompt=prompt,
                profile_id=arguments.profile,
                output_root=arguments.output,
                execute=not arguments.no_test,
                input_path=arguments.input,
                image=arguments.container,
                repair_attempts=arguments.repair_attempts,
                timeout=arguments.timeout,
                resume_id=arguments.resume,
                planning_guidance=planning_guidance,
            )
            break
        except ScientificInterfaceGapError as error:
            if not arguments.interactive or not error.accepts_guidance:
                raise
            if not sys.stdin.isatty():
                raise ValueError(
                    "--interactive requires a terminal that can read user input."
                ) from error
            print(f"\n[NEEDS INPUT] {error}")
            print(
                "Identify the function, script, command, or source path that "
                "supplies the required input. "
                "If a transformation is needed, describe which output it uses "
                "and how it prepares that input. "
                "Press ENTER to stop safely."
            )
            try:
                answer = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if not answer:
                raise ValueError(
                    "Workflow rewrite stopped because the scientific interface "
                    "gap was not resolved."
                ) from error
            planning_guidance = (
                planning_guidance + "\n" + answer
            ).strip()
    print(f"Rewrite ID: {result.rewrite_id}")
    print(f"Rewritten project: {result.project_root}")
    print("Files: " + ", ".join(result.files))
    print(f"Internal mapping and AI records: {result.internal_root}")
    if result.smoke_result:
        print(
            f"Docker smoke test: PASSED (attempt {result.smoke_result.attempt})"
        )
        print(f"Execution record: {result.smoke_result.execution_root}")
    return True

def run():
    try:
        arguments = parse_arguments()

        project_path = Path(
            arguments.project
        ).resolve()

        if not project_path.is_dir():
            raise IntegrationError(
                f"Project directory not found: {project_path}"
            )
        os.chdir(project_path)
        if arguments.command in ("assets", "artifacts"):
            run_artifact_command(arguments)
            return 0
        if arguments.command == "sources":
            return 0 if run_source_command(arguments) else 1
        if arguments.command == "project":
            return 0 if _run_rewrite_command(arguments) else 1
        if arguments.command == "plugins":
            return 0 if run_plugin_command(arguments) else 1
        if arguments.command == "sources":
            return (
                0
                if run_source_command(arguments)
                else 1
            )
        if arguments.command == "adapter":
            validation_results = validate_adapter(
                ADAPTER,
                IMPLEMENTATION_PATTERNS,
                project_path,
            )
            passed = print_adapter_report(
                ADAPTER.name,
                validation_results,
            )
            if arguments.suggestions:
                knowledge = read_json_file(
                    ADAPTER.target_knowledge
                )
                report = generate_knowledge_suggestions(
                    ADAPTER.name,
                    validation_results,
                    knowledge,
                    source_profile=arguments.source_profile,
                )
                candidate_patch = build_candidate_knowledge_patch(
                    report,
                    knowledge,
                    ADAPTER.target_knowledge,
                    workflow_source=(
                        project_path / ADAPTER.workflow_source
                    ),
                )
                report["candidate_knowledge_patch"] = (
                    candidate_patch
                )
                print_knowledge_suggestions(report)
                print_candidate_knowledge_patch(
                    candidate_patch
                )
                suggestion_path = save_knowledge_suggestions(
                    report
                )
                print(
                    "\nComplete suggestion report saved to: "
                    f"{suggestion_path}"
                )
                print("Adapter knowledge: unchanged")
            return 0 if passed else 1
        main(
            print_code=arguments.print_code,
            preview_name=arguments.preview,
            new_preview_name=arguments.new_preview,
            preview_source=arguments.preview_source,
            integrate_generated=arguments.integrate_generated,
            execute=arguments.execute,
            input_files=arguments.input,
        )
        return 0
    except ArtifactError as error:
        print(f"[ASSET ERROR] {error}")
        return 1
    except IntegrationError as error:
        print(f"[INTEGRATION ERROR] {error}")
        return 1

    except (ValueError, OSError, json.JSONDecodeError, ScientificInterfaceGapError) as error:
        print(f"[ERROR] {error}")
        return 1
    except GenerationCancelled:
        print(
            "Execution cancelled. Existing builder checkpoints and validated files were preserved."
        )
        return 130
    except KeyboardInterrupt:
        print("\nExecution cancelled by the user.")
        return 130

if __name__ == "__main__":
    raise SystemExit(run())