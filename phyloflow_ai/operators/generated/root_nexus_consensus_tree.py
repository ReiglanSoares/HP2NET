
import re
from pathlib import Path
from io import StringIO


def _remove_nexus_comments(text):
    result = []
    depth = 0
    quote = None
    index = 0

    while index < len(text):
        char = text[index]

        if depth:
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
            index += 1
            continue

        if quote:
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = None
            result.append(char)
            index += 1
            continue

        if char in ("'", '"'):
            quote = char
            result.append(char)
        elif char == "[":
            depth = 1
        else:
            result.append(char)

        index += 1

    if depth:
        raise ValueError("Unclosed NEXUS comment")

    return "".join(result)


def _parse_translate_block(text):
    match = re.search(
        r"\btranslate\b(.*?);",
        text,
        flags=re.IGNORECASE | re.DOTALL
    )

    if not match:
        raise ValueError("NEXUS TRANSLATE block not found")

    entries = {}
    content = match.group(1)

    for entry in content.split(","):
        entry = entry.strip()

        if not entry:
            continue

        parts = entry.split(None, 1)

        if len(parts) != 2:
            raise ValueError(
                f"Invalid TRANSLATE entry: {entry}"
            )

        key, value = parts
        value = value.strip()

        if value.startswith(("'", '"')) and value.endswith(
            ("'", '"')
        ):
            value = value[1:-1]

        if key in entries:
            raise ValueError(
                f"Duplicated TRANSLATE identifier: {key}"
            )

        entries[key] = value

    if not entries:
        raise ValueError("Empty NEXUS TRANSLATE block")

    return entries


def _extract_consensus_tree(text):
    match = re.search(
        r"\btree\s+[^=]+=\s*(.*?);",
        text,
        flags=re.IGNORECASE | re.DOTALL
    )

    if not match:
        raise ValueError("Consensus tree statement not found")

    return match.group(1).strip()


def _translate_tree_labels(tree_text, translations):
    pattern = re.compile(
        r"(?P<prefix>[(,]\s*)"
        r"(?P<label>\d+)"
        r"(?=\s*(?::|,|\)))"
    )

    used = set()

    def replace(match):
        identifier = match.group("label")

        if identifier not in translations:
            raise ValueError(
                f"Tree contains untranslated identifier: {identifier}"
            )

        used.add(identifier)

        return (
            match.group("prefix")
            + translations[identifier]
        )

    translated = pattern.sub(replace, tree_text)

    if not used:
        raise ValueError(
            "No translated taxon labels found in consensus tree"
        )

    return translated, used


def root_nexus_consensus_tree(
    input_file,
    output_file,
    outgroup
):
    from Bio import Phylo

    input_path = Path(input_file)

    if not input_path.is_file():
        raise FileNotFoundError(
            f"Input file not found: {input_path}"
        )

    text = input_path.read_text(encoding="utf-8")

    if not re.search(r"#NEXUS", text, flags=re.IGNORECASE):
        raise ValueError("Input is not a NEXUS file")

    cleaned = _remove_nexus_comments(text)

    translations = _parse_translate_block(cleaned)
    tree_text = _extract_consensus_tree(cleaned)

    translated, used = _translate_tree_labels(
        tree_text,
        translations
    )

    tree = Phylo.read(
        StringIO(translated),
        "newick"
    )

    taxa = {
        terminal.name
        for terminal in tree.get_terminals()
    }

    if len(taxa) != len(tree.get_terminals()):
        raise ValueError("Consensus tree contains duplicated taxa")

    if taxa != set(translations.values()):
        missing = set(translations.values()) - taxa
        unexpected = taxa - set(translations.values())

        raise ValueError(
            f"Taxon mismatch. Missing: {sorted(missing)}; "
            f"unexpected: {sorted(unexpected)}"
        )

    if outgroup not in taxa:
        raise ValueError(
            f"Outgroup '{outgroup}' not found in consensus tree"
        )

    tree.root_with_outgroup(outgroup)
    tree.rooted = True

    output_path = Path(output_file)
    output_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    written = Phylo.write(
        tree,
        str(output_path),
        "newick"
    )

    if written != 1:
        raise RuntimeError(
            "Consensus tree was not written correctly"
        )

    return str(output_path)

