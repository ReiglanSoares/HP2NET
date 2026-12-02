# PhyloFlow Docker runtime

A reproducible runtime image for phylogenetic workflows generated or rewritten
by PhyloFlow.

## Included environment

- Python 3.10.8
- Parsl 2025.6.9
- RAxML 8.2.12
- ASTRAL 5.7.8
- OpenJDK 17
- Julia 1.10.2
- PhyloNetworks 1.5.0
- SNaQ 1.2.1

The runtime uses the following internal paths:

```text
RAxML: raxmlHPC-PTHREADS-AVX2
ASTRAL: /opt/astral/astral.jar
Julia: /opt/julia/bin/julia
Julia depot: /opt/julia-depot
Conda: /opt/conda/envs/phyloflow-runtime
```

## Build the image

Run this command from the repository root:

```powershell
docker build --no-cache `
  -t phyloflow-runtime:1.0 `
  -f phyloflow/container/Dockerfile `
  phyloflow/container
```

The official Dockerfile is `phyloflow/container/Dockerfile`. The Dockerfile at
the repository root belongs to the legacy project and should not be used to
build this image.

## Verify the environment

```powershell
docker run --rm phyloflow-runtime:1.0 --verify
```

The verification checks the installed versions, the Julia APIs used by the
workflow, the multithreaded RAxML executable, and the ASTRAL JAR file.

## Input data layout

Each published rewrite keeps an original input copy and a separate working
copy:

```text
rewrite_<ID>/
|-- inputs/
|   `-- Denv_3/
|       |-- details.json
|       `-- 1_seqgen.tar.gz
|-- outputs/
|   `-- Denv_3_run1/
|       `-- input/
|           |-- details.json
|           `-- 1_seqgen.tar.gz
`-- project/
```

The JSON file must contain the `Mapping` and `Outgroup` keys. The
`config/work.config` file must point to the run root inside the container, not
directly to its `input` directory:

```text
/workspace/phyloflow_workspace/projects/rewrite_<ID>/outputs/Denv_3_run1@RAXML|MPL
```

The rewrite publisher creates this layout and updates `work.config`
automatically when an input is supplied.

## Image-compatible configuration

For rewritten legacy projects, `config/default.ini` must contain:

```ini
[GENERAL]
ExecutionProvider = LocalProvider
Environ = parsl.env
Workload = work.config

[RAXML]
RaxmlExecutable = raxmlHPC-PTHREADS-AVX2

[ASTRAL]
AstralExecDir = /opt/astral
AstralJar = astral.jar
```

The `config/parsl.env` file must keep the Conda environment, Julia, and the
standard Linux directories in `PATH`. New rewrites apply this configuration
automatically.

## Run a published rewrite

The recommended command uses the repository-level launcher. Replace
`<REWRITE_ID>` with the published project identifier:

```powershell
.\run_rewrite.cmd <REWRITE_ID>
```

The default worker count is defined in `run_rewrite.ps1`. A command-line value
overrides it:

```powershell
.\run_rewrite.cmd <REWRITE_ID> -MaxWorkers 8
```

To inspect the Docker command without starting the workflow:

```powershell
.\run_rewrite.cmd <REWRITE_ID> -DryRun
```

The launcher runs the published project under `phyloflow_workspace/projects`;
it does not depend on any `attempt_NNN` directory.

Results are written under the run root configured in `work.config`:

```text
Denv_3_run1/
|-- input/
|-- raxml/
|-- astral/
`-- snaq/
```

Parsl logs are written to the project's `runinfo` directory. If the directory
already exists, Parsl creates numbered sequences such as `000`, `001`, and
`002`.

## Run automatic Builder validation

The Builder creates an isolated copy under `attempt_NNN`, reduces parameters
for a smoke test, and can request automatic repairs:

```powershell
python phylo_agent2.py project execute BUILD_ID `
  --container phyloflow-runtime:1.0 `
  --repair `
  --max-attempts 6
```

To rewrite an existing workflow and validate it in the same process:

```powershell
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --input D:\HP2NET_IA\phyloflow\example_data\Denv_3_outgroup `
  --container phyloflow-runtime:1.0 `
  --repair-attempts 6 `
  --timeout 1200
```

The `attempt_NNN` directories are isolated validation records. A successful
validation does not automatically start a second run with the complete
scientific parameters.

## AVX2 note

If the CPU does not support AVX2, run the runtime verification and use the
first available multithreaded RAxML binary reported by the check.
