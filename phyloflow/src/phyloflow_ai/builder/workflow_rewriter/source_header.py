"""Compact the known HP2NET header in generated Python files."""

import ast


_LEGACY_METADATA = {
    "__author__", "__copyright__", "__credits__", "__license__", "__version__",
    "__maintainer__", "__email__", "__status__",
}


def compact_source_header(content):
    """Keep source notices without copying the legacy module introduction."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return content
    docstring = ast.get_docstring(tree, clean=False) or ""
    if (
        "This module encapsulates all Parsl configuration stuff" not in docstring
        or "GNU General Public License" not in docstring
        or "This program is distributed in the hope" not in docstring
        or "any later version" not in " ".join(docstring.split())
    ):
        return content

    metadata = {}
    for node in tree.body[1:]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            break
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in _LEGACY_METADATA
            and isinstance(node.value, (ast.Constant, ast.List, ast.Tuple))
        ):
            metadata[node.targets[0].id] = node
    copyright_node = metadata.get("__copyright__")
    if (
        not copyright_node or not isinstance(copyright_node.value, ast.Constant)
        or not isinstance(copyright_node.value.value, str)
        or "\n" in copyright_node.value.value
    ):
        return content
    loaded = {
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    if "__doc__" in loaded:
        return content

    notice = (
        f"# {copyright_node.value.value}\n"
        "# SPDX-License-Identifier: GPL-3.0-or-later\n"
        "# Provided without warranty. See https://www.gnu.org/licenses/gpl-3.0.html.\n"
    )
    introduction = tree.body[0]
    edits = [(introduction.lineno - 1, introduction.end_lineno, notice)]
    lines = content.splitlines(keepends=True)
    # Remove only standalone metadata assignments. Leave values used by the
    # generated module and lines that also contain other Python statements.
    for name, node in metadata.items():
        prefix = lines[node.lineno - 1][:node.col_offset]
        last_line = lines[node.end_lineno - 1].encode("utf-8")
        suffix = last_line[node.end_col_offset:].decode("utf-8").strip()
        if name not in loaded and not prefix.strip() and not suffix:
            if node.lineno > 1 and lines[node.lineno - 2].strip() == "# COPYRIGHT SECTION":
                edits.append((node.lineno - 2, node.lineno - 1, ""))
            edits.append((node.lineno - 1, node.end_lineno, ""))
    for start, end, replacement in sorted(edits, reverse=True):
        lines[start:end] = [replacement] if replacement else []
    return "".join(lines)
