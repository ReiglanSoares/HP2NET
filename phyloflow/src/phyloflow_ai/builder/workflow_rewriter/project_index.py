from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
from pathlib import Path


DEFAULT_EXTENSIONS = frozenset({
    ".py", ".jl", ".sh", ".bash", ".ini", ".env", ".config", ".toml",
    ".yaml", ".yml",
})

DEFAULT_EXCLUDED_DIRECTORIES = frozenset({
    ".git", ".hg", ".svn", ".idea", ".vscode", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".tox", ".nox", ".venv", "venv",
    "env", "node_modules", "dist", "build", "runinfo", "runs", "logs",
    "comparison", "phyloflow_workspace", "workflow_engine",
    "phyloflow", "example_data",
})


@dataclass(frozen=True)
class IndexedSource:
    path: str
    language: str
    size: int
    definitions: tuple[str, ...] = ()
    decorators: tuple[str, ...] = ()
    imports: tuple[str, ...] = ()
    imported_symbols: dict[str, tuple[str, ...]] | None = None
    calls: tuple[str, ...] = ()
    definition_calls: dict[str, tuple[str, ...]] | None = None
    definition_decorators: dict[str, tuple[str, ...]] | None = None
    parse_error: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class ProjectIndex:
    root: Path
    files: tuple[IndexedSource, ...]
    skipped: tuple[dict, ...]

    @classmethod
    def build(
        cls,
        root,
        *,
        extensions=DEFAULT_EXTENSIONS,
        excluded_directories=DEFAULT_EXCLUDED_DIRECTORIES,
        priority_paths=(),
        max_file_bytes=750_000,
        max_total_bytes=350_000,
        max_files=80,
    ):
        root = Path(root).resolve()
        if not root.is_dir():
            raise ValueError(f"Project index root not found: {root}")
        candidates = []
        skipped = []
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            relative_path = path.relative_to(root)
            if any(part in excluded_directories or part.startswith(".")
                   for part in relative_path.parts[:-1]):
                continue
            if path.suffix.lower() not in extensions:
                continue
            try:
                size = path.stat().st_size
            except OSError as error:
                skipped.append({"path": relative_path.as_posix(), "reason": str(error)})
                continue
            if size > max_file_bytes:
                skipped.append({
                    "path": relative_path.as_posix(),
                    "reason": f"file exceeds {max_file_bytes} bytes",
                })
                continue
            candidates.append((relative_path, path, size))

        priority = {str(item).replace("\\", "/") for item in priority_paths}
        candidates.sort(key=lambda item: (
            0 if item[0].as_posix() in priority else 1,
            len(item[0].parts),
            item[0].as_posix(),
        ))
        indexed = []
        total = 0
        for relative_path, path, size in candidates:
            if len(indexed) >= max_files:
                skipped.append({
                    "path": relative_path.as_posix(),
                    "reason": f"index exceeds {max_files} files",
                })
                continue
            if total + size > max_total_bytes:
                skipped.append({
                    "path": relative_path.as_posix(),
                    "reason": f"index exceeds {max_total_bytes} bytes",
                })
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "\x00" in text:
                skipped.append({
                    "path": relative_path.as_posix(),
                    "reason": "binary content",
                })
                continue
            indexed.append(cls._inspect(relative_path.as_posix(), text, size))
            total += size
        if not indexed:
            raise ValueError(f"No supported workflow source files found under {root}")
        return cls(root=root, files=tuple(indexed), skipped=tuple(skipped))

    def read_sources(self, paths=None):
        selected = set(paths) if paths is not None else None
        sources = {}
        for item in self.files:
            if selected is not None and item.path not in selected:
                continue
            path = self.root / Path(*item.path.split("/"))
            sources[item.path] = path.read_text(encoding="utf-8", errors="replace")
        return sources

    def dependency_closure(self, seed_paths):
        """Return indexed seeds plus Python modules imported from this project."""
        by_path = {item.path: item for item in self.files}
        module_paths = {}
        for item in self.files:
            if not item.path.endswith(".py"):
                continue
            path = Path(item.path)
            if path.name == "__init__.py":
                module = ".".join(path.parent.parts)
            else:
                module = ".".join(path.with_suffix("").parts)
            if module:
                module_paths[module] = item.path
            module_paths.setdefault(path.stem, item.path)

        selected = {str(path).replace("\\", "/") for path in seed_paths}
        pending = list(selected)
        while pending:
            current = pending.pop()
            item = by_path.get(current)
            if item is None:
                continue
            for imported in item.imports:
                candidates = [
                    imported,
                    imported.split(".")[0],
                ]
                dependency = next(
                    (module_paths[name] for name in candidates if name in module_paths),
                    None,
                )
                if dependency and dependency not in selected:
                    selected.add(dependency)
                    pending.append(dependency)
        return tuple(sorted(path for path in selected if path in by_path))

    def to_dict(self):
        return {
            "root": str(self.root),
            "files": [item.to_dict() for item in self.files],
            "skipped": list(self.skipped),
        }

    @staticmethod
    def _inspect(relative, text, size):
        language = ProjectIndex._language(relative)
        if language != "python":
            return IndexedSource(path=relative, language=language, size=size)
        try:
            tree = ast.parse(text, filename=relative)
        except SyntaxError as error:
            return IndexedSource(
                path=relative,
                language=language,
                size=size,
                parse_error=f"{error.msg} at line {error.lineno}",
            )
        definitions = [
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        decorators = set()
        imports = set()
        imported_symbols = {}
        calls = set()
        definition_calls = {}
        definition_decorators = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for decorator in getattr(node, "decorator_list", []):
                    decorators.add(ProjectIndex._name(decorator))
            elif isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
                names = imported_symbols.setdefault(node.module, set())
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Call):
                name = ProjectIndex._name(node.func)
                if name:
                    calls.add(name)
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            definition_decorators[node.name] = tuple(sorted(
                name for name in (
                    ProjectIndex._name(item) for item in node.decorator_list
                ) if name
            ))
            if isinstance(node, ast.ClassDef):
                continue
            scoped_calls = {
                ProjectIndex._name(child.func)
                for child in ast.walk(node)
                if isinstance(child, ast.Call)
                and ProjectIndex._name(child.func)
            }
            definition_calls[node.name] = tuple(sorted(scoped_calls))
        return IndexedSource(
            path=relative,
            language=language,
            size=size,
            definitions=tuple(sorted(set(definitions))),
            decorators=tuple(sorted(item for item in decorators if item)),
            imports=tuple(sorted(imports)),
            imported_symbols={
                module: tuple(sorted(names))
                for module, names in sorted(imported_symbols.items())
            },
            calls=tuple(sorted(calls)),
            definition_calls=definition_calls,
            definition_decorators=definition_decorators,
        )

    @staticmethod
    def _name(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = ProjectIndex._name(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        if isinstance(node, ast.Call):
            return ProjectIndex._name(node.func)
        return ""

    @staticmethod
    def _language(relative):
        suffix = Path(relative).suffix.lower()
        return {
            ".py": "python",
            ".jl": "julia",
            ".sh": "shell",
            ".bash": "shell",
            ".ini": "ini",
            ".env": "environment",
            ".config": "configuration",
            ".toml": "toml",
            ".yaml": "yaml",
            ".yml": "yaml",
        }.get(suffix, "text")
