from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import json
from pathlib import Path
import re

from .composition import CompositionProfile
from .scientific_interface import ScientificInterfaceGapError
from .tool_catalog import ToolCatalog
from .artifact_planner import ArtifactCompositionPlanner
from .execution_plan import attach_execution_plan
from .quartet_binding import bind_plan, covers_gap


@dataclass(frozen=True)
class PlannedComposition:
    profile: CompositionProfile
    prompt: str
    response: str


class DynamicCompositionPlanner:
    """Build and validate a composition contract from an indexed project."""

    def __init__(self, llm_generate):
        self.llm_generate = llm_generate

    def plan(
        self, request, project_index, baseline, max_attempts=3,
        scientific_interface_index=None, planning_guidance="",
    ):
        catalog = ToolCatalog()
        requested_tools = catalog.plain_request_tools(request)
        self._workload_axes(requested_tools)
        ordered_tools = catalog.explicit_tool_chain(request) or requested_tools
        if ordered_tools:
            artifact_planner = ArtifactCompositionPlanner(tools=catalog)
            artifact_planner.validate_inference_inputs(requested_tools)
            for producer, consumer in zip(ordered_tools, ordered_tools[1:]):
                artifact_planner.validate_artifact_connection(producer, consumer)
        base_prompt = self._prompt(
            request, project_index, baseline, scientific_interface_index,
            planning_guidance,
        )
        prompt = base_prompt
        last_error = None
        for attempt in range(1, max_attempts + 1):
            response = self.llm_generate(
                prompt,
                (
                    "Workflow rewrite: composition planning"
                    if attempt == 1 else
                    f"Workflow rewrite: composition planning (attempt {attempt})"
                ),
            )
            try:
                profile = self._parse(
                    response, project_index, baseline, request
                )
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                last_error = error
                prompt = (
                    base_prompt
                    + "\n\nYOUR PREVIOUS PLAN WAS REJECTED.\n"
                    + f"VALIDATION ERROR: {error}\n"
                    + "Return one corrected JSON object only.\n"
                    + "REJECTED RESPONSE:\n"
                    + str(response)[-4000:]
                )
                continue
            if scientific_interface_index is not None:
                observation = scientific_interface_index.observe_composition(
                    profile
                )
                if profile.project_contract.get("quartet_binding"):
                    dependencies = [
                        item for item in observation["dependencies"]
                        if not covers_gap(profile, item)
                    ]
                    observation = {
                        **observation, "dependencies": dependencies,
                        "structural_status": "complete" if all(
                            item["status"] == "observed"
                            for item in (*observation["steps"], *dependencies)
                        ) else "incomplete",
                    }
                if observation["structural_status"] != "complete":
                    artifact_plan = profile.project_contract.get("artifact_dag", {})
                    artifact_planner = ArtifactCompositionPlanner(tools=catalog)
                    observation = {
                        **observation,
                        "dependencies": [
                            {
                                **item,
                                "artifact_transformations": artifact_planner.transformations_between(
                                    item["producer_tool"],
                                    item["consumer_tool"],
                                    artifact_plan,
                                ),
                            } if item["status"] == "unresolved" else item
                            for item in observation["dependencies"]
                        ],
                    }
                    guidance = str(planning_guidance or "").strip()
                    provenance = "user_guided_generation"
                    if not guidance:
                        guidance = self._artifact_guidance_for_observation(observation)
                        provenance = "artifact_catalog_generation"
                    if not guidance:
                        raise ScientificInterfaceGapError(observation)
                    profile = self._apply_guided_gap_resolution(
                        profile, observation, guidance, provenance
                    )
            return PlannedComposition(profile, prompt, response)
        raise ValueError(
            f"Composition planning failed after {max_attempts} attempts. "
            f"Last error: {last_error}"
        )

    @staticmethod
    def _artifact_guidance_for_observation(observation):
        unresolved = [
            item for item in observation.get("dependencies", [])
            if item.get("status") == "unresolved"
        ]
        if not unresolved:
            return ""
        guidance = []
        for gap in unresolved:
            transformations = gap.get("artifact_transformations", [])
            if not transformations or any(
                not item.get("rewrite_contract") for item in transformations
            ):
                return ""
            for item in transformations:
                guidance.append(
                    f"Use registered transformation {item['plugin_id']}: "
                    f"{item.get('description', '')} Follow its rewrite contract "
                    "and validation rules exactly."
                )
        return "\n".join(guidance)

    @staticmethod
    def _apply_guided_gap_resolution(
        profile, observation, guidance,
        provenance="user_guided_generation",
    ):
        unresolved_steps = [
            item for item in observation.get("steps", [])
            if item.get("status") == "unresolved"
        ]
        if unresolved_steps:
            raise ScientificInterfaceGapError(observation)
        unresolved = [
            item for item in observation.get("dependencies", [])
            if item.get("status") == "unresolved"
        ]
        if not unresolved:
            return profile

        value = profile.to_dict()
        provider = value.get("role_default_sources", {}).get(
            "scientific_apps", "apps.py"
        )
        caller = value.get("role_default_sources", {}).get(
            "workflow_entrypoint", "parsl_workflow.py"
        )
        missing_files = sorted({provider, caller} - set(value.get("output_paths", [])))
        if missing_files:
            raise ScientificInterfaceGapError(
                observation,
                reason="the plan has no generated file for " + ", ".join(missing_files) + ".",
            )

        project = value.setdefault("project_contract", {})
        interfaces = project.setdefault("generated_interfaces", [])
        python_interfaces = project.setdefault(
            "python_reference_interfaces", []
        )
        module = Path(provider).stem
        reference = {"caller": caller, "provider": provider, "module": module}
        if reference not in python_interfaces:
            python_interfaces.append(reference)

        provider_contract = value.setdefault("file_contracts", {}).setdefault(
            provider, {}
        )
        caller_contract = value["file_contracts"].setdefault(caller, {})
        step_evidence = {
            item["id"]: item for item in observation.get("steps", [])
        }
        catalog = ToolCatalog()
        generated_names = []
        for gap in unresolved:
            producer_functions = step_evidence.get(
                gap["producer_step"], {}
            ).get("functions", [])
            consumer_functions = step_evidence.get(
                gap["consumer_step"], {}
            ).get("functions", [])
            if not producer_functions or not consumer_functions:
                raise ScientificInterfaceGapError(observation)
            producer = producer_functions[0]
            consumer = consumer_functions[0]
            base_name = "prepare_{}_for_{}".format(
                re.sub(r"[^a-z0-9]+", "_", gap["producer_tool"].casefold()).strip("_"),
                re.sub(r"[^a-z0-9]+", "_", gap["consumer_tool"].casefold()).strip("_"),
            )
            adapter = base_name
            counter = 2
            existing_names = {
                item.get("function") for item in interfaces
            } | set(generated_names)
            while adapter in existing_names:
                adapter = f"{base_name}_{counter}"
                counter += 1
            generated_names.append(adapter)
            transformations = gap.get("artifact_transformations")
            if transformations is None:
                transformations = ArtifactCompositionPlanner().transformations_between(
                    gap["producer_tool"], gap["consumer_tool"], project.get("artifact_dag", {})
                )
            consumer_contract = catalog.resolve(gap["consumer_tool"]) or {}
            interfaces.append({
                "function": adapter,
                "provider": provider,
                "caller": caller,
                "module": module,
                "producer_function": producer,
                "consumer_function": consumer,
                "producer_tool": gap["producer_tool"],
                "consumer_tool": gap["consumer_tool"],
                "artifact_input_app": consumer_contract.get("artifact_input_app"),
                "artifact_input_path_variable": consumer_contract.get("artifact_input_path_variable"),
                "guidance": str(guidance).strip(),
                "provenance": provenance,
                "validation": "required_before_execution",
                "source_contract": (
                    DynamicCompositionPlanner._transformation_source_contract(
                        transformations
                    )
                ),
                "artifact_transformations": transformations,
            })

        required_provider = set(provider_contract.get("required_functions", []))
        required_provider.update(generated_names)
        required_provider.update(
            item["producer_function"] for item in interfaces
        )
        required_provider.update(
            item["consumer_function"] for item in interfaces
        )
        provider_contract["required_functions"] = sorted(required_provider)
        preserve = set(provider_contract.get("preserve", []))
        preserve.update(required_provider)
        provider_contract["preserve"] = sorted(preserve)
        for field in ("forbidden_functions", "remove"):
            if field in provider_contract:
                provider_contract[field] = [
                    name for name in provider_contract[field]
                    if name not in required_provider
                ]
        decorators = provider_contract.setdefault(
            "required_function_decorators", {}
        )
        for name in generated_names:
            decorators[name] = ["parsl.python_app"]

        required_calls = caller_contract.setdefault("required_module_calls", {})
        allowed_calls = caller_contract.setdefault("allowed_module_calls", {})
        required = set(required_calls.get(module, []))
        allowed = set(allowed_calls.get(module, []))
        for item in interfaces:
            required.update((
                item["producer_function"], item["function"],
                item["consumer_function"],
            ))
        allowed.update(required)
        required_calls[module] = sorted(required)
        allowed_calls[module] = sorted(allowed)

        contract_json = json.dumps(
            interfaces, ensure_ascii=False, separators=(",", ":")
        )
        provider_contract["generation_directive"] = (
            provider_contract.get("generation_directive", "")
            + "\nGENERATED SCIENTIFIC INTERFACE CONTRACT:\n"
            + contract_json
            + "\nEnsure the declared transformation interfaces are available. "
            "Interfaces with provenance artifact_catalog_generation are "
            "synthesized and injected in a separate focused generation step; "
            "do not invent or duplicate their implementation in this file. "
            "Interfaces whose artifact transformation declares source_template "
            "are materialized deterministically after generation; do not invent "
            "or duplicate their implementation. For interfaces without a "
            "template, implement the guidance using only installed libraries and "
            "existing project interfaces. Such implementations must be Parsl "
            "python_app functions, validate real inputs and outputs, preserve "
            "taxon identifiers, fail on malformed or empty data, and contain no "
            "placeholder or fabricated success path."
        ).strip()
        caller_contract["generation_directive"] = (
            caller_contract.get("generation_directive", "")
            + "\nGENERATED SCIENTIFIC INTERFACE ORCHESTRATION:\n"
            + contract_json
            + "\nCall each generated interface after its producer and pass its "
            "future through inputs=. Call the declared consumer only after the "
            "generated interface, also through inputs=."
        ).strip()
        project.setdefault("diagnostic_rules", []).insert(0, {
            "markers": [
                item["function"] for item in interfaces
            ] + ["mrbayesmissingdata", "no tree found"],
            "affected_files": [provider, caller],
            "summary": "generated scientific interface runtime failure",
            "category": "generated_scientific_interface",
        })
        attach_execution_plan(value, catalog)
        return CompositionProfile.from_dict(value)

    @classmethod
    def bind_profile_execution(cls, profile):
        """Attach an execution plan to a registered profile's existing contract."""
        value = profile.to_dict()
        cls._apply_artifact_plan(value)
        attach_execution_plan(value, ToolCatalog())
        if "execution_plan" not in value["project_contract"]:
            return profile
        return CompositionProfile.from_dict(value)

    @classmethod
    def refresh(cls, profile, project_index, baseline):
        """Re-derive deterministic contracts for a saved dynamic plan."""
        if profile.project_contract.get("generated_interfaces"):
            # The saved contract contains explicitly user-guided definitions
            # that are intentionally absent from the immutable source index.
            # Preserve those definitions, but still apply catalog safety rules
            # added after the checkpoint was created.
            value = profile.to_dict()
            catalog = ToolCatalog()
            value["excluded_tools"] = cls._complete_exclusions(value, catalog)
            cls._apply_artifact_plan(value)
            if project_index is not None:
                cls._add_interface_call_contracts(value, project_index)
            cls._enrich_generated_interfaces(value, catalog)
            cls._apply_generated_interface_contracts(value)
            cls._prune_competing_artifact_producers(value, catalog)
            cls._apply_reachable_tool_contracts(value, catalog)
            bind_plan(value, project_index)
            if project_index is not None:
                cls._add_local_import_contracts(value, project_index)
                cls._retain_local_decorator_dependencies(value, project_index)
            value["runtime_contract"] = cls._runtime_contract(
                value, baseline, catalog
            )
            attach_execution_plan(value, catalog)
            return CompositionProfile.from_dict(value)
        value = profile.to_dict()
        catalog = ToolCatalog()
        cls._apply_tool_contracts(value, catalog)
        value["excluded_tools"] = cls._complete_exclusions(value, catalog)
        value["project_contract"] = cls._project_contract(
            value, baseline, catalog, project_index
        )
        cls._apply_artifact_plan(value)
        cls._add_interface_call_contracts(value, project_index)
        cls._prune_competing_artifact_producers(value, catalog)
        cls._apply_reachable_tool_contracts(value, catalog)
        bind_plan(value, project_index)
        cls._add_local_import_contracts(value, project_index)
        cls._retain_local_decorator_dependencies(value, project_index)
        cls._add_definition_contracts(value, project_index)
        value["input_contract"] = dict(profile.input_contract)
        value["runtime_contract"] = cls._runtime_contract(
            value, baseline, catalog
        )
        value["runtime_target"] = profile.runtime_target or baseline.runtime_target
        attach_execution_plan(value, catalog)
        refreshed = CompositionProfile.from_dict(value)
        cls._validate_against_index(refreshed, project_index)
        cls._validate_tools_implemented(refreshed, project_index, catalog)
        return refreshed

    @staticmethod
    def _prompt(
        request, project_index, baseline, scientific_interface_index=None,
        planning_guidance="",
    ):
        catalog = ToolCatalog()
        schema = {
            "id": "lowercase_composition_id",
            "display_name": "human readable composition",
            "description": "scientific purpose",
            "steps": [{
                "id": "stable_step_id",
                "tool": "tool name",
                "role": "scientific role",
                "depends_on": ["prior_step_id"],
            }],
            "required_roles": ["roles needed by mapped files"],
            "role_default_sources": {"role": "indexed/source/path"},
            "output_paths": ["indexed/source/path"],
            "obsolete_output_paths": ["indexed/source/path to remove"],
            "excluded_tools": {"tool": ["aliases"]},
            "file_contracts": {
                "indexed/source/path": {
                    "required_functions": ["definitions that exist in sources"],
                    "forbidden_functions": ["unselected definitions"],
                    "include_sources": ["indexed/helper/path"],
                    "preserve": ["behavior"],
                    "remove": ["unselected behavior"],
                    "required_interfaces": ["cross-file interface"],
                    "generation_directive": "file-specific rewrite instruction",
                }
            },
            "workload_suffix": "methods after @ in work.config",
        }
        compact_index = {
            "files": [
                {
                    "path": item.path,
                    "language": item.language,
                    "definitions": list(item.definitions),
                    "decorators": list(item.decorators),
                    "imports": list(item.imports),
                    "imported_symbols": {
                        module: list(names)
                        for module, names in (item.imported_symbols or {}).items()
                    },
                    "calls": list(item.calls),
                }
                for item in project_index.files
            ],
            "skipped": list(project_index.skipped),
        }
        scientific_context = (
            scientific_interface_index.to_planner_dict()
            if scientific_interface_index is not None
            else {
                "evidence_kind": "unavailable",
                "authority": "consultative_only",
                "functions": [],
                "edges": [],
            }
        )
        guidance = str(planning_guidance or "").strip()
        guidance_section = (
            "\n\nUSER GUIDANCE FOR A PREVIOUS INTERFACE GAP:\n"
            + guidance
            + "\nTreat this as a pointer to existing source evidence, not as "
            "proof of compatibility. Select only implementations and paths "
            "that exist in the supplied indexes."
            if guidance else ""
        )
        return (
            "Plan a focused rewrite composition from an existing phylogenetic "
            "workflow. Return one JSON object only; do not return source code. "
            "Select only files and Python definitions present in PROJECT INDEX. "
            "Keep shared configuration, Parsl infrastructure, entrypoint, and "
            "support files needed by the selected scientific steps. Dependencies "
            "must refer to earlier declared step IDs and represent scientific data "
            "flow. Use separate branches when the request explicitly asks for "
            "independent outputs. Do not invent tools, files, "
            "functions, or executables. The verified profile is an architectural "
            "example, not a mandatory tool selection. Omit project_contract, "
            "input_contract, and runtime_contract; deterministic code will derive "
            "them from the selected files and verified runtime. Put only tools "
            "explicitly named in USER REQUEST in steps. Catalog entries marked "
            "implicit_auxiliary are internal implementation dependencies; do not "
            "promote them to steps unless the user explicitly named them. The "
            "SCIENTIFIC "
            "INTERFACE INDEX is observational and consultative only: use it to "
            "locate existing paths, but never treat an observed edge or filename "
            "suffix as proof of scientific format compatibility. Do not invent a "
            "missing edge.\n\n"
            f"USER REQUEST:\n{request.strip()}\n\n"
            + guidance_section
            + ("\n\n" if guidance_section else "")
            + "REQUIRED RESPONSE SHAPE:\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            + "\n\nPROJECT INDEX:\n"
            + json.dumps(compact_index, ensure_ascii=False, separators=(",", ":"))
            + "\n\nTOOL RUNTIME CATALOG:\n"
            + json.dumps(catalog.to_prompt_dict(), ensure_ascii=False, separators=(",", ":"))
            + "\n\nSCIENTIFIC INTERFACE INDEX:\n"
            + json.dumps(scientific_context, ensure_ascii=False, separators=(",", ":"))
            + "\n\nVERIFIED ARCHITECTURAL EXAMPLE:\n"
            + json.dumps(baseline.to_dict(), ensure_ascii=False, separators=(",", ":"))
        )

    @classmethod
    def _parse(cls, response, project_index, baseline, request=""):
        text = cls._strip_fence(response)
        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"Dynamic composition plan is not valid JSON: {error}"
            ) from error
        if not isinstance(value, dict):
            raise ValueError("Dynamic composition plan must be one JSON object.")
        profile_id = str(value.get("id", "")).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", profile_id):
            raise ValueError(f"Dynamic composition has invalid ID: {profile_id!r}")
        value["id"] = profile_id
        value.setdefault("display_name", profile_id.replace("_", " ").title())
        value.setdefault("description", "Dynamically planned workflow composition")
        value.setdefault("excluded_tools", {})
        value.setdefault("obsolete_output_paths", [])
        value.setdefault("file_contracts", {})
        catalog = ToolCatalog()
        cls._demote_implicit_auxiliary_steps(value, request, catalog)
        cls._validate_request_alignment(
            request, (step["tool"] for step in value.get("steps", [])), catalog
        )
        cls._apply_tool_contracts(value, catalog)
        value["excluded_tools"] = cls._complete_exclusions(value, catalog)
        value["project_contract"] = cls._project_contract(
            value, baseline, catalog, project_index
        )
        cls._apply_artifact_plan(value)
        cls._add_interface_call_contracts(value, project_index)
        cls._prune_competing_artifact_producers(value, catalog)
        cls._apply_reachable_tool_contracts(value, catalog)
        bind_plan(value, project_index)
        cls._add_local_import_contracts(value, project_index)
        cls._retain_local_decorator_dependencies(value, project_index)
        cls._add_definition_contracts(value, project_index)
        value["input_contract"] = dict(baseline.input_contract)
        value["runtime_contract"] = cls._runtime_contract(value, baseline, catalog)
        value["runtime_target"] = baseline.runtime_target
        attach_execution_plan(value, catalog)
        profile = CompositionProfile.from_dict(value)
        cls._validate_against_index(profile, project_index)
        cls._validate_tools_implemented(profile, project_index, catalog)
        return profile

    @staticmethod
    def _demote_implicit_auxiliary_steps(value, request, catalog=None):
        """Keep unrequested implementation helpers out of public steps."""
        catalog = catalog or ToolCatalog()
        steps = list(value.get("steps", []))
        removed = {}
        kept = []
        for step in steps:
            contract = catalog.resolve(step.get("tool", ""))
            if (
                contract
                and contract.get("implicit_auxiliary")
                and not catalog.request_names(contract["id"], request)
            ):
                removed[str(step.get("id", ""))] = list(
                    step.get("depends_on", [])
                )
            else:
                kept.append(dict(step))
        if not removed:
            return

        def expand(dependency, active=None):
            if dependency not in removed:
                return [dependency]
            active = set(active or ())
            if dependency in active:
                raise ValueError(
                    "Auxiliary composition steps contain a dependency cycle: "
                    + dependency
                )
            active.add(dependency)
            result = []
            for parent in removed[dependency]:
                for resolved in expand(parent, active):
                    if resolved not in result:
                        result.append(resolved)
            return result

        for step in kept:
            dependencies = []
            for dependency in step.get("depends_on", []):
                for resolved in expand(str(dependency)):
                    if resolved not in dependencies:
                        dependencies.append(resolved)
            step["depends_on"] = dependencies
        value["steps"] = kept
        value["implicit_auxiliary_steps"] = sorted(removed)

    @staticmethod
    def _apply_artifact_plan(value):
        plan = ArtifactCompositionPlanner().plan(value.get("steps", []))
        value.setdefault("project_contract", {})["artifact_dag"] = plan

    @staticmethod
    def _enrich_generated_interfaces(value, catalog=None):
        catalog = catalog or ToolCatalog()
        project = value.setdefault("project_contract", {})
        interfaces = project.get("generated_interfaces", [])
        for interface in interfaces:
            transformations = (
                ArtifactCompositionPlanner().transformations_between(
                    interface.get("producer_tool", ""),
                    interface.get("consumer_tool", ""),
                    project.get("artifact_dag", {}),
                )
            )
            interface["artifact_transformations"] = transformations
            consumer = catalog.resolve(interface.get("consumer_tool", "")) or {}
            if consumer.get("artifact_input_app"):
                interface["artifact_input_app"] = consumer["artifact_input_app"]
                interface["artifact_input_path_variable"] = consumer.get(
                    "artifact_input_path_variable"
                )
            source_contract = (
                DynamicCompositionPlanner._transformation_source_contract(
                    transformations
                )
            )
            if source_contract:
                interface["source_contract"] = source_contract
        if interfaces:
            provider = interfaces[0].get("provider", "apps.py")
            caller = interfaces[0].get("caller", "parsl_workflow.py")
            rules = project.setdefault("diagnostic_rules", [])
            if not any(
                rule.get("category") == "generated_scientific_interface"
                for rule in rules
            ):
                rules.insert(0, {
                    "markers": [
                        item.get("function", "") for item in interfaces
                    ] + ["mrbayesmissingdata", "no tree found"],
                    "affected_files": [provider, caller],
                    "summary": "generated scientific interface runtime failure",
                    "category": "generated_scientific_interface",
                })

    @staticmethod
    def _apply_generated_interface_contracts(value):
        project = value.setdefault("project_contract", {})
        interfaces = project.get("generated_interfaces", [])
        contracts = value.setdefault("file_contracts", {})
        references = project.setdefault("python_reference_interfaces", [])
        for interface in interfaces:
            provider = interface.get("provider", "apps.py")
            caller = interface.get("caller", "parsl_workflow.py")
            module = interface.get("module", Path(provider).stem)
            function = interface.get("function")
            producer = interface.get("producer_function")
            consumer = interface.get("consumer_function")
            names = {name for name in (function, producer, consumer) if name}
            if not names:
                continue
            reference = {
                "caller": caller, "provider": provider, "module": module,
            }
            if reference not in references:
                references.append(reference)
            provider_contract = contracts.setdefault(provider, {})
            for field in ("required_functions", "preserve"):
                entries = set(provider_contract.get(field, []))
                entries.update(names)
                provider_contract[field] = sorted(entries)
            for field in ("forbidden_functions", "remove"):
                if field in provider_contract:
                    provider_contract[field] = [
                        name for name in provider_contract[field]
                        if name not in names
                    ]
            if function:
                decorators = provider_contract.setdefault(
                    "required_function_decorators", {}
                )
                decorators[function] = ["parsl.python_app"]
            caller_contract = contracts.setdefault(caller, {})
            for field in ("required_module_calls", "allowed_module_calls"):
                module_calls = caller_contract.setdefault(field, {})
                entries = set(module_calls.get(module, []))
                entries.update(names)
                module_calls[module] = sorted(entries)

    @staticmethod
    def _transformation_source_contract(transformations):
        contracts = [
            item.get("rewrite_contract", {}) for item in transformations
            if item.get("rewrite_contract")
        ]
        if not contracts:
            return {}
        result = {
            "description": " ".join(
                item.get("description", "") for item in contracts
                if item.get("description")
            )
        }
        for field in (
            "required_source_patterns", "required_source_patterns_all",
            "required_calls", "forbidden_source_patterns",
        ):
            result[field] = sorted({
                pattern for item in contracts for pattern in item.get(field, [])
            })
        examples = [
            example for item in contracts for example in item.get("regex_examples", [])
        ]
        if examples:
            result["regex_examples"] = examples
        return result

    @staticmethod
    def _add_interface_call_contracts(value, project_index):
        file_contracts = value.get("file_contracts", {})
        project_contract = value.get("project_contract", {})
        indexed = {item.path: item for item in project_index.files}
        catalog = ToolCatalog()
        for interface in project_contract.get("python_reference_interfaces", []):
            caller = interface.get("caller")
            provider = interface.get("provider")
            module = interface.get("module")
            if not caller or not provider or not module:
                continue
            provider_contract = file_contracts.setdefault(provider, {})
            previous_required = set(
                provider_contract.get("required_functions", [])
            )
            # The source call graph, rather than the model's proposed list,
            # is authoritative. This prevents unreachable apps from being
            # inserted into an otherwise valid orchestration.
            allowed = set()
            caller_contract = file_contracts.setdefault(caller, {})
            caller_item = indexed.get(caller)
            definition_calls = (
                caller_item.definition_calls if caller_item else {}
            ) or {}
            definitions = set(definition_calls)
            roots = {
                name for name in caller_contract.get("preserve", [])
                if name in definitions
            }
            roots.update(
                name for name in caller_contract.get("required_functions", [])
                if name in definitions
            )
            specific_roots = {
                name for name in roots
                if name not in {"main", "prepare_to_run"}
            }
            artifact_plan = project_contract.get("artifact_dag", {})
            selected_contracts = catalog.selected(value.get("steps", []))
            native_dispatch = False
            if module == "apps":
                axis_labels = {}
                for selected_contract in selected_contracts:
                    workload = selected_contract.get("workload", {})
                    axis = workload.get("axis")
                    if axis in {"tree", "network"}:
                        axis_labels[axis] = {
                            re.sub(
                                r"[^a-z0-9]+", "", str(label).casefold()
                            )
                            for label in (
                                selected_contract.get("id", ""),
                                selected_contract.get("name", ""),
                                workload.get("value", ""),
                                *selected_contract.get("aliases", []),
                            )
                            if str(label).strip()
                        }
                if {"tree", "network"} <= set(axis_labels):
                    dispatched = (
                        set(definition_calls.get("main", ())) & definitions
                    ) - {"main", "prepare_to_run"}
                    native_dispatch = len(dispatched) > 1
                    orchestration_candidates = []
                    for name in definitions:
                        normalized_name = re.sub(
                            r"[^a-z0-9]+", "", name.casefold()
                        )
                        if all(
                            any(label in normalized_name for label in labels)
                            for labels in axis_labels.values()
                        ):
                            orchestration_candidates.append(name)
                    if native_dispatch:
                        rejected = dispatched - set(orchestration_candidates)
                        specific_roots -= rejected
                        for field in ("required_functions", "preserve"):
                            caller_contract[field] = [
                                name for name in caller_contract.get(field, [])
                                if name not in rejected
                            ]
                        caller_contract["forbidden_functions"] = sorted(
                            set(caller_contract.get("forbidden_functions", [])) | rejected
                        )
                    if len(orchestration_candidates) == 1 and not specific_roots:
                        selected_root = orchestration_candidates[0]
                        specific_roots.add(selected_root)
                        required_roots = set(
                            caller_contract.get("required_functions", [])
                        )
                        required_roots.add(selected_root)
                        caller_contract["required_functions"] = sorted(
                            required_roots
                        )
                        preserved_roots = set(
                            caller_contract.get("preserve", [])
                        )
                        preserved_roots.add(selected_root)
                        caller_contract["preserve"] = sorted(preserved_roots)
            artifact_orchestration = native_dispatch and not specific_roots
            if artifact_orchestration:
                # The dispatcher has no matching source branch. Only the
                # selected capabilities and shared preparation provide calls.
                provider_item = indexed.get(provider)
                available = set(provider_item.definitions) if provider_item else set()
                if artifact_plan.get("status") == "complete":
                    planned_calls = {
                        name for step in artifact_plan.get("steps", [])
                        for name in step.get("source_calls", [])
                    }
                else:
                    planned_calls = {
                        name for tool in selected_contracts
                        for name in (*tool.get("functions", []), *tool.get("workflow_functions", []))
                    }
                allowed.update(planned_calls & available)
                unrelated = {
                    name for name in available if catalog.owners_for_function(name)
                } - allowed
                provider_contract["forbidden_functions"] = sorted(
                    set(provider_contract.get("forbidden_functions", [])) | unrelated
                )
            if specific_roots or artifact_orchestration:
                main_calls = set(definition_calls.get("main", ()))
                if "prepare_to_run" in main_calls:
                    roots.add("prepare_to_run")
                # Legacy main() dispatches every supported composition. Once a
                # focused orchestration function is selected, traversing main
                # would pull apps from unrelated branches back into the
                # contract. Keep shared preparation, but use only the selected
                # orchestration roots for scientific call discovery.
                roots = specific_roots | ({"prepare_to_run"} & roots)
                if module == "apps" and "prepare_to_run" in roots:
                    for field in ("preserve", "required_functions"):
                        entries = set(caller_contract.get(field, []))
                        caller_contract[field] = sorted(entries | {"prepare_to_run"})
                    if "remove" in caller_contract:
                        caller_contract["remove"] = [
                            name for name in caller_contract["remove"]
                            if name != "prepare_to_run"
                        ]
                if module != "apps":
                    # Keep direct infrastructure calls from main without
                    # walking into the other scientific branches it dispatches.
                    prefix = f"{module}."
                    allowed.update(
                        call[len(prefix):].split(".", 1)[0]
                        for call in main_calls if call.startswith(prefix)
                    )
            if not roots and not artifact_orchestration:
                raise ValueError(
                    f"Composition preserves no function in {caller}; the call "
                    f"graph cannot decide which {provider} definitions are needed."
                )
            pending = list(roots)
            visited = set()
            while pending:
                function = pending.pop()
                if function in visited:
                    continue
                visited.add(function)
                for call in definition_calls.get(function, ()):
                    prefix = f"{module}."
                    if call.startswith(prefix):
                        allowed.add(call[len(prefix):].split(".", 1)[0])
                    elif call in definitions and call not in visited:
                        pending.append(call)
            if module == "apps" and artifact_plan.get("status") == "complete":
                provider_item = indexed.get(provider)
                available = set(provider_item.definitions) if provider_item else set()
                # Explicit source stages can replace part of a native route.
                # Their helpers still belong to the selected composition.
                allowed.update(
                    name for step in artifact_plan.get("steps", [])
                    if step.get("kind") == "source_workflow" and not step.get("implicit")
                    for name in step.get("source_calls", []) if name in available
                )
            excluded_labels = {
                re.sub(r"[^a-z0-9]+", "", str(label).casefold())
                for tool, aliases in value.get("excluded_tools", {}).items()
                for label in (tool, *aliases)
            }
            excluded_labels.discard("")
            excluded_calls = {
                name for name in allowed
                if any(
                    label in re.sub(r"[^a-z0-9]+", "", name.casefold())
                    for label in excluded_labels
                )
            }
            if module == "apps" and excluded_calls:
                # Calls reachable from the selected orchestration function are
                # stronger evidence than exclusions proposed by the model.
                # This preserves scientifically required intermediate stages
                # such as MBSUM/BUCKy/QMC in the MrBayes -> SNaQ path.
                reachable_labels = {
                    re.sub(r"[^a-z0-9]+", "", name.casefold())
                    for name in allowed
                }
                value["excluded_tools"] = {
                    tool: aliases
                    for tool, aliases in value.get("excluded_tools", {}).items()
                    if not ({
                        re.sub(r"[^a-z0-9]+", "", str(label).casefold())
                        for label in (tool, *aliases)
                    } & reachable_labels)
                }
                excluded_calls = set()
            provider_contract["required_functions"] = sorted(allowed)
            removed = previous_required - allowed
            for field in ("forbidden_functions", "remove"):
                if field in provider_contract:
                    provider_contract[field] = [
                        name for name in provider_contract[field]
                        if name not in allowed
                    ]
            forbidden = provider_contract.setdefault("forbidden_functions", [])
            forbidden.extend(
                name for name in sorted(removed) if name not in forbidden
            )
            forbidden.extend(
                name for name in sorted(excluded_calls) if name not in forbidden
            )
            preserved = provider_contract.setdefault("preserve", [])
            preserved[:] = [
                name for name in preserved
                if name not in removed
            ]
            for name in sorted(allowed):
                if name not in preserved:
                    preserved.append(name)
            calls = caller_contract.setdefault("allowed_module_calls", {})
            calls[str(module)] = sorted(allowed)
            required_calls = caller_contract.setdefault(
                "required_module_calls", {}
            )
            required_calls[str(module)] = sorted(allowed)

    @staticmethod
    def _prune_competing_artifact_producers(value, catalog=None):
        """Remove reachable helpers that compete with a selected producer.

        Legacy orchestration functions can contain a complete alternative
        route. Reachability is sufficient to retain ordinary intermediates,
        but not a second producer for an artifact already assigned to an
        explicitly selected tool (for example Quartet MaxCut and ASTRAL both
        producing the initial species tree).
        """
        catalog = catalog or ToolCatalog()
        selected = catalog.selected(value.get("steps", []))
        selected_ids = {item["id"] for item in selected}
        selected_artifacts = {
            artifact
            for item in selected
            for artifact in item.get("produces", [])
        }
        if not selected_artifacts:
            return

        competing = {}
        for tool_id, contract in catalog.to_prompt_dict().get("tools", {}).items():
            if tool_id in selected_ids:
                continue
            overlap = selected_artifacts & set(contract.get("produces", []))
            if overlap:
                for function in contract.get("functions", []):
                    competing[function] = (tool_id, contract, overlap)
        if not competing:
            return

        file_contracts = value.get("file_contracts", {})
        removed = set()
        for contract in file_contracts.values():
            for field in ("required_module_calls", "allowed_module_calls"):
                module_calls = contract.get(field, {})
                for module, functions in list(module_calls.items()):
                    kept = [name for name in functions if name not in competing]
                    removed.update(set(functions) - set(kept))
                    module_calls[module] = kept

        if not removed:
            return

        provider_path = value.get("role_default_sources", {}).get(
            "scientific_apps", "apps.py"
        )
        provider_contract = file_contracts.get(provider_path, {})
        for contract in (provider_contract,):
            for field in ("required_functions", "preserve"):
                if field in contract:
                    contract[field] = [
                        name for name in contract[field] if name not in removed
                    ]
            for field in ("forbidden_functions", "remove"):
                entries = contract.setdefault(field, [])
                entries.extend(
                    name for name in sorted(removed) if name not in entries
                )

        # Model-facing prose is part of the contract too. Leaving an obsolete
        # function in a directive would contradict the structured call lists.
        for contract in file_contracts.values():
            if "required_interfaces" in contract:
                contract["required_interfaces"] = [
                    DynamicCompositionPlanner._remove_names_from_directive(
                        text, removed
                    )
                    for text in contract["required_interfaces"]
                ]
            if "generation_directive" in contract:
                contract["generation_directive"] = (
                    DynamicCompositionPlanner._remove_names_from_directive(
                        contract["generation_directive"], removed
                    )
                )

        exclusions = value.setdefault("excluded_tools", {})
        conflicts = []
        for function in sorted(removed):
            tool_id, contract, artifacts = competing[function]
            exclusions.setdefault(tool_id, list(contract.get("aliases", [])))
            conflicts.append(
                f"{function} ({tool_id}: {', '.join(sorted(artifacts))})"
            )
        project = value.setdefault("project_contract", {})
        project["pruned_competing_producers"] = conflicts

    @staticmethod
    def _remove_names_from_directive(text, names):
        value = str(text)
        for name in sorted(names, key=len, reverse=True):
            value = re.sub(
                rf"(?:\b[A-Za-z_]\w*\.)?\b{re.escape(name)}\b", "", value
            )
        value = re.sub(r"(?:,\s*){2,}", ", ", value)
        value = re.sub(r"\s+,", ",", value)
        value = re.sub(r"\(\s*\)", "", value)
        value = re.sub(r"[ \t]{2,}", " ", value)
        return value

    @staticmethod
    def _apply_reachable_tool_contracts(value, catalog=None):
        """Retain runtime contracts for reachable auxiliary applications."""
        catalog = catalog or ToolCatalog()
        provider_path = value.get("role_default_sources", {}).get(
            "scientific_apps", "apps.py"
        )
        provider = value.get("file_contracts", {}).get(provider_path, {})
        required = set(provider.get("required_functions", []))
        selected_ids = {
            item["id"] for item in catalog.selected(value.get("steps", []))
        }
        auxiliary = set()
        selected_contracts = catalog.selected(value.get("steps", []))
        sections = {
            section
            for item in selected_contracts
            for section in item.get("config_sections", [])
        }
        config_attributes = {
            attribute
            for item in selected_contracts
            for attribute in item.get("config_attributes", [])
        }
        for function in required:
            for owner in catalog.owners_for_function(function):
                sections.update(owner.get("config_sections", []))
                config_attributes.update(owner.get("config_attributes", []))
                if owner["id"] not in selected_ids:
                    auxiliary.add(owner["id"])
        value["catalog_auxiliary_tools"] = sorted(auxiliary)
        value["catalog_required_sections"] = sorted(sections)
        project = value.setdefault("project_contract", {})
        project["auxiliary_tools"] = sorted(auxiliary)
        DynamicCompositionPlanner._bind_source_quartet_route(
            project, required, selected_ids
        )
        if "config/default.ini" in set(value.get("output_paths", [])):
            project["required_config_sections"] = sorted(sections)
        loader_path = value.get("role_default_sources", {}).get(
            "configuration_loader", "bioconfig.py"
        )
        if loader_path in set(value.get("output_paths", [])) and selected_contracts:
            loader = value.setdefault("file_contracts", {}).setdefault(
                loader_path, {}
            )
            loader["required_config_attributes"] = sorted(config_attributes)
            inactive = catalog.to_prompt_dict()["tools"].values()
            loader["inactive_config_attributes"] = sorted({
                name for tool in inactive
                if not (set(tool.get("config_sections", [])) & sections)
                for name in tool.get("config_attributes", [])
            } - config_attributes)
            loader["excluded_config_sections"] = sorted({
                name for tool in inactive for name in tool.get("config_sections", [])
            } - sections)
            directive = (
                "REQUIRED BIOCONFIG RUNTIME ATTRIBUTES:\n"
                "BioConfig must declare every attribute below, and "
                "ConfigFactory.build_config() must initialize and pass every "
                "one when constructing BioConfig:\n- "
                + "\n- ".join(sorted(config_attributes))
            )
            existing = str(loader.get("generation_directive", "")).strip()
            if config_attributes and directive not in existing:
                loader["generation_directive"] = (
                    existing + "\n" + directive
                ).strip()

    @staticmethod
    def _bind_source_quartet_route(project, required, selected_ids):
        """Represent the quartet producer implemented by the retained apps."""
        plan = project.get("artifact_dag", {})
        steps = plan.get("steps", [])
        source_calls = ["mbsum", "setup_bucky_data", "bucky", "setup_bucky_output"]
        if not (
            {"mrbayes", "astral", "snaq"} <= selected_ids
            and set(source_calls) <= required
        ):
            return
        for index, step in enumerate(steps):
            if step["plugin_id"] != "quartet_cf" or not step["implicit"]:
                continue
            steps[index] = {
                **step,
                "id": step["id"].removesuffix("quartet_cf") + "bucky",
                "plugin_id": "bucky",
                "kind": "source_workflow",
                "consumes": ["posterior_tree_samples"],
                "entrypoint": "setup_bucky_output",
                "source_calls": source_calls,
                "parsl_edges": [
                    ["mrbayes", "mbsum"],
                    ["mbsum", "setup_bucky_data"],
                    ["setup_bucky_data", "bucky"],
                    ["bucky", "setup_bucky_output"],
                    ["setup_bucky_output", "snaq"],
                    ["astral", "snaq"],
                ],
                "source_template": None,
                "review_status": "candidate",
            }
            return

    @staticmethod
    def _add_definition_contracts(value, project_index):
        indexed = {item.path: item for item in project_index.files}
        for path, contract in value.get("file_contracts", {}).items():
            item = indexed.get(path)
            if not item:
                continue
            source_decorators = item.definition_decorators or {}
            required = set(contract.get("required_functions", []))
            decorator_contract = {}
            for name in sorted(required):
                # Parsl decorators define the execution contract: changing a
                # python_app into a bash_app breaks runtime semantics. Other
                # decorators such as app_reuse are optional optimization
                # layers and must not make an otherwise valid rewrite fail.
                decorators = tuple(
                    decorator for decorator in source_decorators.get(name, ())
                    if decorator.rpartition(".")[2]
                    in {"python_app", "bash_app", "join_app"}
                )
                if decorators:
                    decorator_contract[name] = list(decorators)
            if decorator_contract:
                contract["required_function_decorators"] = decorator_contract

    @staticmethod
    def _add_local_import_contracts(value, project_index):
        """Require local symbols imported by every retained Python source."""
        indexed = {item.path: item for item in project_index.files}
        project = value.get("project_contract", {})
        local_modules = project.get("local_modules", {})
        selected = set(value.get("output_paths", []))
        contracts = value.get("file_contracts", {})
        for caller_path in selected:
            caller = indexed.get(caller_path)
            if caller is None:
                continue
            for module, names in (caller.imported_symbols or {}).items():
                provider_path = local_modules.get(module.split(".")[0])
                provider = indexed.get(provider_path) if provider_path else None
                if provider is None or provider_path not in selected:
                    continue
                available = set(provider.definitions)
                required_names = {
                    name for name in names
                    if name != "*" and name in available
                }
                if not required_names:
                    continue
                contract = contracts.setdefault(provider_path, {})
                required = set(contract.get("required_functions", []))
                required.update(required_names)
                contract["required_functions"] = sorted(required)
                preserve = set(contract.get("preserve", []))
                preserve.update(required_names)
                contract["preserve"] = sorted(preserve)
                for field in ("forbidden_functions", "remove"):
                    if field in contract:
                        contract[field] = [
                            name for name in contract[field]
                            if name not in required_names
                        ]

    @staticmethod
    def _retain_local_decorator_dependencies(value, project_index):
        """Keep same-module definitions needed when Python applies decorators."""
        for item in project_index.files:
            contract = value.get("file_contracts", {}).get(item.path)
            if not contract:
                continue
            required = set(contract.get("required_functions", ()))
            definitions = set(item.definitions)
            dependencies = {}
            pending = list(required)
            while pending:
                name = pending.pop()
                decorators = set((item.definition_decorators or {}).get(name, ()))
                local = decorators & definitions
                if local:
                    dependencies[name] = sorted(local)
                    pending.extend(local - required)
                    required.update(local)
            if not dependencies:
                continue
            contract["local_decorator_dependencies"] = dependencies
            contract["required_functions"] = sorted(required)
            contract["preserve"] = sorted(set(contract.get("preserve", ())) | required)
            for field in ("forbidden_functions", "remove"):
                if field in contract:
                    contract[field] = [name for name in contract[field] if name not in required]

    @staticmethod
    def _runtime_contract(value, baseline, catalog=None):
        runtime = deepcopy(baseline.runtime_contract)
        catalog = catalog or ToolCatalog()
        selected_contracts = catalog.selected(value.get("steps", []))
        known = {item["id"] for item in selected_contracts}
        auxiliary_tools = value.get("catalog_auxiliary_tools")
        if auxiliary_tools is None:
            auxiliary_tools = value.get("project_contract", {}).get(
                "auxiliary_tools", []
            )
        for tool_id in auxiliary_tools:
            contract = catalog.resolve(tool_id)
            if contract and contract["id"] not in known:
                selected_contracts.append(contract)
                known.add(contract["id"])
        overrides = runtime.setdefault("config_overrides", [])
        for contract in selected_contracts:
            for override in contract.get("config_overrides", []):
                key = (str(override.get("section", "")).casefold(), str(override.get("option", "")).casefold())
                overrides[:] = [
                    item for item in overrides
                    if (str(item.get("section", "")).casefold(), str(item.get("option", "")).casefold()) != key
                ]
                overrides.append(dict(override))
            for command in contract.get("shell_setup", []):
                if command not in runtime.setdefault("shell_setup", []):
                    runtime["shell_setup"].append(command)
        return runtime

    @staticmethod
    def _workload_axes(contracts):
        axes = {}
        for contract in contracts:
            workload = contract.get("workload", {})
            axis = workload.get("axis")
            method = workload.get("value")
            if axis and method:
                previous = axes.get(axis)
                if previous and previous["workload"]["value"] != method:
                    first, second = previous["name"], contract["name"]
                    purpose = {
                        "tree": "gene-tree inference",
                        "network": "network inference",
                    }.get(axis, axis)
                    reason = (
                        f"{first} and {second} both infer gene trees from "
                        "sequence alignments. "
                        if axis == "tree" and all(
                            "sequence_alignment" in item.get("consumes", [])
                            for item in (previous, contract)
                        ) else ""
                    )
                    raise ValueError(
                        "This composition cannot run as a single HP2NET workflow. "
                        f"{reason}Each workflow uses one {purpose} method. "
                        f"Choose either {first} or {second} and keep the downstream "
                        "steps you need. To compare the two methods, request two "
                        "separate workflows."
                    )
                axes[axis] = contract
        return {axis: item["workload"]["value"] for axis, item in axes.items()}

    @classmethod
    def _apply_tool_contracts(cls, value, catalog):
        contracts = catalog.selected(value.get("steps", []))
        axes = cls._workload_axes(contracts)
        current_tree, separator, current_network = str(
            value.get("workload_suffix", "")
        ).partition("|")
        tree = axes.get("tree", current_tree)
        network = axes.get("network", current_network if separator else "")
        if not tree or not network:
            raise ValueError(
                "Dynamic composition must resolve both workload axes "
                "(tree and network)."
            )
        value["workload_suffix"] = f"{tree}|{network}"
        value["catalog_required_sections"] = sorted({
            section for contract in contracts
            for section in contract.get("config_sections", [])
        })

    @staticmethod
    def _complete_exclusions(value, catalog):
        selected = {
            re.sub(r"[^a-z0-9]+", "", str(step.get("tool", "")).casefold())
            for step in value.get("steps", [])
        }
        selected.discard("")
        cleaned = {}
        raw_exclusions = value.get("excluded_tools", {})
        if not isinstance(raw_exclusions, dict):
            raise ValueError("Dynamic composition excluded_tools must be an object.")
        exclusions = dict(raw_exclusions)
        for tool_id, contract in catalog.to_prompt_dict().get("tools", {}).items():
            labels = {
                re.sub(r"[^a-z0-9]+", "", str(label).casefold())
                for label in (
                    tool_id, contract.get("name", ""),
                    *contract.get("aliases", []),
                )
            }
            if labels & selected:
                continue
            exclusions.setdefault(tool_id, list(contract.get("aliases", [])))
        for tool, aliases in exclusions.items():
            labels = [tool, *(aliases if isinstance(aliases, list) else [])]
            normalized = {
                re.sub(r"[^a-z0-9]+", "", str(label).casefold())
                for label in labels
            }
            if normalized & selected:
                continue
            cleaned[str(tool)] = list(aliases) if isinstance(aliases, list) else []
        return cleaned

    @staticmethod
    def _project_contract(value, baseline, catalog=None, project_index=None):
        catalog = catalog or ToolCatalog()
        selected = set(value.get("output_paths", []))
        base = baseline.project_contract
        contract = {
            "required_files": sorted(selected),
            "local_modules": {
                name: path for name, path in base.get("local_modules", {}).items()
                if path in selected
            },
            "validate_imports_in": sorted(
                path for path in selected if str(path).endswith(".py")
            ),
            "fallback_affected_files": sorted(
                path for path in selected
                if Path(path).name in {"apps.py", "parsl_workflow.py", "main.py", "bioconfig.py"}
            ),
            "diagnostic_rules": [],
            "python_reference_interfaces": [],
            "config_file_references": [],
            "required_config_sections": (
                list(value.get("catalog_required_sections", []))
                if "config/default.ini" in selected else []
            ),
        }
        if project_index is not None:
            derived_modules, derived_interfaces = (
                DynamicCompositionPlanner._derive_python_links(
                    selected, project_index
                )
            )
            contract["local_modules"].update(derived_modules)
            contract["python_reference_interfaces"].extend(derived_interfaces)
        for interface in base.get("python_reference_interfaces", []):
            if interface.get("caller") in selected and interface.get("provider") in selected:
                copied = dict(interface)
                if copied not in contract["python_reference_interfaces"]:
                    contract["python_reference_interfaces"].append(copied)
        for reference in base.get("config_file_references", []):
            if reference.get("file") in selected:
                contract["config_file_references"].append(dict(reference))
        selected_tools = {
            str(step.get("tool", "")).casefold() for step in value.get("steps", [])
        }
        covered_tools = set()
        for rule in base.get("diagnostic_rules", []):
            markers = {str(marker).casefold() for marker in rule.get("markers", [])}
            if markers & selected_tools or rule.get("category") in {
                "configuration", "infrastructure", "worker_import_path"
            }:
                copied = dict(rule)
                copied["affected_files"] = [
                    path for path in rule.get("affected_files", []) if path in selected
                ]
                contract["diagnostic_rules"].append(copied)
                covered_tools.update(markers & selected_tools)
        repair_files = contract["fallback_affected_files"]
        for step in value.get("steps", []):
            tool = str(step.get("tool", "")).strip()
            if not tool or tool.casefold() in covered_tools:
                continue
            category = re.sub(
                r"[^a-z0-9]+", "_", str(step.get("id", tool)).casefold()
            ).strip("_")
            contract["diagnostic_rules"].append({
                "markers": [tool.casefold()],
                "affected_files": list(repair_files),
                "summary": f"rewritten {tool} stage failure",
                "category": f"{category}_stage",
            })
        for tool in catalog.selected(value.get("steps", [])):
            markers = list(tool.get("diagnostic_markers", []))
            if not markers:
                continue
            tool_id = tool["id"]
            if any(rule.get("category") == f"{tool_id}_stage" for rule in contract["diagnostic_rules"]):
                continue
            contract["diagnostic_rules"].append({
                "markers": markers,
                "affected_files": list(repair_files),
                "summary": f"rewritten {tool.get('name', tool_id)} stage failure",
                "category": f"{tool_id}_stage",
            })
        return contract

    @staticmethod
    def _derive_python_links(selected, project_index):
        python_files = {
            item.path: item for item in project_index.files
            if item.path in selected and item.path.endswith(".py")
        }
        modules = {Path(path).stem: path for path in python_files}
        interfaces = []
        for caller, item in python_files.items():
            for module, provider in modules.items():
                if provider == caller:
                    continue
                imported = any(
                    imported_name.split(".")[0] == module
                    for imported_name in item.imports
                )
                called = any(
                    call.startswith(f"{module}.") for call in item.calls
                )
                if imported and called:
                    interfaces.append({
                        "caller": caller,
                        "provider": provider,
                        "module": module,
                    })
        return modules, interfaces

    @staticmethod
    def _validate_request_alignment(request, tools, catalog=None):
        catalog = catalog or ToolCatalog()
        unrequested = []
        selected_ids = set()
        for tool in dict.fromkeys(tools):
            contract = catalog.resolve(tool)
            if contract:
                selected_ids.add(contract["id"])
            if not catalog.request_names(tool, request):
                unrequested.append(tool)
        if unrequested:
            raise ValueError(
                "Dynamic composition selected tools not named in the user request: "
                + ", ".join(unrequested)
            )
        omitted = [
            contract["name"] for contract in catalog.plain_request_tools(request)
            if contract["id"] not in selected_ids
        ]
        if omitted:
            raise ValueError(
                "Dynamic composition omitted tools requested by the user: "
                + ", ".join(omitted)
            )

    @staticmethod
    def _validate_tools_implemented(profile, project_index, catalog=None):
        catalog = catalog or ToolCatalog()
        indexed = {
            item.path: item for item in project_index.files
            if item.path in profile.output_paths
        }
        evidence = []
        for path, item in indexed.items():
            evidence.extend((path, *item.definitions, *item.calls, *item.imports))
        normalized_evidence = [
            re.sub(r"[^a-z0-9]+", "", str(token).casefold())
            for token in evidence
        ]
        missing = []
        for tool in profile.selected_tools:
            contract = catalog.resolve(tool)
            labels = [tool]
            if contract:
                labels.extend([
                    contract["id"], contract.get("name", ""),
                    *contract.get("aliases", []),
                ])
            normalized_labels = {
                re.sub(r"[^a-z0-9]+", "", str(label).casefold())
                for label in labels if str(label).strip()
            }
            if not any(
                label in token
                for label in normalized_labels
                for token in normalized_evidence
            ):
                missing.append(tool)
        if missing:
            raise ValueError(
                "Selected tools have no implementation evidence in the chosen "
                "files: " + ", ".join(missing)
            )

    @staticmethod
    def _validate_against_index(profile, project_index):
        by_path = {item.path: item for item in project_index.files}
        referenced = (
            set(profile.output_paths)
            | set(profile.role_default_sources.values())
        )
        for contract in profile.file_contracts.values():
            referenced.update(contract.get("include_sources", []))
            referenced.update(contract.get("source_files", []))
        unknown = sorted(referenced - set(by_path))
        if unknown:
            raise ValueError(
                "Dynamic composition references files absent from the project index: "
                + ", ".join(unknown)
            )
        if not profile.steps:
            raise ValueError("Dynamic composition must declare scientific steps.")
        if not profile.output_paths:
            raise ValueError("Dynamic composition must select output files.")
        if not profile.required_roles:
            raise ValueError("Dynamic composition must declare required roles.")
        available_definitions = {
            path: set(item.definitions) for path, item in by_path.items()
        }
        binding = profile.project_contract.get("quartet_binding", {})
        for path, contract in profile.file_contracts.items():
            sources = [path, *contract.get("include_sources", [])]
            definitions = set().union(
                *(available_definitions.get(source, set()) for source in sources)
            )
            if path == binding.get("provider") and binding.get("generated_app"):
                definitions.add(binding["generated_app"])
            missing = sorted(
                set(contract.get("required_functions", [])) - definitions
            )
            if missing:
                raise ValueError(
                    f"Dynamic composition requires definitions absent from {path}: "
                    + ", ".join(missing)
                )

    @staticmethod
    def _strip_fence(text):
        value = str(text).strip()
        match = re.fullmatch(
            r"```(?:json)?\s*\n?(.*?)\n?```", value, re.DOTALL | re.I
        )
        return match.group(1).strip() if match else value
