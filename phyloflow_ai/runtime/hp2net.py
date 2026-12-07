
import ast
from pathlib import Path

from phyloflow_ai.adapters.hp2net.adapter import ADAPTER


class HP2NetInspectionError(RuntimeError):
    pass


def _decorator_name(node):
    if isinstance(node, ast.Call):
        node = node.func

    if isinstance(node, ast.Attribute):
        return node.attr

    if isinstance(node, ast.Name):
        return node.id

    return ast.unparse(node)


def _function_signature(function):
    positional = function.args.posonlyargs + function.args.args
    defaults = function.args.defaults
    default_offset = len(positional) - len(defaults)

    arguments = []

    for index, argument in enumerate(positional):
        has_default = index >= default_offset

        default = (
            ast.unparse(defaults[index - default_offset])
            if has_default
            else None
        )

        arguments.append({
            "name": argument.arg,
            "kind": (
                "positional_only"
                if index < len(function.args.posonlyargs)
                else "positional_or_keyword"
            ),
            "required": not has_default,
            "default": default
        })

    for argument, default_node in zip(
        function.args.kwonlyargs,
        function.args.kw_defaults
    ):
        arguments.append({
            "name": argument.arg,
            "kind": "keyword_only",
            "required": default_node is None,
            "default": (
                ast.unparse(default_node)
                if default_node is not None
                else None
            )
        })

    if function.args.vararg:
        arguments.append({
            "name": function.args.vararg.arg,
            "kind": "variadic_positional",
            "required": False,
            "default": None
        })

    if function.args.kwarg:
        arguments.append({
            "name": function.args.kwarg.arg,
            "kind": "variadic_keyword",
            "required": False,
            "default": None
        })

    return arguments


def _function_inventory(tree):
    inventory = {}

    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        decorators = [
            _decorator_name(decorator)
            for decorator in node.decorator_list
        ]

        parsl_kind = next(
            (
                decorator
                for decorator in decorators
                if decorator in {"bash_app", "python_app"}
            ),
            None
        )

        inventory[node.name] = {
            "name": node.name,
            "async": isinstance(node, ast.AsyncFunctionDef),
            "arguments": _function_signature(node),
            "decorators": decorators,
            "parsl_kind": parsl_kind,
            "line": node.lineno
        }

    return inventory


def _configuration_fields(tree):
    fields = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                fields.add(node.target.id)

        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute):
                    if (
                        isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                    ):
                        fields.add(target.attr)

                elif isinstance(target, ast.Name):
                    fields.add(target.id)

    return sorted(fields)


class HP2NetRuntime:

    def __init__(self, project_root=".", adapter=ADAPTER):
        self.project_root = Path(project_root).expanduser().resolve()
        self.adapter = adapter

    def _parse_file(self, relative_path):
        path = self.project_root / relative_path

        if not path.is_file():
            raise HP2NetInspectionError(
                f"HP2Net source file not found: {path}"
            )

        try:
            source = path.read_text(encoding="utf-8")
            return ast.parse(source, filename=str(path))

        except (OSError, UnicodeError, SyntaxError) as error:
            raise HP2NetInspectionError(
                f"Could not inspect '{path}': {error}"
            ) from error

    def inspect_apps(self):
        tree = self._parse_file(self.adapter.apps_source)
        return _function_inventory(tree)

    def inspect_configuration(self):
        tree = self._parse_file(self.adapter.config_source)
        return _configuration_fields(tree)

    def inspect_workflows(self):
        tree = self._parse_file(self.adapter.workflow_source)

        return {
            node.name: {
                "name": node.name,
                "line": node.lineno
            }
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def inspect(self):
        apps = self.inspect_apps()
        configuration = self.inspect_configuration()
        workflows = self.inspect_workflows()

        return {
            "project_root": str(self.project_root),
            "apps": apps,
            "configuration_fields": configuration,
            "workflows": workflows
        }

    def get_app(self, name):
        apps = self.inspect_apps()

        if name not in apps:
            raise HP2NetInspectionError(
                f"HP2Net application not found: '{name}'."
            )

        return apps[name]

