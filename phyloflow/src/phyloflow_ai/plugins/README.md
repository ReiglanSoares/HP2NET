# PhyloFlowAI plugin contracts

This directory contains versioned, declarative contracts for scientific tools,
converters, and aggregators. The Builder core must not encode a tool command,
file naming convention, resource estimate, smoke-test reduction, or scientific
output check when that information belongs in a plugin manifest.

## Layout

- `schemas/plugin.schema.json`: structural contract for every manifest.
- `data_types.json`: canonical phylogenetic data types, formats, and aliases.
- `manifests/*.json`: installed plugins.
- `manifest.py`: schema and semantic validation.
- `types.py`: format normalization and port compatibility.

## Manifest responsibilities

Each plugin declares identity and version, runtime command, execution pattern,
typed input and output ports, parameters and defaults, configuration bindings,
resource estimates, smoke-test reductions, output validation, known failures,
and primary or official provenance.

A runtime may declare `source_template` for reviewed scientific glue code. When
all plugins sharing a generated runtime file declare the same template, the
component catalog copies it deterministically. Missing or conflicting templates
use the contract-constrained LLM fallback. Template paths are restricted to this
plugin package and still pass the normal static and runtime validators.

Converters and aggregators are first-class plugins. This allows the capability
graph to insert format normalization and fan-in steps without hard-coded tool
names in the planner.

## Commands

```text
python phylo_agent2.py plugins list
python phylo_agent2.py plugins list --json
python phylo_agent2.py plugins validate
python phylo_agent2.py plugins validate raxml
```

`candidate` means that a manifest still needs scientific review.
`source_verified` means its contract was checked against official or primary
sources. `execution_verified` should only be assigned after its reference
example passes the runtime evaluation suite.
