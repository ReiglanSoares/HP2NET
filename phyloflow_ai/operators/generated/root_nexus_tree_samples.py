
def root_nexus_tree_samples(
    input_file,
    output_file,
    outgroup,
    burnin_fraction=0.25
):
    from pathlib import Path
    from Bio import Phylo

    if not 0 <= burnin_fraction < 1:
        raise ValueError("burnin_fraction must be between 0 and 1")

    trees = list(Phylo.parse(input_file, "nexus"))

    if not trees:
        raise ValueError("No trees found in input file")

    burnin = int(len(trees) * burnin_fraction)
    trees = trees[burnin:]

    if not trees:
        raise ValueError("No trees remain after burn-in")

    for index, tree in enumerate(trees):
        taxa = {
            terminal.name
            for terminal in tree.get_terminals()
        }

        if outgroup not in taxa:
            raise ValueError(
                f"Outgroup '{outgroup}' not found in tree {index}"
            )

        tree.root_with_outgroup(outgroup)

    output = Path(output_file)
    output.parent.mkdir(parents=True, exist_ok=True)

    written = Phylo.write(trees, str(output), "newick")

    if written != len(trees):
        raise RuntimeError("Not all trees were written")

    return str(output)
