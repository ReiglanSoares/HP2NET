
"""Deterministic renderer for HP2Net component workflows."""

import re


class RenderError(Exception):
    """Raised when a component chain cannot be rendered."""


def _function_name(raw_name):
    name = re.sub(r"\W+", "_", raw_name).strip("_").lower()
    if not name or name[0].isdigit():
        name = f"workflow_{name}"
    return name


def _step_name(step):
    if isinstance(step, str):
        return step
    if isinstance(step, dict):
        return step.get("name", "")
    return ""


def render_workflow(steps, knowledge, function_name):
    names = [_step_name(step) for step in steps]

    required = [
        "mrbayes",
        "root_nexus_consensus_tree",
        "aggregate_newick_trees",
        "build_phylonet_input",
        "phylonet",
    ]

    if names != required:
        raise RenderError(
            "The MVP renderer requires this component chain: "
            + " -> ".join(required)
        )

    artifacts = knowledge.get("artifacts", {})
    alignment = artifacts.get("nexus_alignment", {})
    alignment_directory = alignment.get("directory", "").strip("/")
    alignment_pattern = alignment.get("file_pattern")

    if not alignment_directory or not alignment_pattern:
        raise RenderError(
            "The nexus_alignment artifact must define directory and file_pattern."
        )

    lines = [
        "import glob",
        "import os",
        "from phyloflow_ai.operators.generated.root_nexus_consensus_tree import "
        "root_nexus_consensus_tree",
        "from phyloflow_ai.operators.generated.aggregate_newick_trees import "
        "aggregate_newick_trees",
        "from phyloflow_ai.operators.generated.build_phylonet_input import "
        "build_phylonet_input",
        "",
        f"def {_function_name(function_name)}(config, basedir, prepare_to_run):",
        "    work_dir = basedir['dir']",
        "    outgroup = basedir.get('outgroup')",
        "    if not outgroup:",
        "        raise ValueError('The HP2Net basedir does not define an outgroup.')",
        "",
        "    alignment_dir = os.path.join(work_dir, "
        + repr(alignment_directory) + ")",
        "    datalist = sorted(glob.glob(os.path.join(alignment_dir, "
        + repr(alignment_pattern) + ")))",
        "    if not datalist:",
        "        raise FileNotFoundError("
        "'No input alignments were found: ' + alignment_dir)",
        "",
        "    ret_mrbayes = []",
        "    for input_file in datalist:",
        "        ret_mrbayes.append(",
        "            apps.mrbayes(",
        "                basedir=basedir,",
        "                config=config,",
        "                input_file=input_file,",
        "                inputs=prepare_to_run,",
        "            )",
        "        )",
        "",
        "    wait_for_all(ret_mrbayes)",
        "",
        "    rooted_dir = os.path.join(work_dir, 'phyloflow_generated', 'rooted_trees')",
        "    os.makedirs(rooted_dir, exist_ok=True)",
        "    rooted_trees = []",
        "",
        "    for input_file in datalist:",
        "        consensus_file = os.path.join(",
        "            work_dir,",
        "            config.mrbayes_dir,",
        "            os.path.basename(input_file) + '.con.tre',",
        "        )",
        "        rooted_file = os.path.join(",
        "            rooted_dir,",
        "            os.path.basename(input_file) + '.tree',",
        "        )",
        "        rooted_trees.append(",
        "            root_nexus_consensus_tree(",
        "                input_file=consensus_file,",
        "                output_file=rooted_file,",
        "                outgroup=outgroup,",
        "            )",
        "        )",
        "",
        "    aggregated_dir = os.path.join(work_dir, 'phyloflow_generated')",
        "    os.makedirs(aggregated_dir, exist_ok=True)",
        "    aggregated_file = os.path.join(aggregated_dir, 'rooted_gene_trees.tre')",
        "    aggregate_newick_trees(",
        "        tree_files=rooted_trees,",
        "        output_file=aggregated_file,",
        "    )",
        "",
        "    phylonet_dir = os.path.join(work_dir, config.phylonet_dir)",
        "    os.makedirs(phylonet_dir, exist_ok=True)",
        "    phylonet_input = os.path.join(phylonet_dir, config.phylonet_input)",
        "    build_phylonet_input(",
        "        tree_file=aggregated_file,",
        "        output_file=phylonet_input,",
        "        max_reticulations=1,",
        "        search_replicates=int(getattr(config, 'phylonet_runs', 1000)),",
        "        parallelism=int(config.phylonet_threads),",
        "    )",
        "",
        "    ret_phylonet = apps.phylonet(",
        "        basedir=basedir,",
        "        config=config,",
        "        input_file=phylonet_input,",
        "        inputs=ret_mrbayes,",
        "    )",
        "",
        "    return [ret_phylonet]",
    ]

    return "\n".join(lines) + "\n"
