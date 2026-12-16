"""Resolve task ports into explicit file handoffs independently of the executor."""

from copy import deepcopy
from pathlib import PurePosixPath


def build_execution_plan(tasks, external_artifacts):
    """Bind each input to exactly one external or produced artifact."""
    by_id = {task["id"]: task for task in tasks}
    if len(by_id) != len(tasks):
        raise ValueError("Execution plan contains duplicate task IDs.")
    producers = {
        artifact: {"output": artifact} for artifact in external_artifacts
    }
    for task in tasks:
        for output, spec in task["outputs"].items():
            artifact = spec["artifact"]
            if artifact in producers:
                raise ValueError(f"Execution artifact {artifact!r} has more than one producer.")
            producers[artifact] = {"task": task["id"], "output": output}

    dependencies = {}
    bound = {}
    for task in tasks:
        task_id = task["id"]
        bindings = {}
        for port, spec in task["inputs"].items():
            artifact = spec["artifact"]
            if artifact not in producers:
                raise ValueError(
                    f"Execution input {task_id}.{port} has no producer for {artifact!r}."
                )
            bindings[port] = {**spec, "from": producers[artifact]}
        dependencies[task_id] = {
            binding["from"]["task"] for binding in bindings.values()
            if "task" in binding["from"]
        }
        bound[task_id] = {**task, "inputs": bindings}

    ordered = []
    emitted = set()
    while len(ordered) < len(tasks):
        ready = [
            task_id for task_id in by_id
            if task_id not in emitted and dependencies[task_id] <= emitted
        ]
        if not ready:
            raise ValueError("Execution plan contains cyclic task dependencies.")
        ordered.extend(bound[task_id] for task_id in ready)
        emitted.update(ready)
    return {
        "schema_version": 1,
        "scope": "scientific_tasks",
        "external_artifacts": deepcopy(external_artifacts),
        "tasks": deepcopy(ordered),
    }


def task_edges(plan):
    """Project file handoffs onto task dependencies for a source comparison."""
    return {
        (port["from"]["task"], task["id"])
        for task in plan["tasks"] for port in task["inputs"].values()
        if "task" in port["from"]
    }


def tree_collection_tasks(producer, *, declared=False):
    """Describe the source tree inference and collection apps."""
    directory, collection = producer["collection_config"]
    symbol = producer["functions"][0]
    output = {
        "artifact": "gene_tree_collection",
        "path": f"{{config.{directory}}}/{{config.{collection}}}",
        "kind": "file",
    }
    if declared:
        output["declaration"] = "task_output"
    return {
        "phylip_alignments": {"path": "input/phylip/*.phy", "kind": "file_set"}
    }, [
        {
            "id": symbol, "config_folders": [directory],
            "inputs": {"alignment": {"artifact": "phylip_alignments", "delivery": "path_argument"}},
            "foreach": {"input": "alignment", "argument": "input_file"},
            "parsl_throttle": {
                "cores": "workflow_core", "nodes": "workflow_node", "threads": f"{symbol}_threads",
            },
            "outputs": {"locus_trees": {
                "artifact": "best_gene_tree", "path": producer["per_locus_trees_path"],
                "kind": "file_set",
            }},
        },
        {
            "id": "setup_tree_output",
            "inputs": {"locus_trees": {"artifact": "best_gene_tree", "delivery": "wait_then_read_path"}},
            "outputs": {"collection": output},
        },
    ]


def _attach_parsl_entrypoint(plan, value, provider):
    """Describe the HP2NET lifecycle separately from the scientific tasks."""
    roles = value.get("role_default_sources", {})
    suffix = value.get("workload_suffix", "")
    axes = suffix.split("|")
    if len(axes) != 2 or not all(axes):
        return
    contracts = value.get("file_contracts", {})
    caller = roles.get("workflow_entrypoint", "parsl_workflow.py")
    module = PurePosixPath(provider).stem
    allowed = contracts.get(caller, {}).get("allowed_module_calls", {}).get(module, ())
    if not {"setup_phylip_data", "create_folders"} <= set(allowed):
        return
    caller_contract = contracts[caller]
    required = set(caller_contract.get("required_functions", ())) or {
        name for name in caller_contract.get("preserve", ()) if name.isidentifier()
    }
    branches = required - {"main", "prepare_to_run", "CircularList"}
    if len(branches) > 1:
        return
    plan["entrypoint"] = {
        "file": caller,
        "loader": roles.get("configuration_loader", "bioconfig.py"),
        "infrastructure": roles.get("infrastructure", "infra_manager.py"),
        "preparation": {
            "file": provider, "input_app": "setup_phylip_data", "folders_app": "create_folders",
        },
        "branch": next(iter(branches), "run_scientific_tasks"),
        "workload_axes": axes,
        "config_folders": list(dict.fromkeys(
            folder for task in plan["tasks"] for folder in task.get("config_folders", ())
        )),
    }
    if "plot_networks" in allowed:
        plan["entrypoint"]["plot_app"] = "plot_networks"


def _bind_bootstrap_collection(
    tree_tasks, tasks, producer, collection_directory, astral, snaq, source_bindings
):
    """Bind the source apps' bootstrap pass and SNaQ's in-process concordance calculation."""
    bootstrap = astral["execution_bootstrap_collection"]
    output_directory = f"{{config.{astral['interface_output_directory']}}}/{collection_directory}"
    inference, collection = tree_tasks
    inference["outputs"]["bootstraps"] = {
        "artifact": "raw_bootstrap_trees",
        "path": producer["per_locus_bootstraps_path"],
        "kind": "file_set",
    }
    collection["inputs"]["bootstraps"] = {
        "artifact": "raw_bootstrap_trees", "delivery": "wait_then_read_path",
    }
    collection["outputs"]["bootstraps"] = {
        "artifact": "per_locus_bootstrap_trees",
        "path": f"{collection_directory}/{bootstrap['files']}",
        "kind": "file_set",
    }
    astral_task = tasks["astral"]
    astral_task["inputs"] = {
        **astral_task["inputs"],
        "bootstrap_trees": {
            "artifact": "per_locus_bootstrap_trees", "delivery": "wait_then_read_path",
        },
    }
    astral_task["outputs"] = {
        "species_tree": {
            **astral_task["outputs"]["species_tree"],
            "path": f"{output_directory}/{{config.astral_output}}",
        },
        "bootstrap_manifest": {
            "artifact": "bootstrap_file_manifest",
            "path": f"{output_directory}/{bootstrap['manifest']}",
            "kind": "file",
        },
    }
    internal = snaq["execution_internal_transforms"]["quartet_cf"]
    snaq_task = tasks["snaq"]
    inputs = snaq_task["inputs"]
    snaq_task["inputs"] = {
        **{name: port for name, port in inputs.items() if name != internal["port"]},
        "gene_trees": {
            "artifact": internal["artifact"], "delivery": "wait_then_read_path",
        },
    }
    source_bindings["quartet_cf"] = ["snaq"]


def attach_execution_plan(value, catalog):
    """Bind covered artifact DAGs; leave other routes on their current path."""
    project = value["project_contract"]
    project.pop("execution_plan", None)
    artifact_dag = project.get("artifact_dag", {})
    if artifact_dag.get("status") != "complete":
        return
    steps = artifact_dag["steps"]
    planned_plugins = {step["plugin_id"] for step in steps}
    provider = value.get("role_default_sources", {}).get("scientific_apps", "apps.py")
    required = set(value.get("file_contracts", {}).get(provider, {}).get("required_functions", ()))
    tasks_by_id = {}
    external = {}
    capability_ids = [
        step["plugin_id"] for step in steps
    ] + list(project.get("auxiliary_tools", []))
    tool_contracts = {tool_id: catalog.resolve(tool_id) for tool_id in capability_ids}
    for tool in tool_contracts.values():
        if not tool:
            continue
        external.update(tool.get("execution_external_artifacts", {}))
        for task in tool.get("execution_tasks", []):
            if task["id"] in required:
                tasks_by_id[task["id"]] = {**task, "implementation": {"file": provider, "symbol": task["id"]}}
    for step in steps:
        external.update(step.get("execution_external_artifacts", {}))
        for task in step.get("execution_tasks", []):
            if task["id"] in required:
                tasks_by_id[task["id"]] = {
                    **task, "implementation": {"file": provider, "symbol": task["id"]},
                }

    source_bindings = {}
    rooted_collection = "root_tree" in required
    astral = tool_contracts.get("astral") or {}
    snaq = tool_contracts.get("snaq") or {}
    native_bootstraps = (
        {"astral", "snaq"} <= tasks_by_id.keys()
        and "quartet_cf" in planned_plugins
        and not any(
            step["plugin_id"] == "quartet_cf" and step.get("execution_tasks")
            for step in steps
        )
        and astral.get("execution_bootstrap_collection")
        and "quartet_cf" in snaq.get("execution_internal_transforms", {})
    )
    if (
        "aggregate_gene_trees" in planned_plugins
        and "setup_tree_output" in required
        and (rooted_collection or native_bootstraps)
    ):
        producers = [
            tool for tool in tool_contracts.values()
            if tool and tool.get("collection_config") and tool.get("per_locus_trees_path")
            and (not rooted_collection or tool.get("rooted_collection_config"))
            and (not native_bootstraps or tool.get("per_locus_bootstraps_path"))
            and tool["functions"][0] in required
        ]
        if len(producers) == 1:
            producer = producers[0]
            phylip, tree_tasks = tree_collection_tasks(producer)
            external.update(phylip)
            directory = f"{{config.{producer['collection_config'][0]}}}"
            source_bindings["aggregate_gene_trees"] = ["setup_tree_output"]
            if native_bootstraps:
                _bind_bootstrap_collection(
                    tree_tasks, tasks_by_id, producer, directory, astral, snaq, source_bindings
                )
            if rooted_collection:
                tree_tasks[-1]["outputs"]["collection"]["artifact"] = "unrooted_gene_tree_collection"
                rooted_path = f"{directory}/{{config.{producer['rooted_collection_config']}}}"
                tree_tasks.append({
                    "id": "root_tree",
                    "inputs": {"trees": {
                        "artifact": "unrooted_gene_tree_collection", "delivery": "wait_then_read_path",
                    }},
                    "outputs": {"rooted": {
                        "artifact": "gene_tree_collection", "path": rooted_path, "kind": "file",
                    }},
                })
                source_bindings["aggregate_gene_trees"].append("root_tree")
            for task in tree_tasks:
                tasks_by_id[task["id"]] = {
                    **task, "implementation": {"file": provider, "symbol": task["id"]},
                }

    adapters_by_plugin = {}
    for interface in project.get("generated_interfaces", []):
        transformations = interface.get("artifact_transformations", [])
        if len(transformations) != 1:
            continue
        transformation = transformations[0]
        plugin_id = transformation["plugin_id"]
        if plugin_id not in planned_plugins:
            continue
        ports = transformation.get("ports", {})
        inputs, outputs = ports.get("inputs", []), ports.get("outputs", [])
        consumer = catalog.resolve(interface.get("consumer_tool", "")) or {}
        producer = catalog.resolve(interface.get("producer_tool", "")) or {}
        directory = consumer.get("interface_output_directory") or producer.get("interface_output_directory")
        if not directory or len(inputs) != 1 or len(outputs) != 1:
            continue
        input_port, output_port = inputs[0], outputs[0]
        template = output_port.get("path_template", "")
        if not template.startswith("{output_dir}/"):
            continue
        task_id = interface["function"]
        if plugin_id in adapters_by_plugin:
            return  # Multiple instances need an explicit selection.
        adapters_by_plugin[plugin_id] = task_id
        tasks_by_id[task_id] = {
            "id": task_id,
            "implementation": {"file": interface["provider"], "symbol": task_id},
            "config_folders": [directory],
            "inputs": {input_port["name"]: {
                "artifact": input_port["data_type"], "delivery": "wait_then_read_path",
            }},
            "outputs": {output_port["name"]: {
                "artifact": output_port["data_type"],
                "path": template.replace("{output_dir}", "{config." + directory + "}", 1),
                "kind": "file",
                "declaration": "task_output",
            }},
        }
        reader_id = interface.get("artifact_input_app")
        if reader_id in tasks_by_id:
            reader = tasks_by_id[reader_id]
            reader["inputs"] = {
                name: {**spec, "delivery": "file_future"}
                if spec["artifact"] == output_port["data_type"] else spec
                for name, spec in reader["inputs"].items()
            }

    for step in steps:
        calls = source_bindings.get(step["plugin_id"], step.get("source_calls", []))
        if calls and all(call in tasks_by_id for call in calls):
            continue
        if step["plugin_id"] not in adapters_by_plugin:
            return
    if tasks_by_id:
        plan = build_execution_plan(list(tasks_by_id.values()), external)
        _attach_parsl_entrypoint(plan, value, provider)
        project["execution_plan"] = plan
