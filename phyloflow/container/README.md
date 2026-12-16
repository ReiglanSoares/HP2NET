# PhyloFlow Docker runtime

A reproducible runtime image for phylogenetic workflows generated or rewritten
by PhyloFlow.

## Included environment

- Python 3.10.8
- Parsl 2025.6.9
- pandas
- RAxML 8.2.12
- IQ-TREE 2.2.0
- ASTRAL 5.7.8
- OpenJDK 17
- Julia 1.10.2
- PhyloNetworks 1.5.0
- SNaQ 1.2.1
- MrBayes 3.2.8
- BUCKy 1.4.4
- MBSUM 1.4.4
- Quartet MaxCut 2.10
- PhyloNet 3.8.5

The runtime uses the following internal paths:

```text
RAxML: raxmlHPC-PTHREADS-AVX2
IQ-TREE: iqtree2
ASTRAL: /opt/astral/astral.jar
MrBayes: mb
BUCKy: bucky
MBSUM: mbsum
Quartet MaxCut: /usr/local/bin/find-cut-Linux-64
PhyloNet: /opt/phylonet/PhyloNet.jar
Julia: /opt/julia/bin/julia
Julia depot: /opt/julia-depot
Conda: /opt/conda/envs/phyloflow-runtime
```

## Build the image

Run this command from the repository root:

```powershell
docker build --no-cache `
  -t phyloflow-runtime:1.2 `
  -f phyloflow/container/Dockerfile `
  .
```

The final dot is required. The build context is the repository root because
the Dockerfile copies the verified BUCKy, MBSUM, and Quartet MaxCut binaries
from the repository-level `tools` directory. `Dockerfile.dockerignore` limits
that context to the container sources and those three binaries, so workspace
outputs and unrelated project files are not sent to Docker.

BUCKy and Quartet MaxCut are supplied as verified Linux x86-64 binaries, so
the complete image currently targets `linux/amd64`.

The official Dockerfile is `phyloflow/container/Dockerfile`. The Dockerfile at
the repository root belongs to the legacy project and should not be used to
build this image.

IQ-TREE is installed by this Dockerfile command:

```dockerfile
RUN conda env create --file /tmp/environment.yml
```

The package and version are declared in `environment.yml` as
`iqtree=2.2.0`. To build and inspect it manually:

```powershell
docker build --no-cache `
  -t phyloflow-runtime:1.2 `
  -f phyloflow/container/Dockerfile `
  .

docker run --rm phyloflow-runtime:1.2 `
  bash -lc "conda list iqtree && command -v iqtree2 && iqtree2 --version"
```

## Verify the environment

```powershell
docker run --rm phyloflow-runtime:1.2 --verify
```

The verification checks the installed versions, the Julia APIs used by the
workflow, RAxML, IQ-TREE, ASTRAL, MrBayes, BUCKy, MBSUM, Quartet MaxCut, and
the PhyloNet JAR.

To inspect the newly added tools manually:

```powershell
docker run --rm phyloflow-runtime:1.2 `
  bash -lc "mb -v; command -v bucky mbsum find-cut-Linux-64; java -jar /opt/phylonet/PhyloNet.jar 2>&1 | head"
```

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

[IQTREE]
IqTreeExecutable = iqtree2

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

## Validate a rewrite in Docker

Generate and validate a rewrite in one command:

```powershell
python phylo_agent2.py project rewrite-existing `
  --source D:\HP2NET_IA `
  --input D:\HP2NET_IA\phyloflow\example_data\Denv_3_outgroup `
  --container phyloflow-runtime:1.2 `
  --repair-attempts 6 `
  --timeout 1200
```

The `attempt_NNN` directories are isolated validation records. A successful
validation does not automatically start a second run with the complete
scientific parameters.

## AVX2 note

If the CPU does not support AVX2, run the runtime verification and use the
first available multithreaded RAxML binary reported by the check.
