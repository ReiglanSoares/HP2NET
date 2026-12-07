
import ast
from contextlib import redirect_stderr, redirect_stdout
import inspect
import io
import json
import logging
import math
import os
import sys
from types import SimpleNamespace


class StubOS:
    path = os.path

    @staticmethod
    def makedirs(*args, **kwargs):
        return None


FAKE_FILES = ["/mock/file_a", "/mock/file_b"]
LOOP_COUNT = len(FAKE_FILES)

MOCK_CONFIG_VALUES = {
    "workflow_core": 4,
    "workflow_node": 1,
    "workload": "local",
    "tree_method": "raxml",
    "network_method": "MP",
    "plot_networks": False,
    "raxml_dir": "raxml",
    "iqtree_dir": "iqtree",
    "mrbayes_dir": "mrbayes",
    "mbsum_dir": "mbsum",
    "bucky_dir": "bucky",
    "astral_dir": "astral",
    "quartet_maxcut_dir": "quartet_maxcut",
    "snaq_dir": "snaq",
    "phylonet_dir": "phylonet",
    "raxml_threads": 1,
    "iqtree_threads": 1,
    "snaq_threads": 1,
    "phylonet_threads": 1,
    "snaq_hmax": ["0", "1"],
    "phylonet_hmax": ["0", "1"],
    "phylonet_input": "phylonet.nex",
    "phylonet_runs": 1000,
}


class MockConfig:
    def __init__(self):
        for name, value in MOCK_CONFIG_VALUES.items():
            setattr(self, name, value)


class StubApps:
    def __init__(self):
        self.trace = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            placeholder = f"<{name}#{len(self.trace)}>"
            self.trace.append({
                "app": name,
                "args": args,
                "kwargs": kwargs,
                "returns": placeholder,
            })
            return placeholder

        return call


class StubOperators:
    def __init__(self):
        self.trace = []

    def _record(self, name, *args, **kwargs):
        self.trace.append({
            "operator": name,
            "args": args,
            "kwargs": kwargs,
        })
        return f"<{name}#{len(self.trace) - 1}>"

    def root_nexus_consensus_tree(
        self,
        input_file,
        output_file,
        outgroup,
    ):
        self.trace.append({
            "operator": "root_nexus_consensus_tree",
            "input_file": input_file,
            "output_file": output_file,
            "outgroup": outgroup,
        })
        return output_file

    def aggregate_newick_trees(self, tree_files, output_file):
        self.trace.append({
            "operator": "aggregate_newick_trees",
            "tree_files": tree_files,
            "output_file": output_file,
        })
        return output_file

    def build_phylonet_input(
        self,
        tree_file,
        output_file,
        max_reticulations=1,
        search_replicates=1000,
        parallelism=4,
    ):
        self.trace.append({
            "operator": "build_phylonet_input",
            "tree_file": tree_file,
            "output_file": output_file,
            "max_reticulations": max_reticulations,
            "search_replicates": search_replicates,
            "parallelism": parallelism,
        })
        return output_file

    def root_nexus_tree_samples(self, *args, **kwargs):
        return self._record(
            "root_nexus_tree_samples",
            *args,
            **kwargs,
        )


def _load_workflow_function(code_str):
    tree = ast.parse(code_str)

    tree.body = [
        node
        for node in tree.body
        if not isinstance(node, (ast.Import, ast.ImportFrom))
    ]

    function_nodes = [
        node for node in tree.body if isinstance(node, ast.FunctionDef)
    ]

    if not function_nodes:
        return None, "No workflow function found."

    function_node = function_nodes[0]

    if function_node.decorator_list:
        decorators = ", ".join(
            "@" + ast.unparse(decorator)
            for decorator in function_node.decorator_list
        )
        return None, (
            "The workflow function must be a plain Python function "
            "without decorators. Remove: "
            f"{decorators}."
        )

    stub_apps = StubApps()
    operators = StubOperators()

    namespace = {
        "apps": stub_apps,
        "glob": SimpleNamespace(
            glob=lambda *args, **kwargs: list(FAKE_FILES)
        ),
        "os": StubOS(),
        "math": math,
        "floor": math.floor,
        "logging": logging,
        "logger": logging.getLogger("dry_run"),
        "wait_for_all": lambda futures: futures,
        "BioConfig": MockConfig,
        "root_nexus_consensus_tree": operators.root_nexus_consensus_tree,
        "aggregate_newick_trees": operators.aggregate_newick_trees,
        "build_phylonet_input": operators.build_phylonet_input,
        "root_nexus_tree_samples": operators.root_nexus_tree_samples,
    }

    exec(
        compile(tree, "<generated_workflow>", "exec"),
        namespace,
    )

    return (
        namespace[function_node.name],
        stub_apps,
        operators,
    ), None


def verify_trace(trace, pattern, knowledge):
    errors = []
    expected_apps = list(pattern.get("apps", []))
    expected_counts = pattern.get("expected_counts", {})
    specs = (knowledge or {}).get("apps", {})

    results_by_app = {}

    for entry in trace:
        results_by_app.setdefault(entry["app"], []).append(
            entry["returns"]
        )

    for app in expected_apps:
        count = len(results_by_app.get(app, []))

        if app in expected_counts:
            expected = expected_counts[app]
        else:
            cardinality = specs.get(app, {}).get("cardinality", "once")
            expected = LOOP_COUNT if cardinality.startswith("per_") else 1

        if count != expected:
            errors.append(
                f"apps.{app} ran {count} time(s) in the dry run, "
                f"expected {expected}."
            )

    for index, app in enumerate(expected_apps):
        if index == 0:
            wanted = {"init_placeholder"}
        else:
            wanted = set(
                results_by_app.get(expected_apps[index - 1], [])
            )

        for entry in trace:
            if entry["app"] != app:
                continue

            received = set(
                _flatten(entry["kwargs"].get("inputs", []))
            )

            if not received & wanted:
                previous = (
                    "prepare_to_run"
                    if index == 0
                    else f"apps.{expected_apps[index - 1]}"
                )
                errors.append(
                    f"apps.{app} does not receive the result of "
                    f"{previous} in 'inputs'."
                )
                break

    return errors


def _flatten(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten(item)
    else:
        yield value


def run_dry_run(code_str, pattern=None, knowledge=None):
    try:
        loaded, error = _load_workflow_function(code_str)
    except Exception as exc:
        return False, f"Workflow code could not be loaded: {exc!r}"

    if error:
        return False, error

    function, stub_apps, operators = loaded

    context = {
        "basedir": {
            "dir": "/mock/run",
            "tree_method": "raxml",
            "outgroup": "MOCK_OUTGROUP",
        },
        "config": MockConfig(),
        "prepare_to_run": "init_placeholder",
    }

    try:
        parameters = inspect.signature(function).parameters
        arguments = {
            name: context[name]
            for name in parameters
            if name in context
        }
        function(**arguments)

    except Exception as exc:
        return False, (
            f"Dry run raised {type(exc).__name__}: {exc}"
        )

    if pattern:
        trace_errors = verify_trace(
            stub_apps.trace,
            pattern,
            knowledge,
        )

        if trace_errors:
            return False, " ".join(trace_errors)

    required_operators = (
        pattern.get("required_operators", [])
        if pattern
        else []
    )

    executed_operators = {
        entry["operator"]
        for entry in operators.trace
    }

    missing_operators = sorted(
        set(required_operators) - executed_operators
    )

    if missing_operators:
        return False, (
            "Required registered operator(s) were not called "
            "in the dry run: "
            + ", ".join(missing_operators)
            + "."
        )

    return True, {
        "apps": stub_apps.trace,
        "operators": operators.trace,
    }


def _trace_summary(result):
    if not isinstance(result, dict):
        return result

    return {
        "apps": [
            {
                "app": entry["app"],
                "returns": entry["returns"],
            }
            for entry in result.get("apps", [])
        ],
        "operators": [
            entry["operator"]
            for entry in result.get("operators", [])
        ],
    }


def main():
    try:
        payload = json.load(sys.stdin)
        captured_output = io.StringIO()

        with redirect_stdout(captured_output), redirect_stderr(captured_output):
            ok, result = run_dry_run(
                payload.get("code", ""),
                payload.get("pattern"),
                payload.get("knowledge"),
            )

        response = {
            "ok": ok,
            "result": _trace_summary(result) if ok else str(result),
        }

    except BaseException as error:
        response = {
            "ok": False,
            "result": (
                f"Isolated dry run failed: "
                f"{type(error).__name__}: {error}"
            ),
        }

    sys.stdout.write(
        json.dumps(response, ensure_ascii=False)
    )


if __name__ == "__main__":
    main()
