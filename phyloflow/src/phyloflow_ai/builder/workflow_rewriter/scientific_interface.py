from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
from pathlib import Path
import re

from .artifact_catalog import ArtifactCatalog
from .project_index import ProjectIndex
from .tool_catalog import ToolCatalog, normalize_tool_name


SCHEMA_VERSION = 1
FILE_SUFFIX = re.compile(r"(?i)(\.[a-z][a-z0-9_-]{0,15})(?:\b|$)")
FILE_OPERATIONS = frozenset({
    "open", "glob", "glob.glob", "Path.glob", "Path.rglob",
    "shutil.copy", "shutil.copyfile", "AlignIO.convert",
    "Phylo.read", "Phylo.write", "pandas.read_csv", "pd.read_csv",
})


class ScientificInterfaceGapError(RuntimeError):
    """A requested composition has no source-backed implementation path."""

    def __init__(self, observation, *, reason=""):
        self.observation = observation
        gaps = []
        unresolved_steps = [
            step for step in observation.get("steps", [])
            if step.get("status") == "unresolved"
        ]
        self.accepts_guidance = not unresolved_steps and not reason
        if reason:
            gaps.append(f"Route not supported: {reason}")
        for step in unresolved_steps:
            gaps.append(
                f"Route not supported: tool {step.get('tool')} "
                f"(step {step.get('id')}) has no observed implementation."
            )
        dependencies = [
            item for item in observation.get("dependencies", [])
            if item.get("status") == "unresolved"
        ]
        if dependencies:
            catalog = ToolCatalog()
            try:
                registry = ArtifactCatalog.from_manifests()
            except (OSError, ValueError):
                registry = None
            plugins = registry.all() if registry else {}
            data_types = registry.data_types if registry else None
            for dependency in dependencies:
                producer = dependency.get("producer_tool")
                consumer = dependency.get("consumer_tool")
                outputs = self._declared_ports(
                    catalog.resolve(producer), plugins, "outputs", "produces"
                )
                inputs = self._declared_ports(
                    catalog.resolve(consumer), plugins, "inputs", "consumes"
                )
                transformations = dependency.get("artifact_transformations", [])
                if transformations:
                    names = ", ".join(item["plugin_id"] for item in transformations)
                    support = f"Transformation pending: the catalog describes {names}."
                else:
                    support = "A source-backed handoff is still needed for this route."
                gaps.append("\n".join((
                    f"No observed source path connects {producer} "
                    f"(step {dependency.get('producer_step')}) to {consumer} "
                    f"(step {dependency.get('consumer_step')}).",
                    f"  {support}",
                    f"  Declared outputs from {producer}: "
                    + self._describe_ports(outputs),
                    f"  Required inputs for {consumer}: "
                    + self._describe_ports(inputs),
                    "  Missing connection: "
                    + self._describe_connection(outputs, inputs, data_types),
                )))
        detail = "\n".join(gaps) or "Unresolved scientific interface."
        super().__init__(f"Scientific interface gap:\n{detail}")

    @staticmethod
    def _declared_ports(contract, plugins, direction, artifact_key):
        if not contract:
            return []
        plugin = plugins.get(contract.get("plugin_id"))
        ports = {
            port["data_type"]: port
            for port in (plugin.ports.get(direction, []) if plugin else [])
            if direction == "outputs" or port.get("required", True)
        }
        return [
            ports.get(artifact, {"data_type": artifact})
            for artifact in contract.get(artifact_key, [])
        ]

    @staticmethod
    def _describe_ports(ports):
        entries = []
        for port in ports:
            artifact = port["data_type"]
            formats = port.get("formats")
            if formats:
                artifact += f" ({', '.join(formats)})"
            description = port.get("description")
            if description:
                artifact += f" - {description.rstrip('.')}"
            entries.append(artifact)
        return "; ".join(entries) or "no artifact metadata available"

    @staticmethod
    def _describe_connection(outputs, inputs, data_types):
        if not outputs or not inputs:
            return "Source evidence is needed to identify the artifact and its handoff."
        matching_types = [
            (output, required) for output in outputs for required in inputs
            if output["data_type"] == required["data_type"]
        ]
        if not matching_types:
            return (
                "None of the declared outputs has a type required by the consumer. "
                "Identify a source-backed transformation or a step that supplies "
                "the required artifact."
            )
        if any(
            data_types is None or not output.get("formats")
            or not required.get("formats")
            or data_types.compatible(output, required).compatible
            for output, required in matching_types
        ):
            return (
                "The tools declare a shared artifact type. Identify how the "
                "producer passes it to the consumer in the source workflow."
            )
        return (
            "The matching artifact types have incompatible formats or "
            "cardinality. Identify a source-backed way to prepare the required input."
        )


@dataclass(frozen=True)
class ScientificFunction:
    path: str
    name: str
    line: int
    parameters: tuple[str, ...]
    decorators: tuple[str, ...]
    calls: tuple[str, ...]
    tool_ids: tuple[str, ...]
    configuration_fields: tuple[str, ...]
    command_templates: tuple[str, ...]
    file_operations: tuple[str, ...]
    file_suffixes: tuple[str, ...]

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class InterfaceEdge:
    producer: str
    consumer: str
    source_function: str
    path: str
    line: int
    mechanism: str = "parsl_inputs"
    status: str = "observed"

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class ScientificInterfaceIndex:
    root: Path
    functions: tuple[ScientificFunction, ...]
    edges: tuple[InterfaceEdge, ...]
    parse_errors: tuple[dict, ...] = ()
    schema_version: int = SCHEMA_VERSION

    @classmethod
    def build(cls, project_index: ProjectIndex, catalog=None):
        catalog = catalog or ToolCatalog()
        functions = []
        edges = []
        parse_errors = []
        known_definitions = {
            definition
            for item in project_index.files
            for definition in item.definitions
        }
        tool_labels = cls._tool_labels(catalog)

        for item in project_index.files:
            if item.language != "python":
                continue
            source_path = project_index.root / Path(*item.path.split("/"))
            text = source_path.read_text(encoding="utf-8", errors="replace")
            try:
                tree = ast.parse(text, filename=item.path)
            except SyntaxError as error:
                parse_errors.append({
                    "path": item.path,
                    "error": f"{error.msg} at line {error.lineno}",
                })
                continue
            for node in tree.body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                functions.append(cls._inspect_function(
                    item.path, node, text, tool_labels
                ))
                edges.extend(cls._dependency_edges(
                    item.path, node, known_definitions
                ))

        unique_edges = {
            (
                edge.path, edge.source_function, edge.producer,
                edge.consumer, edge.line, edge.mechanism,
            ): edge
            for edge in edges
            if edge.producer != edge.consumer
        }
        return cls(
            root=project_index.root,
            functions=tuple(sorted(
                functions, key=lambda value: (value.path, value.line, value.name)
            )),
            edges=tuple(sorted(
                unique_edges.values(),
                key=lambda value: (
                    value.path, value.line, value.producer, value.consumer
                ),
            )),
            parse_errors=tuple(parse_errors),
        )

    def to_dict(self):
        return {
            "schema_version": self.schema_version,
            "root": str(self.root),
            "functions": [item.to_dict() for item in self.functions],
            "edges": [item.to_dict() for item in self.edges],
            "parse_errors": list(self.parse_errors),
        }

    def to_planner_dict(self):
        """Return compact, observational evidence suitable for an LLM prompt."""
        connected = {
            name for edge in self.edges for name in (edge.producer, edge.consumer)
        }
        functions = []
        for item in self.functions:
            if not (
                item.name in connected
                or item.tool_ids
                or any(
                    decorator.rsplit(".", 1)[-1] in {
                        "bash_app", "python_app", "join_app"
                    }
                    for decorator in item.decorators
                )
            ):
                continue
            functions.append({
                "path": item.path,
                "name": item.name,
                "tools": list(item.tool_ids),
                "config": list(item.configuration_fields),
                "file_suffixes": list(item.file_suffixes),
            })
        return {
            "evidence_kind": "observed_source_structure",
            "authority": "consultative_only",
            "functions": functions,
            "edges": [
                {
                    "producer": edge.producer,
                    "consumer": edge.consumer,
                    "path": edge.path,
                    "source_function": edge.source_function,
                    "status": edge.status,
                }
                for edge in self.edges
            ],
        }

    def observe_composition(self, profile, *, execution_verified=False):
        """Compare a requested composition with observed source relationships.

        This deliberately reports source evidence only. A Docker success is
        recorded separately and never turns a guessed format into a scientific
        compatibility claim.
        """
        candidates = {}
        steps_by_id = {step.step_id: step for step in profile.steps}
        for step in profile.steps:
            matches = self._step_candidates(step.tool)
            candidates[step.step_id] = matches

        adjacency = {}
        for edge in self.edges:
            adjacency.setdefault(edge.producer, set()).add(edge.consumer)

        dependency_observations = []
        for step in profile.steps:
            for dependency_id in step.depends_on:
                dependency = steps_by_id[dependency_id]
                path = self._shortest_path(
                    candidates[dependency_id], candidates[step.step_id], adjacency
                )
                dependency_observations.append({
                    "producer_step": dependency_id,
                    "producer_tool": dependency.tool,
                    "consumer_step": step.step_id,
                    "consumer_tool": step.tool,
                    "status": "observed" if path else "unresolved",
                    "function_path": path,
                })

        step_observations = [
            {
                "id": step.step_id,
                "tool": step.tool,
                "status": "observed" if candidates[step.step_id] else "unresolved",
                "functions": list(candidates[step.step_id]),
            }
            for step in profile.steps
        ]
        structurally_complete = all(
            item["status"] == "observed"
            for item in (*step_observations, *dependency_observations)
        )
        return {
            "profile_id": profile.profile_id,
            "structural_status": (
                "complete" if structurally_complete else "unresolved"
            ),
            "execution_status": (
                "verified" if execution_verified and structurally_complete
                else "not_tested"
            ),
            "steps": step_observations,
            "dependencies": dependency_observations,
        }

    def _step_candidates(self, tool):
        normalized = normalize_tool_name(tool)
        resolved = ToolCatalog().resolve(tool)
        tool_id = resolved["id"] if resolved else ""
        exact = tuple(sorted({
            item.name for item in self.functions
            if normalize_tool_name(item.name) == normalized
        }))
        if exact:
            return exact
        return tuple(sorted({
            item.name for item in self.functions
            if tool_id and tool_id in item.tool_ids
        }))

    def function_path(self, producer, consumer):
        adjacency = {}
        for edge in self.edges:
            adjacency.setdefault(edge.producer, set()).add(edge.consumer)
        return self._shortest_path((producer,), (consumer,), adjacency)

    @staticmethod
    def _shortest_path(starts, targets, adjacency):
        targets = set(targets)
        pending = [(item, (item,)) for item in starts]
        visited = set(starts)
        while pending:
            current, path = pending.pop(0)
            if current in targets:
                return list(path)
            for following in sorted(adjacency.get(current, ())):
                if following not in visited:
                    visited.add(following)
                    pending.append((following, (*path, following)))
        return []

    @staticmethod
    def _tool_labels(catalog):
        labels = {}
        for tool_id, contract in catalog.to_prompt_dict().get("tools", {}).items():
            values = (
                tool_id, contract.get("name", ""),
                *contract.get("aliases", []),
                *contract.get("diagnostic_markers", []),
            )
            labels[tool_id] = tuple(
                sorted({normalize_tool_name(value) for value in values if value})
            )
        return labels

    @classmethod
    def _inspect_function(cls, path, node, text, tool_labels):
        calls = set()
        config_fields = set()
        command_templates = set()
        file_operations = set()
        suffixes = set()
        evidence_text = [node.name]

        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                call_name = cls._name(child.func)
                if call_name:
                    calls.add(call_name)
                    if call_name in FILE_OPERATIONS or call_name.rsplit(".", 1)[-1] in {
                        "open", "glob", "rglob", "read", "write", "convert",
                        "copy", "copyfile", "read_csv",
                    }:
                        file_operations.add(call_name)
            elif isinstance(child, ast.Attribute):
                name = cls._name(child)
                if name.startswith("config."):
                    config_fields.add(name[7:])
            elif isinstance(child, (ast.Constant, ast.JoinedStr)):
                value = cls._literal_text(child)
                if value:
                    evidence_text.append(value)
                    suffixes.update(match.casefold() for match in FILE_SUFFIX.findall(value))
                    if isinstance(child, ast.JoinedStr) or cls._looks_like_command(value):
                        command_templates.add(cls._compact(value))

        normalized_evidence = normalize_tool_name(" ".join(evidence_text))
        exact_identifiers = {
            normalize_tool_name(node.name),
            *(normalize_tool_name(value.rsplit(".", 1)[-1]) for value in calls),
            *(normalize_tool_name(value) for value in config_fields),
        }
        tool_ids = {
            tool_id for tool_id, labels in tool_labels.items()
            if any(
                label and (
                    (len(label) >= 4 and label in normalized_evidence)
                    or label in exact_identifiers
                )
                for label in labels
            )
        }
        decorators = tuple(sorted(
            name for name in (cls._name(value) for value in node.decorator_list)
            if name
        ))
        parameters = tuple(
            argument.arg for argument in (
                *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs
            )
        )
        return ScientificFunction(
            path=path,
            name=node.name,
            line=node.lineno,
            parameters=parameters,
            decorators=decorators,
            calls=tuple(sorted(calls)),
            tool_ids=tuple(sorted(tool_ids)),
            configuration_fields=tuple(sorted(config_fields)),
            command_templates=tuple(sorted(command_templates)),
            file_operations=tuple(sorted(file_operations)),
            file_suffixes=tuple(sorted(suffixes)),
        )

    @classmethod
    def _dependency_edges(cls, path, function, known_definitions):
        assignments = {}
        edges = []
        calls = sorted(
            (node for node in ast.walk(function) if isinstance(node, ast.Call)),
            key=lambda node: (node.lineno, node.col_offset),
        )
        for call in calls:
            call_name = cls._name(call.func)
            if call_name.endswith(".append") and call.args:
                collection = call_name.rsplit(".", 1)[0]
                for source_name in cls._names(call.args[0]):
                    assignments.setdefault(collection, set()).update(
                        assignments.get(source_name, ())
                    )
            consumer = cls._local_call(call, known_definitions)
            if not consumer:
                continue
            dependencies = []
            for argument in call.args:
                dependencies.extend(
                    (name, "argument_flow") for name in cls._names(argument)
                )
            for keyword in call.keywords:
                mechanism = (
                    "parsl_inputs" if keyword.arg == "inputs"
                    else "argument_flow"
                )
                dependencies.extend(
                    (name, mechanism) for name in cls._names(keyword.value)
                )
            for dependency, mechanism in dependencies:
                for producer in assignments.get(dependency, ()):
                    edges.append(InterfaceEdge(
                        producer=producer,
                        consumer=consumer,
                        source_function=function.name,
                        path=path,
                        line=call.lineno,
                        mechanism=mechanism,
                    ))
            for argument in (*call.args, *(item.value for item in call.keywords)):
                for nested in ast.walk(argument):
                    if not isinstance(nested, ast.Call):
                        continue
                    producer = cls._local_call(nested, known_definitions)
                    if producer:
                        edges.append(InterfaceEdge(
                            producer=producer,
                            consumer=consumer,
                            source_function=function.name,
                            path=path,
                            line=call.lineno,
                            mechanism="nested_call",
                        ))
            target_names = cls._assignment_targets(call, function)
            for target in target_names:
                assignments.setdefault(target, set()).add(consumer)
        return edges

    @classmethod
    def _assignment_targets(cls, call, function):
        targets = set()
        for node in ast.walk(function):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is call:
                raw_targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in raw_targets:
                    targets.update(cls._names(target))
            elif isinstance(node, ast.Call) and call in node.args:
                name = cls._name(node.func)
                if name.endswith(".append"):
                    targets.add(name.rsplit(".", 1)[0])
        return targets

    @classmethod
    def _local_call(cls, call, known_definitions):
        name = cls._name(call.func)
        leaf = name.rsplit(".", 1)[-1]
        return leaf if leaf in known_definitions else ""

    @classmethod
    def _names(cls, node):
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, ast.Subscript):
            return cls._names(node.value)
        if isinstance(node, ast.Starred):
            return cls._names(node.value)
        if isinstance(node, ast.Attribute) and node.attr == "outputs":
            return cls._names(node.value)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return [name for item in node.elts for name in cls._names(item)]
        return []

    @staticmethod
    def _looks_like_command(value):
        compact = value.strip()
        return bool(compact and (
            compact.startswith(("cd ", "java ", "julia "))
            or " -" in compact
            or ";" in compact
        ))

    @staticmethod
    def _compact(value):
        return " ".join(value.split())[:500]

    @classmethod
    def _literal_text(cls, node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                elif isinstance(value, ast.FormattedValue):
                    parts.append("{value}")
            return "".join(parts)
        return ""

    @staticmethod
    def _name(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = ScientificInterfaceIndex._name(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        if isinstance(node, ast.Call):
            return ScientificInterfaceIndex._name(node.func)
        return ""
