"""Bind the registered quartet calculator to the HP2NET source apps."""

import ast
from pathlib import Path

from .execution_plan import tree_collection_tasks
from .tool_catalog import ToolCatalog


TASK = "calculate_quartet_cf"
SCRIPT = "scripts/snaq.jl"
TEMPLATE = Path(__file__).resolve().parents[2] / "plugins/templates/snaq_legacy.jl"
EDGES = (
    ("setup_tree_output", TASK),
    (TASK, "setup_qmc_data"),
    ("setup_qmc_data", "quartet_maxcut"),
    ("quartet_maxcut", "setup_qmc_output"),
    (TASK, "snaq"),
    ("setup_qmc_output", "snaq"),
)


def bind_plan(value, index):
    if index is None:
        return
    project = value["project_contract"]
    steps = project.get("artifact_dag", {}).get("steps", [])
    if not {"quartet_cf", "quartet_maxcut", "snaq"} <= {
        step["plugin_id"] for step in steps
    } or SCRIPT not in value.get("output_paths", ()):
        return
    catalog = ToolCatalog()
    producers = [
        tool for tool in catalog.selected(value["steps"])
        if tool.get("collection_config") and tool.get("per_locus_trees_path")
    ]
    if len(producers) != 1:
        return
    producer = producers[0]
    branch = producer["id"] + "_snaq"
    roles = value.get("role_default_sources", {})
    caller = roles.get("workflow_entrypoint", "parsl_workflow.py")
    provider = roles.get("scientific_apps", "apps.py")
    indexed = {item.path: item for item in index.files}
    apps, workflow = indexed.get(provider), indexed.get(caller)
    required = {name for pair in EDGES for name in pair} | {
        producer["functions"][0], "create_folders", "setup_phylip_data",
    }
    if (
        not apps or not workflow or not (required - {TASK}) <= set(apps.definitions)
        or not {"main", "prepare_to_run", branch} <= set(workflow.definitions)
    ):
        return
    project["quartet_binding"] = {
        "caller": caller, "provider": provider, "branch": branch,
        "producer_tool": producer["id"], "axis": producer["workload"]["value"],
        "collection_config": producer["collection_config"],
        "generated_app": TASK,
        "parsl_edges": [list(edge) for edge in (
            (producer["functions"][0], "setup_tree_output"), *EDGES
        )],
    }
    for step in steps:
        if step["plugin_id"] == "quartet_cf":
            step["source_calls"] = [TASK]
            step["output_file"] = "concordance.csv"
    _bind_execution_tasks(steps, producer, catalog.resolve("snaq")["execution_tasks"][0])
    interfaces = project.get("generated_interfaces", [])
    replaced = {
        item["function"] for item in interfaces
        if item.get("producer_function") == producer["functions"][0]
        and item.get("consumer_function") == "quartet_maxcut"
    }
    project["generated_interfaces"] = [
        item for item in interfaces if item["function"] not in replaced
    ]
    contracts = value["file_contracts"]
    app_contract = contracts[provider]
    for field in ("required_functions", "preserve"):
        app_contract[field] = sorted((set(app_contract.get(field, ())) - replaced) | required)
    for field in ("forbidden_functions", "remove"):
        if field in app_contract:
            app_contract[field] = [name for name in app_contract[field] if name not in required]
    for field in ("allowed_module_calls", "required_module_calls"):
        calls = contracts[caller].setdefault(field, {})
        calls["apps"] = sorted((set(calls.get("apps", ())) - replaced) | required)
    loader = roles.get("configuration_loader", "bioconfig.py")
    if loader in contracts:
        attributes = set(contracts[loader].get("required_config_attributes", ()))
        contracts[loader]["required_config_attributes"] = sorted(
            attributes | set(producer["collection_config"])
        )


def _bind_execution_tasks(steps, producer, snaq_task):
    """Annotate the source implementations with their file-based interfaces."""
    external, (inference, collection) = tree_collection_tasks(producer, declared=True)
    qmc_dir = "{config.quartet_maxcut_dir}"

    def port(artifact, delivery="wait_then_read_path"):
        return {"artifact": artifact, "delivery": delivery}

    def file(artifact, path, *, declared=False):
        result = {"artifact": artifact, "path": path, "kind": "file"}
        if declared:
            result["declaration"] = "task_output"
        return result

    by_plugin = {
        producer["plugin_id"]: [inference],
        "aggregate_gene_trees": [collection],
        "quartet_cf": [{
            "id": TASK,
            "config_folders": ["quartet_maxcut_dir"],
            "inputs": {"gene_trees": port("gene_tree_collection", "file_future")},
            "outputs": {"table": file(
                "quartet_concordance_factors", f"{qmc_dir}/concordance.csv", declared=True
            )},
        }],
        "quartet_maxcut": [
            {
                "id": "setup_qmc_data",
                "inputs": {"table": port("quartet_concordance_factors", "file_future")},
                "outputs": {
                    "quartets": file("maxcut_quartets", qmc_dir + "/{dataset.name}.txt"),
                    "labels": file("maxcut_taxon_labels", qmc_dir + "/{dataset.name}.json"),
                },
            },
            {
                "id": "quartet_maxcut",
                "inputs": {"quartets": port("maxcut_quartets")},
                "outputs": {"unlabelled": file("maxcut_tree", qmc_dir + "/{dataset.name}.tre")},
            },
            {
                "id": "setup_qmc_output",
                "inputs": {"tree": port("maxcut_tree"), "labels": port("maxcut_taxon_labels")},
                "outputs": {"starting_tree": file(
                    "initial_species_tree", f"{qmc_dir}/initial.newick", declared=True
                )},
            },
        ],
        "snaq": [{
            **snaq_task,
            "inputs": {
                "concordance": port("quartet_concordance_factors", "file_future"),
                "starting_tree": port("initial_species_tree", "file_future"),
            },
            "outputs": {"network": file(
                "phylogenetic_network", "{config.snaq_dir}/snaq_network_h{item}.newick"
            )},
        }],
    }
    for step in steps:
        plugin_id = step["plugin_id"]
        if plugin_id in by_plugin:
            step["execution_tasks"] = by_plugin[plugin_id]
            step["source_calls"] = [task["id"] for task in by_plugin[plugin_id]]
        if plugin_id == producer["plugin_id"]:
            step["execution_external_artifacts"] = external


def covers_gap(profile, gap):
    binding = profile.project_contract.get("quartet_binding")
    if not binding:
        return False
    catalog = ToolCatalog()
    producer = catalog.resolve(gap.get("producer_tool", "")) or {}
    consumer = catalog.resolve(gap.get("consumer_tool", "")) or {}
    return producer.get("id") == binding["producer_tool"] and consumer.get("id") == "quartet_maxcut"


def render_workflow(source, helpers, binding):
    """Retain the legacy entrypoint as a fallback for older plans."""
    tree = ast.parse(source)
    definitions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    branch = definitions[binding["branch"]]
    directory, filename = binding["collection_config"]
    slot = next(i for i, node in enumerate(branch.body) if "apps.astral(" in ast.unparse(node))
    branch.body[slot:slot + 1] = ast.parse(f"""
collection = File(os.path.join(basedir['dir'], bio_config.{directory}, bio_config.{filename}))
quartet_dir = os.path.join(basedir['dir'], bio_config.quartet_maxcut_dir)
cf = apps.{TASK}(basedir, bio_config, inputs=[ret_sad, collection],
                  outputs=[File(os.path.join(quartet_dir, 'concordance.csv'))])
quartets = apps.setup_qmc_data(basedir, bio_config, inputs=[cf.outputs[0]])
qmc = apps.quartet_maxcut(basedir, bio_config, inputs=[quartets])
initial = apps.setup_qmc_output(basedir, bio_config, inputs=[qmc],
                               outputs=[File(os.path.join(quartet_dir, 'initial.newick'))])
""").body
    for node in ast.walk(branch):
        if isinstance(node, ast.keyword) and node.arg == "inputs" and ast.unparse(node.value) == "[ret_ast]":
            node.value = ast.parse("[cf.outputs[0], initial.outputs[0]]", mode="eval").body
    branch.body.insert(0, ast.parse("wait_for_all(prepare_to_run)").body[0])
    prep = definitions["prepare_to_run"]
    loop = next(node for node in prep.body if isinstance(node, ast.For))
    slot = next(i for i, node in enumerate(loop.body)
                if isinstance(node, ast.If) and "quartet_maxcut_dir" in ast.unparse(node))
    loop.body[slot:slot + 1] = ast.parse(
        f"folder_list = [config.{directory}, config.quartet_maxcut_dir, config.snaq_dir]"
    ).body
    main = definitions["main"]
    loop = next(node for node in main.body if isinstance(node, ast.For))
    slot = next(i for i, node in enumerate(loop.body) if isinstance(node, ast.If))
    loop.body[slot:slot + 1] = ast.parse(
        f"if (tree_method, network_method) != ({binding['axis']!r}, 'MPL'):\n"
        "    raise ValueError('Workload does not match the selected MaxCut composition')\n"
        f"r = {branch.name}(bio_config, basedir, prep)"
    ).body
    slot = next(i for i, node in enumerate(main.body)
                if isinstance(node, ast.If) and "apps.plot_networks(" in ast.unparse(node))
    main.body[slot:slot + 1] = main.body[slot].orelse
    circular_list = next(node for node in ast.parse(helpers).body
                         if isinstance(node, ast.ClassDef) and node.name == "CircularList")
    tree.body = ast.parse("from typing import Any\nfrom parsl.data_provider.files import File").body + [
        node for node in tree.body
        if not (isinstance(node, ast.ImportFrom) and node.module == "utils")
        and (not isinstance(node, ast.FunctionDef) or node in (branch, prep, main))
    ]
    tree.body.insert(tree.body.index(branch), circular_list)
    return ast.unparse(tree) + "\n"


def render_apps(source):
    tree = ast.parse(source)
    defs = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    prepare = defs["setup_qmc_data"]
    slot = next(i for i, node in enumerate(prepare.body)
                if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "bucky_folder")
    end = next(i for i in range(slot + 2, len(prepare.body))
               if isinstance(prepare.body[i], ast.Assign)
               and ast.unparse(prepare.body[i].targets[0]) == "quartets")
    prepare.body[slot:end] = ast.parse("""
table_filename = inputs[0].filepath
table = pd.read_csv(table_filename, dtype='string')
table = table.rename(columns={
    't1': 'taxon1', 't2': 'taxon2', 't3': 'taxon3', 't4': 'taxon4',
    'CF12_34': 'CF12.34', 'CF13_24': 'CF13.24', 'CF14_23': 'CF14.23',
})
required = {'taxon1', 'taxon2', 'taxon3', 'taxon4', 'CF12.34', 'CF13.24', 'CF14.23'}
missing = required - set(table.columns)
if missing or table.empty:
    raise ValueError(f'Invalid quartet table {table_filename}: missing columns {sorted(missing)} or empty data')
""").body
    for function in (prepare, defs["quartet_maxcut"]):
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Call) and ast.unparse(node.func) == "os.path.join"
                and len(node.args) == 2 and ast.unparse(node.args[0]) == "work_dir"
                and isinstance(node.args[1], ast.Constant) and node.args[1].value == "qmc"
            ):
                node.args[1] = ast.parse("config.quartet_maxcut_dir", mode="eval").body
    output = defs["setup_qmc_output"]
    output.body[-1:-1] = ast.parse(
        "with open(outputs[0].filepath, 'w') as result:\n"
        "    result.write(parsed.rstrip() + '\\n')"
    ).body
    defs["snaq"].body = ast.parse("""
import os
import shlex
script = os.path.join(config.script_dir, config.snaq)
output_dir = os.path.join(basedir['dir'], config.snaq_dir)
return shlex.join(['julia', script, 'run', inputs[0].filepath, inputs[1].filepath,
                   output_dir, str(config.snaq_threads), str(hmax),
                   str(config.snaq_runs), str(seed if seed is not None else 12345)])
""").body
    return ast.unparse(tree) + """

@parsl.bash_app(executors=['single_partition'])
def calculate_quartet_cf(basedir, config, inputs=[], outputs=[],
                         stderr=parsl.AUTO_LOGNAME, stdout=parsl.AUTO_LOGNAME):
    import os
    import shlex

    script = os.path.join(config.script_dir, config.snaq)
    command = ['julia', script, 'cf', inputs[-1].filepath, outputs[0].filepath]
    if basedir.get('mapping'):
        command.append(basedir['mapping'])
    return shlex.join(command)
"""
