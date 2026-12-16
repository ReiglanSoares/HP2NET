# PhyloFlowAI

PhyloFlowAI is an AI-assisted workflow generator focused on phylogenetics. Its
currently supported rewrite workflow transforms an existing implementation
into a focused `RAxML -> ASTRAL -> SNaQ` project while preserving the original
scientific commands and data flow. The configured language model maps and
rewrites the source files, while PhyloFlow applies deterministic interface,
configuration, runtime, and scientific-output validations and verifies the
result in Docker.

> The standalone workflow Builder is under development and is not part of the
> supported workflow documented here.

## Architecture

```text
phyloflow/
|-- pyproject.toml
|-- llm_config.ini
|-- container/                         Reproducible scientific runtime
|-- src/phyloflow_ai/
|   |-- agents/                        Planning and code-generation agents
|   |-- engine/                        Discovery, validation, previews, and assets
|   |-- llm/                           Language-model clients and configuration
|   |-- schemas/                       Versioned JSON contracts
|   |-- sources/                       Scientific sources and registry
|   |-- adapters/hp2net/               HP2NET integration
|   `-- builder/workflow_rewriter/     Existing-workflow rewrite pipeline
`-- tests/

phyloflow_sources/                     User document library and search indexes
phyloflow_workspace/                   Published projects and internal records
phylo_agent2.py                        Backward-compatible project launcher
run_rewrite.cmd                        Published-rewrite launcher
```

Adapter-specific rules belong under `adapters/`. General scientific
documentation belongs under `sources/`. User PDFs, articles, and notes belong
in `phyloflow_sources/`.

## Requirements

- Python 3.10 or newer
- [Ollama](https://ollama.com/) or a configured Gemini API
- Docker
- The `phyloflow-runtime:1.2` image

Install the Python project from the repository root:

```powershell
python -m pip install -e .\phyloflow
```

## Configure the language model

Edit `phyloflow/llm_config.ini`. Set `provider` to `ollama` or `gemini`
and configure the corresponding section.

For local Ollama:

```ini
[llm]
provider = ollama
profile = local

[ollama.local]
endpoint = http://127.0.0.1:11434/api/generate
model = llama3.1:8b
```

Make sure the selected Ollama model is available:

```powershell
ollama pull llama3.1:8b
```

## Build and verify the Docker runtime

```powershell
docker build --no-cache `
  -t phyloflow-runtime:1.2 `
  -f phyloflow/container/Dockerfile `
  .

docker run --rm phyloflow-runtime:1.2 --verify
```

See `phyloflow/container/README.md` for the runtime contents and compatibility
details.

## Rewrite an existing workflow

Run this command from the repository root:

```powershell
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --input D:\HP2NET_IA\phyloflow\example_data\Denv_3_outgroup `
  --container phyloflow-runtime:1.2 `
  --repair-attempts 6 `
  --timeout 1200
```

The command:

1. Discovers the supported files in the existing workflow.
2. Plans the requested composition from source and catalog evidence. The default composition uses RAxML, ASTRAL, and SNaQ.
3. Generates and validates the rewritten files.
4. Creates the published input and output layout.
5. Runs an isolated Docker smoke test.
6. Uses the execution logs to repair implicated files when a test fails.

On success, the command prints the rewrite ID and the published project path.

Use `--prompt` to select another composition. For examples and supported
options, see the [workflow rewriter README](src/phyloflow_ai/builder/workflow_rewriter/README.md).

### Useful options

```powershell
# Display every rewrite option
python phylo_agent2.py project rewrite-existing --help

# Generate without running the Docker smoke test
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --input D:\HP2NET_IA\phyloflow\example_data\Denv_3_outgroup `
  --no-test

# Resume an existing rewrite checkpoint
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --input D:\HP2NET_IA\phyloflow\example_data\Denv_3_outgroup `
  --resume rewrite_<ID> `
  --container phyloflow-runtime:1.2
```

Use `--instruction` only for an additional preservation or organization
requirement. It does not replace the source workflow as the scientific
authority.

## Published rewrite layout

```text
phyloflow_workspace/
|-- projects/
|   `-- rewrite_<ID>/
|       |-- inputs/
|       |   `-- <dataset>/              Preserved original input
|       |-- outputs/
|       |   `-- <dataset>_run1/
|       |       `-- input/              Working input
|       |-- DATA_LAYOUT.md
|       `-- project/
|           |-- apps.py
|           |-- appsexception.py
|           |-- bioconfig.py
|           |-- infra_manager.py
|           |-- parsl_workflow.py
|           |-- scripts/snaq.jl
|           `-- config/
|               |-- default.ini
|               |-- parsl.env
|               `-- work.config
`-- .internal/
    `-- workflow_rewrites/
        `-- rewrite_<ID>/                Audit and validation records
```

When `--input` is supplied, PhyloFlowAI creates `inputs/` and
`outputs/<dataset>_run1/input/`, copies the input data, and writes the correct
container path to `config/work.config`. Manual path editing is not required.

The `.internal/workflow_rewrites/rewrite_<ID>/executions/attempt_NNN/`
directories are isolated smoke-test records. Published execution does not
depend on them.

## Run a published rewrite

Use the repository-level launcher and provide only the rewrite ID:

```powershell
.\run_rewrite.cmd rewrite_<ID>
```

The default worker count is defined in `run_rewrite.ps1`. Override it on the
command line when needed:

```powershell
.\run_rewrite.cmd rewrite_<ID> -MaxWorkers 8
```

Preview the Docker command without executing it:

```powershell
.\run_rewrite.cmd rewrite_<ID> -DryRun
```

Scientific outputs are written below
`phyloflow_workspace/projects/rewrite_<ID>/outputs/<dataset>_run1/` in the
`raxml/`, `astral/`, and `snaq/` directories. Parsl logs are stored in the
published project's `runinfo/` directory.

## What is generated by AI

The language model maps the original workflow and produces the focused source
files. Deterministic project code then validates interfaces and configuration,
applies required runtime compatibility rules, publishes the data layout, runs
Docker tests, classifies failures, and selects files for repair.

Original sources, mappings, prompts, responses, repairs, and execution logs are
retained in the internal rewrite record for auditing.

## Adapter validation and suggestions

PhyloFlowAI can validate the HP2NET project, contracts, applications,
artifacts, patterns, and configuration without calling the language model:

```powershell
python phylo_agent2.py adapter validate hp2net
```

Generate evidence-aware explanations and a candidate knowledge patch:

```powershell
python phylo_agent2.py adapter validate hp2net --suggestions
```

The complete report is saved in
`phyloflow_workspace/suggestions/hp2net_adapter_suggestions.json`. It records
valid operations, duplicates, blocked candidates, evidence, confidence, and
the original model text for auditing. Official adapter knowledge is never
modified automatically.

For HP2NET suggestions,
`adapters/hp2net/knowledge/code_discovery_knowledge.json` is the knowledge file
used to diagnose gaps and compare candidate workflows. The real
`parsl_workflow.py` source is also inspected to avoid proposing code that is
already implemented. Legacy and test knowledge files do not affect
suggestions.

Dataflow validation can reuse compatible artifacts from earlier steps.
Automatic planning and patch generation remain linear and reject flows that
require an explicit branch or merge that the generated function cannot
represent.

`llm_schema_validated` means that the language model returned the expected JSON
structure; it does not mean that its scientific claim was approved. Producer
dependencies are checked deterministically, and high confidence requires
accepted documentary evidence.

## Scientific source ingestion

Index registered PDFs, text files, and web pages explicitly:

```powershell
python phylo_agent2.py sources ingest
python phylo_agent2.py sources ingest --tool raxml
python phylo_agent2.py sources ingest --no-web
python phylo_agent2.py sources ingest --force
python phylo_agent2.py sources ingest --profile official
python phylo_agent2.py sources ingest --profile user_only
python phylo_agent2.py sources ingest --profile combined
python phylo_agent2.py sources list
python phylo_agent2.py sources validate
```

The rebuildable index is stored under `phyloflow_sources/.index/`.
Suggestions receive only relevant chunks, including source IDs and PDF page
numbers when available. When a registry entry, local source, or chunk changes,
the index is marked as stale and should be rebuilt.

Each profile has an independent manifest, chunk directory, and web cache under
`phyloflow_sources/.index/<profile>/`:

- `official`: package-maintained official sources only.
- `user_only`: `tools/` and `shared/` entries from the user registry only.
- `combined`: official and user sources together.

`--user-only` remains an alias for `--profile user_only`. Combine the user
profile with `--no-web` to guarantee that only local user files are read:

```powershell
python phylo_agent2.py sources ingest --profile user_only --no-web
```

Choose an already-built profile when requesting suggestions:

```powershell
python phylo_agent2.py adapter validate hp2net --suggestions --source-profile official
python phylo_agent2.py adapter validate hp2net --suggestions --source-profile user_only
python phylo_agent2.py adapter validate hp2net --suggestions --source-profile combined
```

## Integration previews

Create a safe workflow copy:

```powershell
python phylo_agent2.py --new-preview experiment_1
```

Add new validated functions to the same cumulative preview:

```powershell
python phylo_agent2.py --preview experiment_1
```

Create a preview from another workflow source or integrate existing generated
code:

```powershell
python phylo_agent2.py --new-preview experiment_2 --preview-source workflows/parsl_workflow_2.py
python phylo_agent2.py --preview experiment_1 --integrate-generated phyloflow_workspace/generated/raxml_astral.py
```

Previews keep their workflow copy, metadata history, hashes, and diff under
`phyloflow_workspace/previews/<name>/`.

## Asset management

These commands do not call the language model:

```powershell
python phylo_agent2.py assets list
python phylo_agent2.py assets list preview
python phylo_agent2.py assets list generated
python phylo_agent2.py assets rename preview experiment_1 final_experiment
python phylo_agent2.py assets rename generated raxml_astral raxml_astral_test
python phylo_agent2.py assets sync preview experiment_1
python phylo_agent2.py assets remove preview final_experiment
python phylo_agent2.py assets restore preview final_experiment
```

Removed assets remain recoverable under `phyloflow_workspace/trash/`.

## JSON schemas

The versioned schemas under `phyloflow/src/phyloflow_ai/schemas/` define
suggestion reports, candidate patches, and source manifests. They prevent
malformed or incomplete JSON from being saved. They validate structure, not
scientific correctness.

## Storage configuration

- `PHYLOFLOW_WORKSPACE`: generated workspace location.
- `PHYLOFLOW_SOURCES_DIR`: persistent user document library location.
- `PHYLOFLOW_AI_DRY_RUN_TIMEOUT`: isolated dry-run timeout; the default is 10
  seconds.
- `PHYLOFLOW_AI_DATA_DIR`: older workspace variable retained for compatibility.

## Current scope

- The supported rewrite target is RAxML, ASTRAL, and SNaQ.
- Docker validation is a smoke test and does not replace a full scientific run
  on the production dataset and final infrastructure.
- Automatic code generation currently represents linear compositions;
  explicit branch and merge generation remains future work.
- Adapter contracts and implementation patterns still require human review.
- Candidate knowledge changes are not applied automatically.
- OCR and embedding-based semantic search are not currently implemented.
- The standalone Builder remains under development.
