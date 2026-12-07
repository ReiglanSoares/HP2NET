
def build_phylonet_input(
    tree_file,
    output_file,
    max_reticulations=1,
    search_replicates=1000,
    parallelism=4
):
    from pathlib import Path
    from io import StringIO
    from Bio import Phylo

    trees = list(Phylo.parse(tree_file, "newick"))

    if not trees:
        raise ValueError("No rooted trees found")

    lines = [
        "#NEXUS",
        "BEGIN TREES;"
    ]

    for index, tree in enumerate(trees, start=1):
        buffer = StringIO()
        Phylo.write(tree, buffer, "newick")
        newick = buffer.getvalue().strip()

        lines.append(
            f"TREE gene_tree_{index} = [&R] [&W 1.0] {newick}"
        )

    lines.extend([
        "END;",
        "BEGIN PHYLONET;",
        (
            f"InferNetwork_MP (all) {max_reticulations} "
            f"-x {search_replicates} -di "
            f"-pl {parallelism};"
        ),
        "END;"
    ])

    output = Path(output_file)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8"
    )

    return str(output)

