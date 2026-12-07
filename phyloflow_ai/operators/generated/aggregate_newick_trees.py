
def aggregate_newick_trees(tree_files, output_file):
    from pathlib import Path
    from Bio import Phylo

    if not isinstance(tree_files, (list, tuple)):
        raise TypeError("tree_files must be a list or tuple")

    if not tree_files:
        raise ValueError("No tree files provided")

    trees = []

    for tree_file in tree_files:
        path = Path(tree_file)

        if not path.is_file():
            raise FileNotFoundError(
                f"Tree file not found: {path}"
            )

        file_trees = list(Phylo.parse(str(path), "newick"))

        if not file_trees:
            raise ValueError(
                f"No trees found in file: {path}"
            )

        trees.extend(file_trees)

    if not trees:
        raise ValueError("No trees available for aggregation")

    output = Path(output_file)
    output.parent.mkdir(parents=True, exist_ok=True)

    written = Phylo.write(
        trees,
        str(output),
        "newick"
    )

    if written != len(trees):
        raise RuntimeError(
            f"Expected to write {len(trees)} trees, "
            f"but wrote {written}"
        )

    return str(output)

