"""Restore self-contained local decorators before their first use."""

import ast
import builtins
import symtable


DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _external_names(code):
    table = symtable.symtable(code, "<source decorator>", "exec")
    pending = [table]
    names = set()
    while pending:
        current = pending.pop()
        names.update(
            symbol.get_name() for symbol in current.get_symbols()
            if symbol.is_global() and symbol.is_referenced()
        )
        pending.extend(current.get_children())
    return names


def restore_local_decorators(content, original, dependencies):
    try:
        candidate = ast.parse(content)
        source = ast.parse(original)
    except SyntaxError:
        return content
    definitions = {
        node.name: node for node in candidate.body if isinstance(node, DEFINITIONS)
    }
    source_definitions = {
        node.name: node for node in source.body if isinstance(node, DEFINITIONS)
    }
    lines = content.splitlines(keepends=True)
    inserts = {}
    removals = {}
    for name in sorted({item for names in dependencies.values() for item in names}):
        consumers = [
            definitions[consumer] for consumer, names in dependencies.items()
            if name in names and consumer in definitions
        ]
        if not consumers:
            continue
        start = min(
            min([consumer.lineno, *(d.lineno for d in consumer.decorator_list)])
            for consumer in consumers
        )
        existing = definitions.get(name)
        if existing and existing.lineno < start:
            continue
        node = existing or source_definitions.get(name)
        if node is None or node.decorator_list:
            continue
        snippet = ast.get_source_segment(content if existing else original, node)
        if _external_names(snippet) - (set(dir(builtins)) | {name}):
            continue
        if existing:
            removals[existing.lineno - 1] = existing.end_lineno
        inserts.setdefault(start - 1, []).append(snippet)
    for position in sorted(inserts.keys() | removals.keys(), reverse=True):
        snippets = inserts.get(position, [])
        lines[position:removals.get(position, position)] = (
            ["\n\n".join(snippets) + "\n\n"] if snippets else []
        )
    return "".join(lines)
