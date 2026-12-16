from __future__ import annotations

from .artifact_catalog import ArtifactCapability, ArtifactCatalog
from .capability_graph import CapabilityGraph
from .tool_catalog import ToolCatalog


class ArtifactCompositionPlanner:
    """Bridge rewrite requests to the canonical plugin artifact hypergraph."""

    def __init__(self, plugins=None, tools=None):
        self.plugins = plugins or ArtifactCatalog.from_manifests()
        self.tools = tools or ToolCatalog()

    def validate_artifact_connection(self, producer, consumer):
        """Reject a dependency when the required artifact cannot be recovered."""
        outputs = producer.get("artifact_outputs") or producer.get("produces", [])
        inputs = set(consumer.get("consumes", []))
        if not outputs or not inputs:
            return
        types = self.plugins.data_types.types
        if all(
            inputs.issubset(types.get(output, {}).get("cannot_recover", []))
            for output in outputs
        ):
            output_names = ", ".join(artifact.replace("_", " ") for artifact in outputs)
            input_names = ", ".join(artifact.replace("_", " ") for artifact in sorted(inputs))
            raise ValueError(
                f"The connection {producer['name']} -> {consumer['name']} "
                f"is incompatible. {producer['name']} produces {output_names}. "
                f"{consumer['name']} requires {input_names}. Recovering that input "
                "requires information absent from the producer's output. "
                f"Choose a workflow that supplies the required input to {consumer['name']}."
            )

    def validate_inference_inputs(self, tools, initial_artifacts=("sequence_alignment",)):
        """Require a selected producer for artifacts with a declared inference origin."""
        available = set(initial_artifacts)
        available.update(artifact for tool in tools for artifact in tool.get("produces", []))
        pending = [
            (tool["name"], artifact) for tool in tools
            for artifact in tool.get("consumes", [])
        ]
        plugins = self.plugins.all().values()
        checked = set()
        while pending:
            consumer, artifact = pending.pop(0)
            if artifact in available or artifact in checked:
                continue
            checked.add(artifact)
            producers = self.tools.producers_for(artifact)
            descriptor = self.plugins.data_types.types.get(artifact, {})
            requirement = descriptor.get("inference_requirement")
            if requirement:
                tree_tools = [
                    f"{tool['name']} produces {', '.join(tool['produces'])}."
                    for tool in tools
                    if tool.get("workload", {}).get("axis") == "tree"
                    and tool.get("produces")
                ]
                advice = ""
                if producers:
                    names = " or ".join(producer["name"] for producer in producers)
                    advice = (
                        f" Choose {names} to supply this input, or choose downstream "
                        "steps that accept the selected tool's output."
                    )
                details = " ".join([requirement, *tree_tools])
                raise ValueError(
                    "This composition cannot run with the selected tools. "
                    f"{consumer} requires {artifact}. {details}{advice}"
                )
            if len(producers) == 1 and producers[0].get("implicit_auxiliary"):
                producer = producers[0]
                producer_id = producer.get("plugin_id", producer["id"])
                alternative_exists = any(
                    plugin.plugin_id != producer_id and artifact in plugin.produces
                    for plugin in plugins
                )
                if not alternative_exists:
                    pending.extend(
                        (f"{consumer} uses {producer['name']}, which", required)
                        for required in producer.get("consumes", [])
                    )

    def plan(self, steps, initial_artifacts=("sequence_alignment",)):
        steps = tuple(steps)
        contracts_by_step = {
            str(step["id"]): self.tools.resolve(step.get("tool", ""))
            for step in steps if "id" in step
        }
        for step in steps:
            consumer = contracts_by_step.get(str(step.get("id", "")))
            for dependency in step.get("depends_on", []):
                producer = contracts_by_step.get(str(dependency))
                if producer and consumer:
                    self.validate_artifact_connection(producer, consumer)
        if all(self.tools.resolve(step.get("tool", "")) for step in steps):
            self.validate_inference_inputs(self.tools.selected(steps), initial_artifacts)
        requested = []
        unsupported = []
        plugins = ArtifactCatalog(data_types=self.plugins.data_types)
        for plugin in self.plugins.all().values():
            plugins.register(plugin)
        source_capabilities = self._source_capabilities(steps)
        for contract in source_capabilities.values():
            plugins.register(ArtifactCapability(
                plugin_id=contract["id"],
                runtime="source",
                kind="source_workflow",
                entrypoint=contract["functions"][-1],
                consumes=tuple(contract["consumes"]),
                produces=tuple(contract["artifact_outputs"]),
            ))
        for step in steps:
            contract = self.tools.resolve(step.get("tool", ""))
            plugin_id = contract.get("plugin_id") if contract else None
            if not plugin_id and contract and contract["id"] in source_capabilities:
                plugin_id = contract["id"]
            if not plugin_id:
                unsupported.append(str(step.get("tool", "")))
                continue
            requested.append(plugin_id)
        if unsupported:
            return {
                "status": "partial",
                "unsupported_tools": sorted(set(unsupported)),
                "initial_artifacts": list(initial_artifacts),
                "steps": [],
                "artifacts": [],
            }

        resolved = CapabilityGraph(plugins).resolve(
            initial_artifacts, requested, preferred_plugins=requested
        )
        requested_set = set(requested)
        artifacts = set(initial_artifacts)
        plan_steps = []
        for index, step in enumerate(resolved, 1):
            plugin = plugins.get(step.plugin_id)
            artifacts.update(step.consumes)
            artifacts.update(step.produces)
            tool = self.tools.resolve(step.plugin_id) or {}
            plan_steps.append({
                "id": f"artifact_step_{index:02d}_{step.plugin_id}",
                "plugin_id": step.plugin_id,
                "implicit": step.plugin_id not in requested_set,
                "kind": plugin.kind,
                "consumes": list(step.consumes),
                "produces": list(step.produces),
                "entrypoint": plugin.entrypoint,
                "source_calls": [*tool.get("functions", []), *tool.get("workflow_functions", [])],
                "source_template": plugin.source_template,
                "review_status": plugin.provenance.get(
                    "review_status", "candidate"
                ),
            })
        return {
            "status": "complete",
            "unsupported_tools": [],
            "initial_artifacts": list(initial_artifacts),
            "requested_plugins": requested,
            "steps": plan_steps,
            "artifacts": [
                {"artifact_id": artifact, **self.plugins.data_types.require(artifact)}
                for artifact in sorted(artifacts)
            ],
        }

    def _source_capabilities(self, steps):
        """Register selected source stages and their unambiguous source prerequisites."""
        outputs = {
            artifact for plugin in self.plugins.all().values() for artifact in plugin.produces
        }
        pending = [
            tool for tool in self.tools.selected(steps)
            if tool.get("artifact_outputs") and not tool.get("plugin_id")
        ]
        capabilities = {}
        while pending:
            tool = pending.pop()
            if tool["id"] in capabilities:
                continue
            capabilities[tool["id"]] = tool
            for artifact in tool["consumes"]:
                if artifact in outputs:
                    continue
                producers = self.tools.producers_for(artifact)
                if len(producers) == 1:
                    producer = producers[0]
                    if producer.get("artifact_outputs") and not producer.get("plugin_id"):
                        pending.append(producer)
        return capabilities

    def transformations_between(self, producer_tool, consumer_tool, plan):
        """Return implicit transformations on paths between the tool artifacts."""
        producer = self.tools.resolve(producer_tool) or {}
        consumer = self.tools.resolve(consumer_tool) or {}
        producer_id = producer.get("plugin_id") or producer.get("id")
        consumer_id = consumer.get("plugin_id") or consumer.get("id")
        steps = list(plan.get("steps", []))
        positions = {
            item["plugin_id"]: index for index, item in enumerate(steps)
        }
        if producer_id not in positions or consumer_id not in positions:
            return []
        start, end = positions[producer_id], positions[consumer_id]
        if start >= end:
            return []
        candidates = [
            item for item in steps[start + 1:end]
            if item.get("implicit") and item.get("kind") != "source_workflow"
        ]
        required = set(steps[end]["consumes"])
        feeds_consumer = set()
        for item in reversed(candidates):
            if required.intersection(item["produces"]):
                feeds_consumer.add(item["plugin_id"])
                required.update(item["consumes"])

        reachable = set(steps[start]["produces"])
        result = []
        for item in candidates:
            if (
                item["plugin_id"] not in feeds_consumer
                or not reachable.intersection(item["consumes"])
            ):
                continue
            reachable.update(item["produces"])
            plugin = self.plugins.get(item["plugin_id"])
            result.append({
                **dict(item),
                "description": plugin.description,
                "runtime": plugin.runtime,
                "ports": plugin.ports,
                "validation": plugin.validation,
                "known_issues": plugin.known_issues,
                "rewrite_contract": plugin.rewrite_contract,
                "provenance": plugin.provenance,
            })
        return result
