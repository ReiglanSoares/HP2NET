# Existing workflow rewriter

This is a parallel builder path for reducing an already working workflow. It
does not use scientific plugin manifests as the source implementation.

The configured LLM first maps the original source files into a focused
`RAxML -> ASTRAL -> SNaQ` project. It then rewrites each mapped file from the
explicit original sources, preserving commands, Parsl behavior, configuration
semantics and output layout while removing unrelated workflow branches.

Visible output is written below `phyloflow_workspace/projects/`. Mapping,
prompts and raw responses are stored below
`phyloflow_workspace/.internal/workflow_rewrites/`.

Run from the original workflow root:

```powershell
python phylo_agent2.py project rewrite-existing --source .
```

By default the command then runs the rewritten project in
`phyloflow-runtime:1.0`. On failure it sends the real logs, current rewritten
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
