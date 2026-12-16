# Existing workflow rewriter

This is a parallel builder path for reducing an already working workflow. It
does not use scientific plugin manifests as the source implementation.

The configured LLM proposes a composition when dynamic planning is needed and
maps the original source files to the resulting contract. The default profile
is `RAxML -> ASTRAL -> SNaQ`. When the source and contract support it, the
rewriter assembles `apps.py` from retained source functions and renders
`parsl_workflow.py` from the execution plan. The LLM can generate missing
adapters or individual files when needed.

The composition request and resolved profile are stored as `request.json` and
`composition.json` in the internal rewrite record. `project_index.json` records
the discovered source structure. `scientific_interface_index.json` records
observed functions, commands, file hints, and Parsl dependency edges. It is
currently observation-only and does not change planning decisions or claim
scientific compatibility. Its `composition_observation` separates source-level
`structural_status` from `execution_status`, which is marked `verified` only
after a successful Docker smoke test. During dynamic planning, a compact view
of this index is supplied to the model as consultative evidence. It cannot
override the deterministic project, function, tool, or runtime contracts.
Before model planning, the tool catalog checks simple tool lists and explicit
chains for declared incompatibilities. After planning, the rewriter also
checks selected tools and artifact dependencies. Source paths may be observed
through Parsl `inputs`, ordinary argument flow, or nested function calls.
When a source handoff is missing, a registered transformation can supply the
interface. The diagnostic distinguishes a pending transformation from a route
with a missing implementation. Interactive guidance remains available for
unresolved handoffs between implemented steps.
When an optional runtime adapter corrects
environment-specific values, every effective change is recorded with before
and after hashes in `transformations.json`. This separates the requested
scientific workflow from generic rewrite orchestration and makes deterministic
container adjustments auditable.

Profiles also declare project-level interfaces and smoke-test input contracts.
Required files, cross-file Python calls, local modules, configuration file
references, default dataset locations, staging directories, and required input
patterns therefore do not need to be hard-coded in the rewriter.
Runtime diagnostic markers, failure categories, repair candidates, and fallback
files are profile data as well. The smoke runner handles generic Docker,
dataset, and Python failures while each composition describes its scientific
stages.
Container shell setup, entrypoint candidates, workflow arguments, expected
runtime metadata, and smoke-only configuration overrides are also isolated in
the profile's `runtime_contract`.

Visible output is written below `phyloflow_workspace/projects/`. Mapping,
prompts and raw responses are stored below
`phyloflow_workspace/.internal/workflow_rewrites/`.

Run from the original workflow root:

```powershell
python phylo_agent2.py project rewrite-existing --source .
```

The existing profile remains the default for backward compatibility. The same
workflow can be requested explicitly:

```powershell
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --input D:\HP2NET_IA\phyloflow\example_data\Denv_3_outgroup `
  --prompt "Create a workflow with RAxML, ASTRAL and SNaQ" `
  --profile raxml_astral_snaq
```

`--prompt-file` reads the request from a UTF-8 file. A request that clearly
matches the verified baseline reuses that profile. When `--profile` is omitted
and the request names another composition, the planner builds a candidate
contract from `project_index.json`. Files and required functions absent from
the index are rejected before rewriting. The planning prompt and raw response
are retained as `composition_planning.txt` under the internal `prompts/` and
`responses/` directories. Passing `--profile` disables dynamic selection and
requires the named verified profile.

For example, if the existing source contains the requested implementation:

```powershell
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --prompt "Create a workflow with IQ-TREE" `
  --no-test
```

Dynamic planning does not synthesize a missing scientific application. It only
selects and rewrites files and definitions discovered in the supplied source.
The planner can resolve a missing handoff automatically when a registered
transformation applies, as in the preparation of MrBayes consensus trees for
ASTRAL. For unresolved handoffs between implemented steps, `--interactive`
asks for guidance. Pressing ENTER stops safely. Any generated adapter is
validated and tested with the workflow when the Docker smoke test runs.

```powershell
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --prompt "Create a workflow with MrBayes, ASTRAL and SNaQ" `
  --interactive
```

By default the command then runs the rewritten project in
`phyloflow-runtime:1.2`. On failure it sends the real logs, current rewritten
file, workflow map and authoritative original file back to the configured LLM,
repairs implicated files, and retries up to six times. Use `--input` when the
default example dataset is not available, and `--no-test` to skip this cycle.

An explicit destination and extra preservation instruction are optional:

```powershell
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --output D:\HP2NET_IA\phyloflow_workspace\projects\raxml_astral_snaq\project `
  --instruction "Preserve the original output directory layout and local/Slurm modes."
```

## Run the HP2NET regression matrix

Nine compositions have passed Docker smoke tests with the shared execution-plan
renderer. The matrix also includes six rejection cases.

| Original HP2NET routes | Additional routes |
| --- | --- |
| RAxML → ASTRAL → SNaQ | RAxML → Quartet MaxCut → SNaQ |
| IQ-TREE → ASTRAL → SNaQ | IQ-TREE → Quartet MaxCut → SNaQ |
| RAxML → PhyloNet | MrBayes → PhyloNet |
| IQ-TREE → PhyloNet | MrBayes → ASTRAL → SNaQ |
| MrBayes → MBSUM → BUCKy → Quartet MaxCut → SNaQ | |

From the repository root, list the cases or run the deterministic rejection checks.

```powershell
python phyloflow/tests/run_rewrite_regression.py --list
python phyloflow/tests/run_rewrite_regression.py --negative-only
```

Run one fresh Docker case or run the full matrix.

```powershell
python phyloflow/tests/run_rewrite_regression.py --case mrbayes_astral_snaq
python phyloflow/tests/run_rewrite_regression.py --container phyloflow-runtime:1.2
```

Positive cases call the configured model and run the resulting projects in Docker.
Each run uses a new workspace under
`phyloflow_workspace/.internal/rewrite_regressions/`. Its `report.json` records
the rejection reasons, the final Docker attempts, the nonempty output artifacts,
the model and provider for each positive case, and whether the executed
entrypoint matches the execution-plan renderer. The rejection case that checks
an omitted tool uses a fixed planning response.
A failed case makes the command exit with status 1. Use `--input` to choose a
different dataset or repeat `--case` to select several cases.

Each new rewrite's `result.json` records the original entrypoint renderer in
`orchestration.renderer` and indicates if Docker repair changed that entrypoint.
`execution_plan` renders the full entrypoint. `execution_plan_with_source_dispatch`
uses the task plan for the scientific branch inside the source lifecycle.
`quartet_binding` and `mrbayes_source_orchestration` identify the Quartet MaxCut
dispatcher and the original MrBayes consensus orchestration fallback,
respectively. Matrix cases can compare the executed entrypoint to the full
renderer independently of that provenance.

The execution-plan cases cover native BUCKy and Quartet MaxCut orchestration,
ASTRAL with RAxML or IQ-TREE bootstrap collections, and PhyloNet MP with
RAxML, IQ-TREE, or MrBayes. ASTRAL consumes the gene-tree collection and the
per-locus bootstrap files prepared by the native collection app. PhyloNet's input
preparation and analysis tasks are paired by their configured reticulation
value, with separate command files for each value.
