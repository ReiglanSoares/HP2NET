
import importlib
import importlib.util
import inspect
import json
import os
import sys
from pathlib import Path

import parsl
from parsl.config import Config
from parsl.executors import HighThroughputExecutor
from parsl.providers import LocalProvider


class WorkflowExecutionError(RuntimeError):
    pass


class WorkflowExecutor:
    def __init__(
        self,
        project_root=".",
        config_file="config/default.ini",
        workload_file=None,
        operators_directory="phyloflow_ai/operators/generated",
        parsl_options=None,
    ):
        self.project_root = Path(project_root).resolve()
        self.config_file = config_file
        self.workload_file = workload_file
        self.operators_directory = (
            self.project_root / operators_directory
        ).resolve()
        self.parsl_options = parsl_options or {}
        self.apps = None
        self.config = None
        self.dfk = None
        self.operator_apps = {}
        self.operator_functions = {}
        self._original_cwd = None
        self._loaded = False

    def _add_project_to_path(self):
        project_path = str(self.project_root)
        if project_path not in sys.path:
            sys.path.insert(0, project_path)

    def _load_hp2net(self):
        self._add_project_to_path()
        apps_module = importlib.import_module("apps")
        module_path = Path(apps_module.__file__).resolve()

        if self.project_root not in module_path.parents:
            raise WorkflowExecutionError(
                f"Imported apps.py is outside the project: {module_path}"
            )

        self.apps = apps_module

    def _load_configuration(self):
        bioconfig = importlib.import_module("bioconfig")

        factory = bioconfig.ConfigFactory(
            config_file=self.config_file,
            custom_workload=self.workload_file,
        )

        self.config = factory.build_config()

        workers = max(
            1,
            int(getattr(self.config, "workflow_core", 4)),
        )

        blocks = max(
            1,
            int(getattr(self.config, "workflow_node", 1)),
        )

        cores_per_worker = max(
            1,
            int(getattr(self.config, "workflow_core", 4)),
        )

        provider = LocalProvider(
            nodes_per_block=1,
            parallelism=1,
            init_blocks=blocks,
            max_blocks=blocks,
            min_blocks=blocks,
            worker_init=getattr(self.config, "environ", ""),
        )

        executor = HighThroughputExecutor(
            label="single_partition",
            address="127.0.0.1",
            cores_per_worker=cores_per_worker,
            max_workers=workers,
            worker_debug=False,
            provider=provider,
        )

        parsl_config = Config(
            run_dir=self.parsl_options.get("run_dir", "runinfo"),
            retries=self.parsl_options.get("retries", 2),
            app_cache=False,
            executors=[executor],
            strategy=None,
        )

        self.dfk = parsl.load(parsl_config)

    def load(self):
        if self._loaded:
            return self

        if not self.project_root.is_dir():
            raise WorkflowExecutionError(
                f"Project directory does not exist: {self.project_root}"
            )

        self._original_cwd = Path.cwd()
        os.chdir(self.project_root)

        try:
            self._load_hp2net()
            self._load_configuration()
            self._load_registered_operators()
            self._loaded = True
        except Exception:
            self.close()
            raise

        return self

    def _load_registered_operators(self):
        if not self.operators_directory.is_dir():
            return

        manifests = sorted(self.operators_directory.glob("*.json"))

        for manifest_path in manifests:
            try:
                with manifest_path.open("r", encoding="utf-8") as handle:
                    manifest = json.load(handle)

                name = manifest.get("name")
                source_name = manifest.get("source_file")

                if not name:
                    raise WorkflowExecutionError(
                        f"Operator manifest has no name: {manifest_path}"
                    )

                if not source_name:
                    raise WorkflowExecutionError(
                        f"Operator manifest has no source_file: {manifest_path}"
                    )

                source_path = (
                    self.operators_directory / source_name
                ).resolve()

                if source_path.parent != self.operators_directory:
                    raise WorkflowExecutionError(
                        f"Invalid operator source path: {source_path}"
                    )

                if not source_path.is_file():
                    raise WorkflowExecutionError(
                        f"Operator source does not exist: {source_path}"
                    )

                module_name = f"_phyloflow_operator_{name}"

                spec = importlib.util.spec_from_file_location(
                    module_name,
                    source_path,
                )

                if spec is None or spec.loader is None:
                    raise WorkflowExecutionError(
                        f"Could not load operator: {name}"
                    )

                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)

                function = getattr(module, name, None)

                if not callable(function):
                    raise WorkflowExecutionError(
                        f"Operator function not found: {name}"
                    )

                signature = inspect.signature(function)
                declared_inputs = manifest.get("inputs", [])
                declared_outputs = manifest.get("outputs", [])

                if (
                    not isinstance(declared_inputs, list)
                    or not isinstance(declared_outputs, list)
                ):
                    raise WorkflowExecutionError(
                        f"Invalid port declarations for operator '{name}'."
                    )

                available_arguments = set(signature.parameters)
                missing_arguments = (
                    set(declared_inputs + declared_outputs)
                    - available_arguments
                )

                if missing_arguments:
                    raise WorkflowExecutionError(
                        f"Operator '{name}' has missing arguments: "
                        f"{sorted(missing_arguments)}"
                    )

                def create_runner(operator_function):
                    def runner(*args, **kwargs):
                        operator_kwargs = {
                            key: value
                            for key, value in kwargs.items()
                            if not key.startswith(
                                "_phyloflow_dependency_"
                            )
                        }

                        return operator_function(
                            *args,
                            **operator_kwargs,
                        )

                    runner.__name__ = operator_function.__name__
                    return runner

                app_function = parsl.python_app(
                    executors=["single_partition"]
                )(create_runner(function))

                self.operator_functions[name] = function
                self.operator_apps[name] = app_function

            except WorkflowExecutionError:
                raise

            except Exception as exc:
                raise WorkflowExecutionError(
                    f"Could not load operator manifest "
                    f"{manifest_path}: {exc}"
                ) from exc

    @staticmethod
    def _get_function_signature(function):
        candidate = getattr(function, "func", function)

        while hasattr(candidate, "__wrapped__"):
            candidate = candidate.__wrapped__

        return inspect.signature(candidate)

    def _get_basedir(self, step, basedir=None):
        parameters = step.get("parameters", {})
        explicit_basedir = parameters.get("basedir")

        if explicit_basedir is not None:
            return explicit_basedir

        if basedir is not None:
            return basedir

        workload = getattr(self.config, "workload", None)

        if not workload:
            raise WorkflowExecutionError(
                f"Step '{step['id']}' requires a basedir, "
                "but no workload is configured."
            )

        if len(workload) != 1:
            raise WorkflowExecutionError(
                f"Step '{step['id']}' has no explicit basedir and "
                f"the configured workload contains {len(workload)} entries."
            )

        return workload[0]

    @staticmethod
    def _flatten_futures(value):
        if isinstance(value, (list, tuple)):
            flattened = []
            for item in value:
                flattened.extend(
                    WorkflowExecutor._flatten_futures(item)
                )
            return flattened

        if hasattr(value, "result"):
            return [value]

        return []

    @staticmethod
    def _resolve_artifact(
        artifact_name,
        initial_artifacts,
        artifact_paths,
        produced_artifacts,
    ):
        if artifact_name in artifact_paths:
            return artifact_paths[artifact_name]

        if artifact_name in initial_artifacts:
            return initial_artifacts[artifact_name]

        if artifact_name in produced_artifacts:
            return produced_artifacts[artifact_name]

        raise WorkflowExecutionError(
            f"Artifact '{artifact_name}' has no available value or path. "
            "Provide it through initial_artifacts or artifact_paths."
        )

    @staticmethod
    def _resolve_binding(
        binding,
        initial_artifacts,
        artifact_paths,
        produced_artifacts,
    ):
        if isinstance(binding, str):
            return WorkflowExecutor._resolve_artifact(
                binding,
                initial_artifacts,
                artifact_paths,
                produced_artifacts,
            )

        if (
            isinstance(binding, dict)
            and set(binding) == {"many"}
            and isinstance(binding["many"], list)
        ):
            return [
                WorkflowExecutor._resolve_artifact(
                    artifact,
                    initial_artifacts,
                    artifact_paths,
                    produced_artifacts,
                )
                for artifact in binding["many"]
            ]

        raise WorkflowExecutionError(
            f"Invalid artifact binding: {binding!r}"
        )

    def _get_step_dependencies(self, step, futures):
        dependencies = []

        for dependency in step.get("dependencies", []):
            if dependency not in futures:
                raise WorkflowExecutionError(
                    f"Step '{step['id']}' depends on unknown step "
                    f"'{dependency}'."
                )

            dependencies.extend(
                self._flatten_futures(futures[dependency])
            )

        return dependencies

    def _prepare_step_arguments(
        self,
        step,
        initial_artifacts,
        artifact_paths,
        produced_artifacts,
        futures,
        basedir=None,
        input_overrides=None,
        dependency_overrides=None,
    ):
        kind = step["kind"]
        name = step["name"]

        if kind == "hp2net_app":
            function = getattr(self.apps, name, None)

            if function is None:
                raise WorkflowExecutionError(
                    f"HP2Net application not found: {name}"
                )

        elif kind == "operator":
            function = self.operator_functions.get(name)

            if function is None:
                raise WorkflowExecutionError(
                    f"Registered operator not found: {name}"
                )

        else:
            raise WorkflowExecutionError(
                f"Unsupported step kind: {kind}"
            )

        signature = self._get_function_signature(function)
        accepted = set(signature.parameters)

        has_var_keyword = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        )

        arguments = dict(step.get("parameters", {}))
        dependencies = (
            dependency_overrides
            if dependency_overrides is not None
            else self._get_step_dependencies(step, futures)
        )

        for port, binding in step.get("inputs", {}).items():
            if input_overrides and port in input_overrides:
                value = input_overrides[port]
            else:
                value = self._resolve_binding(
                    binding,
                    initial_artifacts,
                    artifact_paths,
                    produced_artifacts,
                )

            arguments[port] = value

        for port, artifact_name in step.get("outputs", {}).items():
            if artifact_name not in artifact_paths:
                continue

            output_path = artifact_paths[artifact_name]

            if port in accepted or has_var_keyword:
                arguments[port] = output_path

        if "config" in accepted:
            arguments["config"] = self.config

        if "basedir" in accepted:
            arguments["basedir"] = self._get_basedir(
                step,
                basedir=basedir,
            )

        if "inputs" in accepted:
            arguments["inputs"] = dependencies

        if "outputs" in accepted:
            arguments.setdefault("outputs", [])

        if not has_var_keyword:
            unknown = set(arguments) - accepted

            if unknown:
                raise WorkflowExecutionError(
                    f"Step '{step['id']}' passes unsupported arguments "
                    f"to '{name}': {sorted(unknown)}"
                )

        missing = []

        for parameter_name, parameter in signature.parameters.items():
            if parameter_name in arguments:
                continue

            if parameter.default is inspect.Parameter.empty:
                if parameter.kind not in (
                    inspect.Parameter.VAR_POSITIONAL,
                    inspect.Parameter.VAR_KEYWORD,
                ):
                    missing.append(parameter_name)

        if missing:
            raise WorkflowExecutionError(
                f"Step '{step['id']}' is missing required arguments "
                f"for '{name}': {missing}"
            )

        return function, arguments, dependencies

    @staticmethod
    def _mapped_output_path(
        artifact_name,
        artifact_paths,
        index,
        count,
    ):
        if artifact_name not in artifact_paths:
            return None

        paths = artifact_paths[artifact_name]

        if not isinstance(paths, (list, tuple)):
            raise WorkflowExecutionError(
                f"Mapped output artifact '{artifact_name}' must have "
                "a list of physical paths in artifact_paths."
            )

        if len(paths) != count:
            raise WorkflowExecutionError(
                f"Mapped output artifact '{artifact_name}' has "
                f"{len(paths)} paths, but the map has {count} items."
            )

        return paths[index]

    def _submit_operator(self, step, arguments, dependencies):
        for index, dependency in enumerate(dependencies):
            arguments[
                f"_phyloflow_dependency_{index}"
            ] = dependency

        return self.operator_apps[step["name"]](**arguments)

    def _submit_single(
        self,
        step,
        initial_artifacts,
        artifact_paths,
        produced_artifacts,
        futures,
        basedir,
        input_overrides=None,
        dependency_overrides=None,
    ):
        function, arguments, dependencies = (
            self._prepare_step_arguments(
                step=step,
                initial_artifacts=initial_artifacts,
                artifact_paths=artifact_paths,
                produced_artifacts=produced_artifacts,
                futures=futures,
                basedir=basedir,
                input_overrides=input_overrides,
                dependency_overrides=dependency_overrides,
            )
        )

        if step["kind"] == "operator":
            return self._submit_operator(
                step,
                arguments,
                dependencies,
            )

        return function(**arguments)

    def _submit_mapped(
        self,
        step,
        initial_artifacts,
        artifact_paths,
        produced_artifacts,
        futures,
        basedir,
    ):
        execution = step.get("execution", {})
        map_port = execution.get("over")
        map_binding = step["inputs"][map_port]

        map_values = self._resolve_binding(
            map_binding,
            initial_artifacts,
            artifact_paths,
            produced_artifacts,
        )

        if not isinstance(map_values, (list, tuple)):
            raise WorkflowExecutionError(
                f"Mapped input '{map_port}' of step '{step['id']}' "
                "must resolve to a list or tuple."
            )

        if not map_values:
            raise WorkflowExecutionError(
                f"Mapped input '{map_port}' of step '{step['id']}' "
                "is empty."
            )

        dependencies = self._get_step_dependencies(step, futures)
        dependency_groups = []

        for dependency_id in step.get("dependencies", []):
            dependency_groups.append(
                self._flatten_futures(futures[dependency_id])
            )

        mapped_futures = []

        for index, map_value in enumerate(map_values):
            input_overrides = {map_port: map_value}

            item_dependencies = []

            for group in dependency_groups:
                if len(group) == len(map_values):
                    item_dependencies.append(group[index])
                else:
                    item_dependencies.extend(group)

            item_arguments = None
            function = None

            function, arguments, resolved_dependencies = (
                self._prepare_step_arguments(
                    step=step,
                    initial_artifacts=initial_artifacts,
                    artifact_paths=artifact_paths,
                    produced_artifacts=produced_artifacts,
                    futures=futures,
                    basedir=basedir,
                    input_overrides=input_overrides,
                    dependency_overrides=item_dependencies,
                )
            )

            for port, artifact_name in step.get("outputs", {}).items():
                if artifact_name in artifact_paths:
                    arguments[port] = self._mapped_output_path(
                        artifact_name,
                        artifact_paths,
                        index,
                        len(map_values),
                    )

            if step["kind"] == "operator":
                future = self._submit_operator(
                    step,
                    arguments,
                    resolved_dependencies,
                )
            else:
                future = function(**arguments)

            mapped_futures.append(future)

        return mapped_futures

    def run(
        self,
        workflow,
        initial_artifacts=None,
        artifact_paths=None,
        basedir=None,
        wait=True,
    ):
        if not self._loaded:
            self.load()

        initial_artifacts = initial_artifacts or {}
        artifact_paths = artifact_paths or {}

        if not isinstance(initial_artifacts, dict):
            raise WorkflowExecutionError(
                "initial_artifacts must be a dictionary."
            )

        if not isinstance(artifact_paths, dict):
            raise WorkflowExecutionError(
                "artifact_paths must be a dictionary."
            )

        steps = workflow.get("steps")

        if not isinstance(steps, list) or not steps:
            raise WorkflowExecutionError(
                "Workflow must contain a non-empty steps list."
            )

        futures = {}
        produced_artifacts = {}

        for step in steps:
            step_id = step.get("id")

            if not step_id:
                raise WorkflowExecutionError(
                    "Workflow step has no id."
                )

            if step_id in futures:
                raise WorkflowExecutionError(
                    f"Duplicate workflow step id: {step_id}"
                )

            try:
                execution_mode = step.get(
                    "execution", {}
                ).get("mode", "once")

                if execution_mode == "map":
                    future = self._submit_mapped(
                        step=step,
                        initial_artifacts=initial_artifacts,
                        artifact_paths=artifact_paths,
                        produced_artifacts=produced_artifacts,
                        futures=futures,
                        basedir=basedir,
                    )
                elif execution_mode == "once":
                    future = self._submit_single(
                        step=step,
                        initial_artifacts=initial_artifacts,
                        artifact_paths=artifact_paths,
                        produced_artifacts=produced_artifacts,
                        futures=futures,
                        basedir=basedir,
                    )
                else:
                    raise WorkflowExecutionError(
                        f"Unsupported execution mode '{execution_mode}' "
                        f"for step '{step_id}'."
                    )

            except WorkflowExecutionError:
                raise

            except Exception as exc:
                raise WorkflowExecutionError(
                    f"Could not submit step '{step_id}' "
                    f"('{step['name']}'): {exc}"
                ) from exc

            futures[step_id] = future

            for artifact_name in step.get("outputs", {}).values():
                if artifact_name in artifact_paths:
                    produced_artifacts[artifact_name] = (
                        artifact_paths[artifact_name]
                    )
                else:
                    produced_artifacts[artifact_name] = future

        if wait:
            results = {}

            for step_id, future in futures.items():
                try:
                    if isinstance(future, (list, tuple)):
                        results[step_id] = [
                            item.result() if hasattr(item, "result") else item
                            for item in future
                        ]
                    else:
                        results[step_id] = future.result()

                except Exception as exc:
                    raise WorkflowExecutionError(
                        f"Execution failed at step '{step_id}': {exc}"
                    ) from exc

        else:
            results = None

        return {
            "workflow": workflow.get("name"),
            "futures": futures,
            "results": results,
            "artifacts": {
                **initial_artifacts,
                **produced_artifacts,
            },
            "artifact_paths": artifact_paths,
        }

    def close(self):
        if self.dfk is not None:
            try:
                self.dfk.cleanup()
            finally:
                self.dfk = None

        if self._original_cwd is not None:
            os.chdir(self._original_cwd)
            self._original_cwd = None

        self._loaded = False

    def __enter__(self):
        return self.load()

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False
