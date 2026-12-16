"""Validation of generated source files and their cross-file interfaces."""

import ast
from configparser import ConfigParser
import io
from pathlib import Path, PurePosixPath
import re
import tokenize

from .composition import DEFAULT_COMPOSITION_ID, CompositionProfileRegistry
from .project_index import ProjectIndex
from .scientific_interface import ScientificInterfaceIndex


class ContentValidator:
    """Validate generated files against the composition contract."""

    @staticmethod
    def _composition_or_default(composition=None):
        return composition or CompositionProfileRegistry().load(
            DEFAULT_COMPOSITION_ID
        )

    @staticmethod
    def _validate_project_interfaces(project_root, composition=None):
        composition = ContentValidator._composition_or_default(composition)
        contract = composition.project_contract
        project_root = Path(project_root)
        required_files = tuple(contract.get("required_files", ()))
        missing_files = sorted(
            relative for relative in required_files
            if not (project_root / relative).is_file()
        )
        if missing_files:
            raise ValueError(
                "Rewritten project is missing composition files: "
                + ", ".join(missing_files)
            )
        for interface in contract.get("python_reference_interfaces", []):
            caller = interface["caller"]
            provider = interface["provider"]
            module = interface["module"]
            provider_tree = ast.parse(
                (project_root / provider).read_text(encoding="utf-8"),
                filename=provider,
            )
            caller_tree = ast.parse(
                (project_root / caller).read_text(encoding="utf-8"),
                filename=caller,
            )
            definitions = {
                node.name for node in provider_tree.body
                if isinstance(node, (
                    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                ))
            }
            for node in provider_tree.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = (
                        node.targets if isinstance(node, ast.Assign)
                        else [node.target]
                    )
                    definitions.update(
                        target.id for target in targets
                        if isinstance(target, ast.Name)
                    )
            references = {
                node.attr for node in ast.walk(caller_tree)
                if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == module
            }
            missing = sorted(references - definitions)
            if missing:
                raise ValueError(
                    f"{caller} references missing {provider} definitions: "
                    + ", ".join(missing)
                )
        local_modules = dict(contract.get("local_modules", {}))
        provider_definitions = {}
        for module, provider in local_modules.items():
            provider_path = project_root / provider
            if not provider_path.is_file() or provider in provider_definitions:
                continue
            provider_tree = ast.parse(
                provider_path.read_text(encoding="utf-8"), filename=provider
            )
            definitions = {
                node.name for node in provider_tree.body
                if isinstance(node, (
                    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                ))
            }
            for node in provider_tree.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    definitions.update(
                        target.id for target in targets if isinstance(target, ast.Name)
                    )
            provider_definitions[provider] = definitions
        python_files = contract.get(
            "validate_imports_in",
            sorted(path for path in composition.output_paths if path.endswith(".py")),
        )
        for relative in python_files:
            path = project_root / relative
            if not path.is_file():
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            imported = set()
            missing_symbols = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    module = node.module.split(".")[0]
                    imported.add(module)
                    provider = local_modules.get(module)
                    if provider:
                        available_symbols = provider_definitions.get(provider, set())
                        missing_symbols.extend(
                            f"{module}.{alias.name}"
                            for alias in node.names
                            if alias.name != "*" and alias.name not in available_symbols
                        )
            absent = sorted(
                module for module in imported
                if module in local_modules
                and not (project_root / local_modules[module]).is_file()
            )
            if absent:
                raise ValueError(
                    f"{relative} imports missing local modules: "
                    + ", ".join(absent)
                )
            if missing_symbols:
                raise ValueError(
                    f"{relative} imports missing local symbols: "
                    + ", ".join(sorted(set(missing_symbols)))
                )
        for reference in contract.get("config_file_references", []):
            config_path = project_root / reference["file"]
            parser = ConfigParser()
            parser.read(config_path, encoding="utf-8")
            value = parser.get(
                reference["section"], reference["option"], fallback=""
            ).strip()
            if not value and reference.get("required", True):
                raise ValueError(
                    f"{reference['file']} must configure "
                    f"{reference['section']}.{reference['option']}"
                )

            if value:
                base_dir = project_root / reference.get("base_dir", "")
                target = base_dir / value
                if not target.is_file():
                    raise ValueError(
                        f"Configured file reference is missing: {target}"
                    )
        required_sections = contract.get("required_config_sections", [])
        if required_sections:
            config_path = project_root / "config" / "default.ini"
            parser = ConfigParser()
            parser.read(config_path, encoding="utf-8")
            missing_sections = sorted(
                section for section in required_sections
                if not parser.has_section(section)
            )
            if missing_sections:
                raise ValueError(
                    "config/default.ini is missing composition sections: "
                    + ", ".join(missing_sections)
                )

        generated_interfaces = contract.get("generated_interfaces", [])
        if generated_interfaces:
            generated_project_index = ProjectIndex.build(
                project_root,
                priority_paths=composition.output_paths,
            )
            generated_scientific_index = ScientificInterfaceIndex.build(
                generated_project_index
            )
            failures = []
            for interface in generated_interfaces:
                producer_path = generated_scientific_index.function_path(
                    interface["producer_function"], interface["function"]
                )
                consumer_path = generated_scientific_index.function_path(
                    interface["function"], interface["consumer_function"]
                )
                if not producer_path or not consumer_path:
                    failures.append(interface["function"])
            if failures:
                raise ValueError(
                    "Generated scientific interfaces are not connected through "
                    "the rewritten workflow data flow: " + ", ".join(failures)
                )
            generated_observation = (
                generated_scientific_index.observe_composition(composition)
            )
            if generated_observation["structural_status"] != "complete":
                unresolved = [
                    "{} -> {}".format(
                        item["producer_tool"], item["consumer_tool"]
                    )
                    for item in generated_observation["dependencies"]
                    if item["status"] == "unresolved"
                ]
                raise ValueError(
                    "Rewritten project does not implement the complete generated "
                    "composition data flow: " + ", ".join(unresolved)
                )

    @staticmethod
    def _ast_name(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = ContentValidator._ast_name(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        if isinstance(node, ast.Call):
            return ContentValidator._ast_name(node.func)
        return ""

    @staticmethod
    def _reads_first_input(node):
        return node is not None and any(
            isinstance(item, ast.Subscript)
            and isinstance(item.value, ast.Name) and item.value.id == "inputs"
            and isinstance(item.slice, ast.Constant) and item.slice.value == 0
            for item in ast.walk(node)
        )

    @staticmethod
    def _validate_required_local_symbols(relative, content, required):
        if not required or not relative.endswith(".py"):
            return
        tree = ast.parse(content, filename=relative)
        definitions = {
            node.name for node in tree.body
            if isinstance(node, (
                ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
            ))
        }
        missing = sorted(set(required) - definitions)
        if missing:
            raise ValueError(
                f"{relative} is missing locally imported symbols: "
                + ", ".join(missing)
            )

    @staticmethod
    def _validate_content(relative, content, composition=None):
        composition = ContentValidator._composition_or_default(composition)
        contract = composition.file_contracts.get(relative, {})
        if not content.strip():
            raise ValueError(f"Rewritten file is empty: {relative}")
        normalized = content.strip().replace("\\", "/")
        expected_names = {
            relative.replace("\\", "/"),
            PurePosixPath(relative).name,
        }
        if normalized in expected_names:
            raise ValueError(
                f"Rewritten file contains only its filename, not code: {relative}"
            )
        suffix = PurePosixPath(relative).suffix.lower()
        if relative == "config/work.config":
            lines = [line.strip() for line in content.splitlines() if line.strip()]
            invalid = [
                line for line in lines
                if "@" not in line
                or line.rpartition("@")[2].strip() != composition.workload_suffix
            ]
            if invalid:
                raise ValueError(
                    "config/work.config must use composition workload suffix "
                    f"@{composition.workload_suffix}"
                )
        if suffix == ".py":
            tree = ast.parse(content, filename=relative)
            excluded_sections = set(contract.get("excluded_config_sections", ()))
            if excluded_sections:
                parser_names = {"self.config"}
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Assign):
                        continue
                    value = ContentValidator._ast_name(node.value)
                    if value in parser_names or (
                        isinstance(node.value, ast.Call)
                        and value.rpartition(".")[2] == "ConfigParser"
                    ):
                        parser_names.update(ContentValidator._ast_name(target) for target in node.targets)
                unused_reads = {
                    node.slice.value for node in ast.walk(tree)
                    if isinstance(node, ast.Subscript)
                    and isinstance(node.slice, ast.Constant)
                    and isinstance(node.slice.value, str)
                    and node.slice.value in excluded_sections
                    and ContentValidator._ast_name(node.value) in parser_names
                }
                if unused_reads:
                    raise ValueError(
                        f"{relative} reads configuration sections excluded by the composition: "
                        + ", ".join(sorted(unused_reads))
                    )
            for token in tokenize.generate_tokens(io.StringIO(content).readline):
                if token.type == tokenize.COMMENT and re.fullmatch(
                    r"#\s*(?:TODO|PLACEHOLDER)\s*:?[ \t]*",
                    token.string,
                    re.I,
                ):
                    raise ValueError(
                        f"Rewritten file contains an unresolved marker: {relative}"
                    )
            if any(
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and node.value.value is Ellipsis
                for node in ast.walk(tree)
            ):
                raise ValueError(
                    f"Rewritten file contains an unresolved ellipsis: {relative}"
                )
            structural_nodes = (
                ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign,
                ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
            )
            if not any(isinstance(node, structural_nodes) for node in tree.body):
                raise ValueError(
                    f"Rewritten Python file has no imports, definitions or "
                    f"assignments: {relative}"
                )
            functions = {
                node.name for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            definitions = functions | {
                node.name for node in tree.body
                if isinstance(node, ast.ClassDef)
            }
            definition_counts = {}
            for node in tree.body:
                if isinstance(node, (
                    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                )):
                    definition_counts[node.name] = (
                        definition_counts.get(node.name, 0) + 1
                    )
            duplicates = sorted(
                name for name, count in definition_counts.items() if count > 1
            )
            if duplicates:
                raise ValueError(
                    f"{relative} repeats top-level definitions: "
                    + ", ".join(duplicates)
                )
            required = set(contract.get("required_functions", []))
            # Historical profiles call this field ``required_functions``, but
            # it represents source definitions and can therefore include
            # helper classes inlined from another module (for example,
            # CircularList). This matches ProjectIndex and planner semantics.
            missing = sorted(required - definitions)
            if missing:
                raise ValueError(
                    f"{relative} is missing composition definitions: "
                    + ", ".join(missing)
                )
            local_decorators = contract.get("local_decorator_dependencies", {})
            if local_decorators:
                defined = set()
                for node in tree.body:
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        continue
                    used = {
                        ContentValidator._ast_name(decorator)
                        for decorator in node.decorator_list
                    }
                    undefined = (used & set(local_decorators.get(node.name, ()))) - defined
                    if undefined:
                        raise ValueError(
                            f"{relative} must define local decorators before {node.name}: "
                            + ", ".join(sorted(undefined))
                        )
                    defined.add(node.name)
            function_nodes = {
                node.name: node for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            for name, expected in contract.get(
                "required_function_decorators", {}
            ).items():
                node = function_nodes.get(name)
                if node is None:
                    continue
                actual = {
                    decorator_name for decorator_name in (
                        ContentValidator._ast_name(decorator)
                        for decorator in node.decorator_list
                    ) if decorator_name
                }
                actual_kinds = {
                    name.rpartition(".")[2] for name in actual
                }
                absent = sorted(
                    name for name in expected
                    if name.rpartition(".")[2] not in actual_kinds
                )
                if absent:
                    raise ValueError(
                        f"{relative} function {name} is missing source "
                        "decorators: " + ", ".join(absent)
                    )
            forbidden = set(contract.get("forbidden_functions", []))
            retained = sorted(functions & forbidden)
            if retained:
                raise ValueError(
                    f"{relative} retained functions excluded by the composition: "
                    + ", ".join(retained)
                )
            forbidden_imports = set(contract.get("forbidden_imports", []))
            forbidden_imports.update(
                PurePosixPath(path).stem
                for path in composition.obsolete_output_paths
                if path.endswith(".py") and "/" not in path
                and path not in composition.output_paths
            )
            imported_roots = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported_roots.update(
                        alias.name.split(".")[0] for alias in node.names
                    )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported_roots.add(node.module.split(".")[0])
            retained_imports = sorted(imported_roots & forbidden_imports)
            if retained_imports:
                raise ValueError(
                    f"{relative} retained imports excluded by the composition: "
                    + ", ".join(retained_imports)
                )
            for module, allowed_names in contract.get(
                "allowed_module_calls", {}
            ).items():
                referenced = {
                    node.func.attr
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == module
                }
                unexpected = sorted(referenced - set(allowed_names))
                if unexpected:
                    raise ValueError(
                        f"{relative} calls {module} functions outside the "
                        "composition contract: " + ", ".join(unexpected)
                    )
            for module, required_names in contract.get(
                "required_module_calls", {}
            ).items():
                referenced = {
                    node.func.attr
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == module
                }
                missing_calls = sorted(set(required_names) - referenced)
                if missing_calls:
                    raise ValueError(
                        f"{relative} is missing required {module} calls: "
                        + ", ".join(missing_calls)
                    )
            ContentValidator._validate_generated_interface_order(
                relative, tree, composition
            )
            ContentValidator._validate_source_parsl_edges(
                relative, tree, composition
            )
            ContentValidator._validate_generated_adapter_sources(
                relative, tree, content, composition
            )
            required_config_attributes = set(
                contract.get("required_config_attributes", [])
            )
            if required_config_attributes:
                bio_config = next(
                    (
                        node for node in tree.body
                        if isinstance(node, ast.ClassDef)
                        and node.name == "BioConfig"
                    ),
                    None,
                )
                declared = set()
                if bio_config is not None:
                    declared = {
                        node.target.id
                        for node in bio_config.body
                        if isinstance(node, ast.AnnAssign)
                        and isinstance(node.target, ast.Name)
                    }
                missing_attributes = sorted(
                    required_config_attributes - declared
                )
                if missing_attributes:
                    raise ValueError(
                        f"{relative} BioConfig is missing runtime attributes: "
                        + ", ".join(missing_attributes)
                    )
                constructor_keywords = set()
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    if ContentValidator._ast_name(
                        node.func
                    ).rpartition(".")[2] != "BioConfig":
                        continue
                    constructor_keywords.update(
                        keyword.arg for keyword in node.keywords
                        if keyword.arg is not None
                    )
                missing_initializers = sorted(
                    required_config_attributes - constructor_keywords
                )
                if missing_initializers:
                    raise ValueError(
                        f"{relative} ConfigFactory does not initialize BioConfig "
                        "attributes: " + ", ".join(missing_initializers)
                    )
            for key in contract.get("optional_config_keys", []):
                if key in content and not re.search(
                    rf"\.get\s*\(\s*['\"]{re.escape(key)}['\"]", content
                ):
                    raise ValueError(
                        f"{relative} must read configuration key {key!r} with "
                        "an optional get(..., fallback=...) operation"
                    )

            parents = {
                child: parent
                for parent in ast.walk(tree)
                for child in ast.iter_child_nodes(parent)
            }
            for required_text in contract.get("unconditional_text", []):
                matching_nodes = [
                    node for node in ast.walk(tree)
                    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
                    and required_text in (ast.get_source_segment(content, node) or "")
                ]
                if not matching_nodes:
                    raise ValueError(
                        f"{relative} must initialize {required_text!r}"
                    )
                for node in matching_nodes:
                    parent = parents.get(node)
                    while parent is not None:
                        if isinstance(parent, ast.If):
                            raise ValueError(
                                f"{relative} must initialize {required_text!r} "
                                "outside optional conditionals"
                            )
                        parent = parents.get(parent)
        elif suffix == ".ini":
            unresolved = re.search(
                r"(?mi)^\s*(?:#\s*)?(?:TODO|PLACEHOLDER)\s*:?[ \t]*$",
                content,
            )
            if unresolved or re.search(r"(?m)^\s*\.\.\.\s*$", content):
                raise ValueError(
                    f"Rewritten file contains an unresolved marker: {relative}"
                )
            parser = ConfigParser()
            parser.read_string(content)
        elif re.search(
            r"(?mi)^\s*(?:#\s*)?(?:TODO|PLACEHOLDER)\s*:?[ \t]*$", content
        ) or re.search(r"(?m)^\s*\.\.\.\s*$", content):
            raise ValueError(
                f"Rewritten file contains an unresolved marker: {relative}"
            )

    @staticmethod
    def _validate_source_parsl_edges(relative, tree, composition):
        if relative != composition.role_default_sources.get(
            "workflow_entrypoint", "parsl_workflow.py"
        ):
            return
        required = {
            tuple(edge)
            for step in composition.project_contract.get("artifact_dag", {}).get("steps", [])
            for edge in step.get("parsl_edges", [])
        }
        required.update(
            tuple(edge)
            for edge in composition.project_contract.get("quartet_binding", {}).get("parsl_edges", ())
        )
        for interface in composition.project_contract.get("generated_interfaces", []):
            if interface.get("caller") != relative:
                continue
            adapter = interface["function"]
            reader = interface.get("artifact_input_app")
            if reader and interface.get("artifact_transformations"):
                required.update({
                    (interface["producer_function"], adapter),
                    (adapter, reader),
                    (reader, interface["consumer_function"]),
                })
            elif required:
                required.update({
                    (interface["producer_function"], adapter),
                    (adapter, interface["consumer_function"]),
                })
        if not required:
            return
        names = {name for edge in required for name in edge}
        actual = {
            (edge.producer, edge.consumer)
            for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for edge in ScientificInterfaceIndex._dependency_edges(relative, node, names)
            if edge.mechanism == "parsl_inputs"
        }
        missing = sorted(required - actual)
        if missing:
            raise ValueError(
                f"{relative} is missing Parsl inputs= dependencies: "
                + ", ".join(f"{producer} -> {consumer}" for producer, consumer in missing)
            )

    @staticmethod
    def _validate_generated_interface_order(relative, tree, composition):
        """Require producer -> generated adapter -> consumer orchestration."""
        interfaces = composition.project_contract.get(
            "generated_interfaces", []
        )
        for interface in interfaces:
            if interface.get("caller") != relative:
                continue
            module = interface.get("module", "apps")
            expected = (
                interface["producer_function"],
                interface["function"],
                interface["consumer_function"],
            )
            connected = False
            connection_error = ""
            for definition in tree.body:
                if not isinstance(definition, (
                    ast.FunctionDef, ast.AsyncFunctionDef,
                )):
                    continue
                positions = {}
                for node in ast.walk(definition):
                    if not (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == module
                    ):
                        continue
                    positions.setdefault(node.func.attr, []).append(
                        (node.lineno, node.col_offset)
                    )
                if not all(name in positions for name in expected):
                    continue
                if any(
                    producer < adapter < consumer
                    for producer in positions[expected[0]]
                    for adapter in positions[expected[1]]
                    for consumer in positions[expected[2]]
                ):
                    calls = [
                        node for node in ast.walk(definition)
                        if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == module
                    ]
                    producer_calls = [
                        node for node in calls
                        if node.func.attr == expected[0]
                    ]
                    adapter_calls = [
                        node for node in calls
                        if node.func.attr == expected[1]
                    ]
                    producer_results = set()
                    producer_collections = set()
                    parents = {
                        child: parent
                        for parent in ast.walk(definition)
                        for child in ast.iter_child_nodes(parent)
                    }
                    loop_results = set()
                    for call in producer_calls:
                        parent = parents.get(call)
                        while parent is not None and not isinstance(
                            parent, (ast.Assign, ast.AnnAssign)
                        ):
                            parent = parents.get(parent)
                        if isinstance(parent, ast.Assign):
                            names = {
                                item.id for target in parent.targets
                                for item in ast.walk(target)
                                if isinstance(item, ast.Name)
                            }
                        elif isinstance(parent, ast.AnnAssign):
                            names = {
                                item.id for item in ast.walk(parent.target)
                                if isinstance(item, ast.Name)
                            }
                        else:
                            names = set()
                        producer_results.update(names)
                        ancestor = parents.get(parent) if parent else None
                        while ancestor is not None:
                            if isinstance(ancestor, (ast.For, ast.AsyncFor)):
                                loop_results.update(names)
                                break
                            ancestor = parents.get(ancestor)
                    for node in ast.walk(definition):
                        if not (
                            isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "append"
                            and isinstance(node.func.value, ast.Name)
                            and node.args
                        ):
                            continue
                        names = {
                            item.id for item in ast.walk(node.args[0])
                            if isinstance(item, ast.Name)
                        }
                        if names & producer_results:
                            producer_collections.add(node.func.value.id)
                    valid_sources = (
                        producer_collections
                        if loop_results else producer_results | producer_collections
                    )
                    adapter_connected = False
                    outputs_connected = not any(
                        port.get("required", True)
                        for transformation in interface.get(
                            "artifact_transformations", ()
                        )
                        for port in transformation.get("ports", {}).get(
                            "outputs", ()
                        )
                    )
                    for call in adapter_calls:
                        keywords = {
                            item.arg: item.value for item in call.keywords
                            if item.arg
                        }
                        input_names = {
                            item.id for item in ast.walk(
                                keywords.get("inputs", ast.List(elts=[]))
                            ) if isinstance(item, ast.Name)
                        }
                        if input_names & valid_sources:
                            adapter_connected = True
                        output_value = keywords.get("outputs")
                        if output_value is not None and not (
                            isinstance(output_value, (ast.List, ast.Tuple))
                            and not output_value.elts
                        ):
                            outputs_connected = True
                    if not adapter_connected:
                        connection_error = (
                            " The adapter inputs= must receive the producer "
                            "future collection, not an unrelated branch result."
                        )
                        continue
                    if not outputs_connected:
                        connection_error = (
                            " The adapter must receive a nonempty outputs= "
                            "containing the declared Parsl File artifact."
                        )
                        continue
                    connected = True
                    break
            if not connected:
                raise ValueError(
                    f"{relative} must orchestrate generated interface "
                    f"{expected[1]} in data-flow order: {module}.{expected[0]} "
                    f"-> {module}.{expected[1]} -> {module}.{expected[2]}. "
                    "Pass each producer future to the adapter through inputs=, "
                    "pass its declared artifact through outputs=[File(...)], "
                    "then pass the adapter future to the consumer through inputs=."
                    + connection_error
                )

    @staticmethod
    def _validate_generated_adapter_sources(
        relative, tree, content, composition
    ):
        """Enforce catalog evidence for generated scientific conversions."""
        interfaces = composition.project_contract.get(
            "generated_interfaces", []
        )
        definitions = {
            node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for interface in interfaces:
            if interface.get("provider") != relative:
                continue
            reader = interface.get("artifact_input_app")
            if reader and interface.get("artifact_transformations"):
                if not ContentValidator._reads_first_input(definitions.get(reader)):
                    raise ValueError(
                        f"{relative} {reader} must read the declared file from inputs[0] "
                        "and resolve its filepath when it is a Parsl File."
                    )
            node = definitions.get(interface.get("function", ""))
            if node is None:
                continue
            source = ast.get_source_segment(content, node) or ""
            contract = interface.get("source_contract", {})
            required = contract.get("required_source_patterns", [])
            if required and not any(pattern in source for pattern in required):
                raise ValueError(
                    f"{relative} generated interface {interface['function']} "
                    "does not read the audited producer artifact; expected one "
                    "of: " + ", ".join(required)
                )
            required_all = contract.get("required_source_patterns_all", [])
            missing_patterns = [
                pattern for pattern in required_all
                if pattern.casefold() not in source.casefold()
            ]
            if missing_patterns:
                raise ValueError(
                    f"{relative} generated interface {interface['function']} "
                    "is missing required audited conversion behavior: "
                    + ", ".join(missing_patterns)
                    + ". Follow the source contract description exactly."
                )
            forbidden = [
                pattern for pattern in contract.get(
                    "forbidden_source_patterns", []
                ) if pattern.casefold() in source.casefold()
            ]
            if forbidden:
                raise ValueError(
                    f"{relative} generated interface {interface['function']} "
                    "reads artifacts from the wrong scientific branch: "
                    + ", ".join(forbidden)
                    + ". Use the producer artifacts declared by its source "
                    "contract instead."
                )
