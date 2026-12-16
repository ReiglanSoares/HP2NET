"""Render the scientific tasks of an execution plan as Parsl submissions."""

import ast
from pathlib import PurePosixPath
from string import Formatter


def _path_expression(template):
    path = PurePosixPath(template)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Expected a dataset-relative artifact path: {template!r}")
    values = []
    for literal, field, format_spec, conversion in Formatter().parse(template):
        if literal:
            values.append(ast.Constant(literal))
        if field is None:
            continue
        if field.startswith("config.") and field[7:].isidentifier():
            expression = f"bio_config.{field[7:]}"
        elif field == "dataset.name":
            expression = "os.path.basename(basedir['dir'])"
        elif field == "dataset.tree_method":
            expression = "basedir['tree_method']"
        elif field == "item":
            expression = "item"
        else:
            raise ValueError(f"Unsupported artifact path field: {field!r}")
        if format_spec or conversion:
            raise ValueError(f"Unsupported artifact path format: {template!r}")
        values.append(ast.FormattedValue(value=ast.parse(expression, mode="eval").body, conversion=-1))
    return f"os.path.join(basedir['dir'], {ast.unparse(ast.JoinedStr(values=values))})"


def render_workflow(plan, helpers):
    """Render an HP2NET-compatible entrypoint from the plan's lifecycle."""
    entrypoint = plan["entrypoint"]
    loader = PurePosixPath(entrypoint["loader"]).stem
    infra = PurePosixPath(entrypoint["infrastructure"]).stem
    preparation = entrypoint["preparation"]
    provider = PurePosixPath(preparation["file"]).stem
    input_app, folders_app = preparation["input_app"], preparation["folders_app"]
    modules = {provider, *(PurePosixPath(task["implementation"]["file"]).stem
                           for task in plan["tasks"])}
    folders = entrypoint["config_folders"]
    if not all(name.isidentifier() for name in (
        loader, infra, input_app, folders_app, *modules, *folders,
    )):
        raise ValueError("Invalid identifiers in the Parsl entrypoint contract.")
    axes = tuple(entrypoint["workload_axes"])
    if len(axes) != 2:
        raise ValueError("Expected tree and network workload axes.")
    imports = "\n".join(f"import {module}" for module in sorted(modules | {loader}))
    branch = entrypoint["branch"]
    throttle = ""
    if any(task.get("parsl_throttle") for task in plan["tasks"]):
        try:
            helper = next(
                node for node in ast.parse(helpers).body
                if isinstance(node, ast.ClassDef) and node.name == "CircularList"
            )
        except StopIteration as error:
            raise ValueError("The source has no CircularList task throttling helper.") from error
        throttle = ast.unparse(helper) + "\n\n\n"
    folder_list = ", ".join(f"config.{folder}" for folder in folders)
    plot_app = entrypoint.get("plot_app")
    final_wait = "wait_for_all(results)"
    if plot_app:
        if not plot_app.isidentifier():
            raise ValueError("Invalid plot app in the Parsl entrypoint contract.")
        final_wait = (
            "if bio_config.plot_networks:\n"
            f"            wait_for_all([{provider}.{plot_app}(bio_config, inputs=results)])\n"
            "        else:\n"
            "            wait_for_all(results)"
        )
    return f"""import argparse
import glob
import logging
import math
import os
from typing import Any

import parsl
from parsl.data_provider.files import File
from {infra} import workflow_config, wait_for_all
{imports}

logging.basicConfig(level=logging.CRITICAL)


{throttle}{render_scientific_branch(branch, plan)}

def prepare_to_run(config):
    for basedir in config.workload:
        axes = basedir["tree_method"], basedir["network_method"]
        if axes != {axes!r}:
            raise ValueError(f"Workload {{axes!r}} does not match the selected composition.")
    futures = []
    prepared_dirs = set()
    for basedir in config.workload:
        if basedir["dir"] in prepared_dirs:
            continue
        prepared_dirs.add(basedir["dir"])
        futures.append({provider}.{input_app}(basedir, config))
        futures.append({provider}.{folders_app}(basedir, config, folders=[{folder_list}]))
    return futures


def main(**kwargs):
    settings = kwargs.get("config_file")
    workload = kwargs.get("workload_file")
    if settings is None:
        settings = "default.ini"
    factory_kwargs = {{}} if workload is None else {{"custom_workload": workload}}
    bio_config = {loader}.ConfigFactory(settings, **factory_kwargs).build_config()
    dfk = parsl.load(workflow_config(bio_config, **kwargs))
    try:
        prep = prepare_to_run(bio_config)
        results = []
        for basedir in bio_config.workload:
            results.extend({branch}(bio_config, basedir, prep))
        {final_wait}
    finally:
        dfk.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the generated workflow.")
    parser.add_argument("-s", "--settings")
    parser.add_argument("-w", "--workload")
    parser.add_argument("-r", "--runinfo")
    parser.add_argument("-m", "--maxworkers", type=int)
    args = parser.parse_args()
    main(config_file=args.settings, workload_file=args.workload,
         max_workers=args.maxworkers, runinfo=args.runinfo)
"""


def _loop_source(task):
    loop = task["foreach"]
    if loop.get("input"):
        return "artifact", task["inputs"][loop["input"]]["from"]
    return "config", loop.get("config")


def render_scientific_branch(name, plan):
    """Render a branch with the existing HP2NET app calling convention."""
    if not name.isidentifier() or plan.get("schema_version") != 1 or not plan["tasks"]:
        raise ValueError("Expected a named branch and a nonempty version 1 execution plan.")
    tasks = {task["id"]: task for task in plan["tasks"]}
    names = {task_id: f"task_{index}" for index, task_id in enumerate(tasks)}
    used = {
        port["from"]["task"]
        for task in tasks.values() for port in task["inputs"].values()
        if "task" in port["from"]
    }
    keyed = {
        port["from"]["task"]
        for task in tasks.values() for port in task["inputs"].values()
        if port.get("match") == "same_item"
    }
    lines = [f"def {name}(bio_config, basedir, prepare_to_run):", "    wait_for_all(prepare_to_run)"]
    submitted = set()
    item_collections = {}
    for task_id, task in tasks.items():
        variable = names[task_id]
        loop = task.get("foreach")
        if task_id in keyed and not loop:
            raise ValueError(f"Task {task_id!r} needs a loop for same-item matching.")
        symbol = task["implementation"]["symbol"]
        module = PurePosixPath(task["implementation"]["file"]).stem
        if not symbol.isidentifier() or not module.isidentifier():
            raise ValueError(f"Invalid Parsl implementation for {task_id!r}.")
        dependencies = []
        path_arguments = []
        items = None
        for port_name, port in task["inputs"].items():
            delivery = port["delivery"]
            if delivery not in {"path_argument", "file_path_argument", "file_future", "wait_then_read_path"}:
                raise ValueError(f"Unsupported delivery for {task_id}.{port_name}: {delivery!r}.")
            link = port["from"]
            producer = link.get("task")
            if producer and producer not in submitted:
                raise ValueError(f"Task {task_id!r} refers to an unscheduled producer: {producer!r}.")
            if delivery == "path_argument":
                if not loop or loop.get("input") != port_name:
                    raise ValueError(f"Path input {task_id}.{port_name} must declare its loop.")
                artifact = (
                    tasks[producer]["outputs"][link["output"]]
                    if producer else plan["external_artifacts"][link["output"]]
                )
                if artifact["kind"] != "file_set":
                    raise ValueError(f"Loop input {task_id}.{port_name} must be a set of files.")
                collection_id = (producer, link["output"])
                if collection_id not in item_collections:
                    if producer:
                        prerequisite = names[producer]
                        wait_on = prerequisite if tasks[producer].get("foreach") else f"[{prerequisite}]"
                        lines.append(f"    wait_for_all({wait_on})")
                    collection = f"items_{len(item_collections)}"
                    lines.append(f"    {collection} = glob.glob({_path_expression(artifact['path'])})")
                    item_collections[collection_id] = collection
                items = item_collections[collection_id]
            elif delivery == "file_path_argument":
                argument = port.get("argument", "")
                artifact = (
                    tasks[producer]["outputs"][link["output"]]
                    if producer else plan["external_artifacts"][link["output"]]
                )
                if not argument.isidentifier() or artifact["kind"] != "file":
                    raise ValueError(f"Expected a named file argument for {task_id}.{port_name}.")
                path_arguments.append(f"{argument}={_path_expression(artifact['path'])}")
            if producer:
                reference = names[producer]
                if port.get("match") == "same_item":
                    if not loop or producer not in keyed:
                        raise ValueError(f"Invalid same-item dependency in {task_id}.{port_name}.")
                    if _loop_source(task) != _loop_source(tasks[producer]):
                        raise ValueError(f"Same-item tasks must iterate the same artifact in {task_id}.{port_name}.")
                    reference += "_by_item[item]"
                elif delivery == "file_future":
                    outputs = [
                        name for name, output in tasks[producer]["outputs"].items()
                        if output.get("declaration") == "task_output"
                    ]
                    if tasks[producer].get("foreach") or link["output"] not in outputs:
                        raise ValueError(f"Expected a single declared file for {task_id}.{port_name}.")
                    reference += f".outputs[{outputs.index(link['output'])}]"
                elif tasks[producer].get("foreach"):
                    reference = "*" + reference
                if reference not in dependencies:
                    dependencies.append(reference)

        arguments = ["basedir", "bio_config", *path_arguments]
        inputs = f"[{', '.join(dependencies)}]" if dependencies else "prepare_to_run"
        arguments.append(f"inputs={inputs}")
        outputs = [
            f"File({_path_expression(output['path'])})" for output in task["outputs"].values()
            if output.get("declaration") == "task_output"
        ]
        if outputs:
            arguments.append(f"outputs=[{', '.join(outputs)}]")

        indent = "    "
        if loop:
            argument = loop.get("argument")
            if (argument is None and loop.get("input")) or (
                argument is not None and not argument.isidentifier()
            ):
                raise ValueError(f"Invalid loop argument for task {task_id!r}.")
            setting = loop.get("config")
            if setting and setting.isidentifier():
                items = f"bio_config.{setting}"
            if not items:
                raise ValueError(f"No item collection for task {task_id!r}.")
            lines.append(f"    {variable} = []")
            if task_id in keyed:
                lines.append(f"    {variable}_by_item = {{}}")
            scheduling = task.get("parsl_throttle")
            if scheduling:
                fields = [scheduling[key] for key in ("cores", "nodes", "threads")]
                if not all(field.isidentifier() for field in fields):
                    raise ValueError(f"Invalid worker configuration for {task_id!r}.")
                cores, nodes, threads = (f"bio_config.{field}" for field in fields)
                lines.append(f"    {variable}_pool = CircularList(math.floor({cores} * {nodes} / int({threads})))")
                arguments.append(f"next_pipe={variable}_pool.next()")
            lines.append(f"    for item in {items}:")
            indent += "    "
            if argument:
                arguments.append(f"{argument}=item")
            future = (
                f"{variable}_by_item[item]" if task_id in keyed else f"{variable}_future"
            )
            lines.append(f"{indent}{future} = {module}.{symbol}({', '.join(arguments)})")
            if scheduling:
                lines.append(f"{indent}{variable}_pool.current({future})")
            lines.append(f"{indent}{variable}.append({future})")
        else:
            lines.append(f"{indent}{variable} = {module}.{symbol}({', '.join(arguments)})")
        submitted.add(task_id)
    results = [
        ("*" if task.get("foreach") else "") + names[task_id]
        for task_id, task in tasks.items() if task_id not in used
    ]
    lines.append(f"    return [{', '.join(results)}]")
    return "\n".join(lines) + "\n"
